"""Answers wait for an AI service that is down instead of failing.

These run the real Celery tasks. Only the OpenAI client and ffmpeg are replaced.
"""

import json
from datetime import timedelta
from io import StringIO
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import numpy as np
import soundfile as sf
from django.core.management import call_command
from django.db.models import F
from django.test import TestCase, override_settings
from django.utils import timezone
from openai import (
    APIConnectionError, APITimeoutError, AuthenticationError, BadRequestError,
    InternalServerError, RateLimitError,
)

from mocktest.management.commands.check_evaluation_runtime import Command as RuntimeCheck
from mocktest.models import (
    EvaluationAttempt, EvaluationJob, EvaluationOutbox, MockTest, MockTestSection, Question, Section,
    SingleResponse, SubSection, UserMockTestSession, UserResponse,
)
from mocktest.services.evaluation_jobs import (
    dispatch_outbox_event, dispatch_pending_outbox_events, prepare_evaluation_dispatch,
)
from mocktest.services.evaluation_queue import queue_response_evaluation
from mocktest.services.service_waiting import (
    MAX_FAILURES_WHILE_SERVICE_WORKS, RETRY_DELAYS_SECONDS, WAITING_STAGE, wait_for_service,
)
from mocktest.tasks import (
    evaluate_single_response, evaluate_user_response, transcribe_single_task, transcribe_task,
)


REQUEST = httpx.Request("POST", "https://api.openai.com/v1/test")


def status_error(error_class, status, body=None):
    return error_class("rejected", response=httpx.Response(status, request=REQUEST), body=body)


NO_CONNECTION = APIConnectionError(request=REQUEST)
NO_CREDITS = status_error(RateLimitError, 429, {"code": "insufficient_quota"})
WRONG_KEY = status_error(AuthenticationError, 401)
TIMEOUT = APITimeoutError(request=REQUEST)
SERVER_ERROR = status_error(InternalServerError, 500)
REJECTED = status_error(BadRequestError, 400)

MARKED = SimpleNamespace(output_text=json.dumps({
    "scores": {"content": {"score": 4, "max": 6}},
    "feedback": {"summary": "Feedback.", "errors": []},
    "template_assessment": {
        "verdict": "substantive", "confidence": 0.9, "addresses_task": True,
        "generic_passages": [], "specific_points": [], "reason": "On topic.",
    },
}))
HEARD = SimpleNamespace(
    text="we need to talk",
    words=[{"word": word, "start": index * 0.4, "end": (index + 1) * 0.4}
           for index, word in enumerate("we need to talk".split())],
    segments=[{"text": "we need to talk", "start": 0, "end": 2,
               "avg_logprob": -0.2, "no_speech_prob": 0.01}],
)


def fake_ffmpeg(command, check):
    sf.write(command[-1], np.sin(np.arange(32000) * 0.1) * 0.1, 16000)


@override_settings(
    OPENAI_API_KEY="fake-test-key", OPENAI_WHISPER_API_KEY="fake-test-key",
    EVALUATION_ENGINE_VERSION="test-engine-v1", STRICT_FORM_POLICY_ENABLED=False,
)
class WaitingTestCase(TestCase):
    def setUp(self):
        self.marking = self.replace("examinor.services.evaluator.OpenAI").return_value.responses.create
        self.speech = self.replace(
            "mocktest.services.transcription.OpenAI"
        ).return_value.audio.transcriptions.create
        self.replace("mocktest.tasks.subprocess.run").side_effect = fake_ffmpeg
        self.paper = MockTest.objects.create(title="Waiting QA")
        self.essay = self.question("write_essay", "Writing", {"content": {"max": 6}})
        self.sentence = self.question("repeat_sentence", "Speaking", {"content": {"max": 3}})

    def replace(self, target):
        patcher = patch(target)
        self.addCleanup(patcher.stop)
        return patcher.start()

    def question(self, name, section_name, rubric):
        section = Section.objects.create(name=section_name)
        return Question.objects.create(
            name=name, text="Discuss public transport.",
            mock_test_section=MockTestSection.objects.create(
                mock_test=self.paper, section=section,
                order=MockTestSection.objects.count() + 1,
            ),
            subsection=SubSection.objects.create(
                section=section, name=name, evaluation_type="ai", rubric=rubric,
            ),
        )

    def answer(self, question, *, practice=False, **fields):
        """An answer that is queued for marking, as a submission leaves it."""
        if not fields:
            fields = (
                {"answer_audio": "qa/recording.webm"} if question == self.sentence
                # Marks are cached by text, so every answer is different.
                else {"answer_data": {"text": f"Bus number {EvaluationJob.objects.count()} is cheap."}}
            )
        if practice:
            response = SingleResponse.objects.create(name="QA", question=question, **fields)
        else:
            session = UserMockTestSession.objects.create(
                name="QA", session_id=f"waiting-{UserMockTestSession.objects.count()}",
                mock_test=self.paper,
            )
            response = UserResponse.objects.create(
                user_session=session, mock_test=self.paper, question=question, **fields,
            )
        job, _ = prepare_evaluation_dispatch(response)
        return response, job

    def transcribe(self, response):
        task = transcribe_single_task if isinstance(response, SingleResponse) else transcribe_task
        return self.finish(response, task.apply(args=(response.pk,)))

    def mark(self, response):
        task = evaluate_single_response if isinstance(response, SingleResponse) else evaluate_user_response
        return self.finish(response, task.apply(args=(response.pk, response.question_id)))

    def finish(self, response, result):
        response.refresh_from_db()
        return result

    def assertWaiting(self, response, job, reason, stage="evaluation"):
        response.refresh_from_db()
        job.refresh_from_db()
        attempt = job.attempts.order_by("-attempt_number").first()

        self.assertEqual((response.evaluation_status, response.evaluation_stage),
                         ("pending", WAITING_STAGE))
        self.assertFalse(response.evaluated)
        saved = response.evaluation_result
        self.assertEqual(
            (saved["ok"], saved["code"], saved["service_reason"], saved["stage"], saved["retryable"]),
            (False, "service_unavailable", reason, stage, True),
        )
        self.assertTrue(saved["error"])
        self.assertEqual(response.evaluation_error, saved["error"])

        self.assertEqual(job.status, "waiting_dispatch")
        self.assertGreater(job.available_at, timezone.now())
        self.assertEqual((job.lease_owner, job.lease_expires_at), ("", None))

        self.assertIsNotNone(attempt.finished_at)
        self.assertIsNotNone(attempt.latency_ms)
        self.assertTrue(attempt.retryable)
        self.assertEqual((attempt.stage, attempt.error_category, attempt.error_code),
                         (stage, "service_unavailable", reason))
        self.assertEqual(attempt.error_detail, saved["error"])
        # Not even once: a failed answer that is tried again would look the same.
        self.assertFalse(job.attempts.filter(error_category="permanent").exists())

        self.assertEqual(job.outbox_events.filter(published_at__isnull=True).count(), 1)


class OutageTests(WaitingTestCase):
    def test_outage_during_transcription_keeps_the_answer_waiting(self):
        self.speech.side_effect = NO_CONNECTION
        for practice in (False, True):
            with self.subTest(practice=practice):
                response, job = self.answer(self.sentence, practice=practice)
                result = self.transcribe(response)
                self.assertEqual(result.state, "IGNORED")
                self.assertWaiting(response, job, "connection", "transcription")

    def test_outage_during_marking_keeps_the_answer_waiting(self):
        self.marking.side_effect = NO_CONNECTION
        for practice in (False, True):
            with self.subTest(practice=practice):
                response, job = self.answer(self.essay, practice=practice)
                result = self.mark(response)
                self.assertEqual(result.state, "IGNORED")
                self.assertWaiting(response, job, "connection")

    def test_no_credits_waits(self):
        self.marking.side_effect = NO_CREDITS
        response, job = self.answer(self.essay)
        self.mark(response)
        self.assertWaiting(response, job, "credits")

    def test_wrong_key_waits(self):
        self.speech.side_effect = WRONG_KEY
        response, job = self.answer(self.sentence)
        self.transcribe(response)
        self.assertWaiting(response, job, "auth", "transcription")

    def test_bad_recording_still_fails(self):
        self.speech.side_effect = REJECTED
        response, job = self.answer(self.sentence)
        self.transcribe(response)
        self.assertEqual((response.evaluation_status, response.evaluation_stage),
                         ("failed", "transcription"))
        job.refresh_from_db()
        self.assertEqual(job.status, "failed_permanent")

    def test_answer_without_a_job_is_not_kept_waiting(self):
        response, job = self.answer(self.essay)
        job.delete()
        self.assertFalse(wait_for_service(response, "evaluation", "down", "connection"))
        self.assertEqual(EvaluationOutbox.objects.count(), 0)


class SendAgainTests(WaitingTestCase):
    def test_delays_grow_then_stay_at_five_minutes(self):
        self.marking.side_effect = NO_CONNECTION
        response, job = self.answer(self.essay)
        delays = []
        for _ in range(5):
            self.mark(response)
            job.refresh_from_db()
            finished_at = job.attempts.order_by("-attempt_number").first().finished_at
            delays.append((job.available_at - finished_at).total_seconds())
        self.assertEqual(RETRY_DELAYS_SECONDS, (60, 120, 300))
        self.assertEqual(delays, [60, 120, 300, 300, 300])

    def test_waiting_answer_is_sent_again_when_due(self):
        self.marking.side_effect = NO_CONNECTION
        response, job = self.answer(self.essay)
        self.mark(response)
        with patch("mocktest.tasks.evaluate_user_response.delay") as send:
            self.assertEqual(dispatch_pending_outbox_events()["published"], 0)
            EvaluationJob.objects.update(available_at=timezone.now())
            self.assertEqual(dispatch_pending_outbox_events()["published"], 1)
        send.assert_called_once_with(response.pk, self.essay.pk)

        self.marking.side_effect = None
        self.marking.return_value = MARKED
        self.mark(response)
        job.refresh_from_db()
        self.assertTrue(response.evaluated)
        self.assertEqual((response.evaluation_status, response.evaluation_error, job.status),
                         ("completed", "", "completed"))

    def test_failing_before_the_publish_is_recorded_does_not_lose_the_answer(self):
        self.marking.side_effect = NO_CONNECTION
        response, job = self.answer(self.essay)
        event = job.outbox_events.get()

        def run_at_once(*args):
            evaluate_user_response.apply(args=args)

        with patch("mocktest.tasks.evaluate_user_response.delay", side_effect=run_at_once):
            dispatch_outbox_event(event.event_id)
        self.assertWaiting(response, job, "connection")

    def test_staff_can_send_a_waiting_answer_at_once(self):
        self.marking.side_effect = NO_CREDITS
        response, job = self.answer(self.essay)
        self.mark(response)
        with patch("mocktest.tasks.evaluate_user_response.delay") as send:
            self.assertEqual(queue_response_evaluation(response), "evaluation")
        send.assert_called_once()


class WhatPeopleSeeTests(WaitingTestCase):
    def test_practice_page_says_the_answer_is_delayed(self):
        self.marking.side_effect = NO_CONNECTION
        response, job = self.answer(self.essay, practice=True)
        tracking_id = job.outbox_events.get().event_id
        self.mark(response)
        page = self.client.get(f"/mocktest/single-response-status/{tracking_id}/").json()
        self.assertEqual((page["status"], page["retrying"], page["terminal"], page["error"]),
                         ("retrying", True, False, ""))
        self.assertIn("temporarily delayed", page["message"])

    def test_marking_by_hand_during_an_outage_leaves_the_answer_waiting(self):
        self.speech.side_effect = NO_CONNECTION
        for practice in (False, True):
            with self.subTest(practice=practice):
                response, job = self.answer(self.sentence, practice=practice)
                output = StringIO()
                options = {"single": True} if practice else {}
                call_command("evaluate_response_now", str(response.pk), stdout=output, **options)
                self.assertWaiting(response, job, "connection", "transcription")
                self.assertIn("transcription_task_state=IGNORED", output.getvalue())
                self.assertNotIn("evaluation_task_state", output.getvalue())


class GiveUpTests(WaitingTestCase):
    """One bad answer must reach staff, but an outage must never fail an answer."""

    def fail_again(self, response, times=1, error=SERVER_ERROR):
        self.marking.side_effect = self.speech.side_effect = error
        for _ in range(times):
            if response.question_id == self.sentence.pk:
                self.transcribe(response)
            else:
                self.mark(response)

    def service_works_for_someone_else(self, question=None, **fields):
        self.marking.side_effect = self.speech.side_effect = None
        self.marking.return_value, self.speech.return_value = MARKED, HEARD
        other, _ = self.answer(question or self.essay, **fields)
        if question == self.sentence:
            self.transcribe(other)
            self.assertTrue(other.transcribed_audio_data)
        else:
            self.mark(other)
            self.assertEqual(other.evaluation_status, "completed", other.evaluation_error)

    def assertGivenUp(self, response, job):
        job.refresh_from_db()
        self.assertEqual((response.evaluation_status, job.status), ("failed", "failed_permanent"))
        self.assertFalse(response.evaluation_result["retryable"])
        self.assertEqual(job.outbox_events.filter(
            published_at__isnull=True, created_at__gt=job.attempts.last().started_at,
        ).count(), 0)

    def test_long_outage_never_fails_the_answer(self):
        response, job = self.answer(self.essay)
        self.fail_again(response, times=25)
        self.assertWaiting(response, job, "server_error")

    def test_one_bad_answer_fails_when_others_are_being_marked(self):
        response, job = self.answer(self.essay)
        for _ in range(MAX_FAILURES_WHILE_SERVICE_WORKS - 1):
            self.fail_again(response, error=TIMEOUT)
            self.assertWaiting(response, job, "timeout")
            self.service_works_for_someone_else()
        self.fail_again(response, error=TIMEOUT)
        self.assertGivenUp(response, job)

    def test_one_bad_recording_fails_when_others_are_being_transcribed(self):
        response, job = self.answer(self.sentence)
        for _ in range(MAX_FAILURES_WHILE_SERVICE_WORKS - 1):
            self.fail_again(response, error=TIMEOUT)
            self.assertWaiting(response, job, "timeout", "transcription")
            self.service_works_for_someone_else(self.sentence)
        self.fail_again(response, error=TIMEOUT)
        self.assertGivenUp(response, job)

    def test_one_bad_recording_fails_even_when_few_students_are_active(self):
        response, job = self.answer(self.sentence)
        for _ in range(3):
            self.fail_again(response, times=5)
            self.assertWaiting(response, job, "server_error", "transcription")
            self.service_works_for_someone_else(self.sentence)
        self.fail_again(response)
        self.assertGivenUp(response, job)

    def test_only_errors_an_answer_can_cause_are_counted(self):
        response, job = self.answer(self.essay)
        self.fail_again(response, times=8, error=NO_CREDITS)
        for _ in range(MAX_FAILURES_WHILE_SERVICE_WORKS - 1):
            self.fail_again(response, error=TIMEOUT)
            self.assertWaiting(response, job, "timeout")
            self.service_works_for_someone_else()
        self.fail_again(response, error=TIMEOUT)
        self.assertGivenUp(response, job)

    def test_failures_during_a_full_outage_are_not_counted(self):
        response, job = self.answer(self.essay)
        self.fail_again(response, times=20)
        for _ in range(MAX_FAILURES_WHILE_SERVICE_WORKS - 2):
            self.service_works_for_someone_else()
            self.fail_again(response)
            self.assertWaiting(response, job, "server_error")
        self.service_works_for_someone_else()
        self.fail_again(response)
        self.assertGivenUp(response, job)

    def test_counting_starts_again_when_most_other_answers_fail(self):
        response, job = self.answer(self.sentence)
        for _ in range(6):
            self.fail_again(response)
            self.service_works_for_someone_else(self.sentence)
        self.fail_again(response)
        self.fail_again(self.answer(self.sentence)[0])
        for _ in range(5):
            self.fail_again(response)
            self.service_works_for_someone_else(self.sentence)
        self.fail_again(response)
        self.assertWaiting(response, job, "server_error", "transcription")

    def test_several_bad_answers_do_not_keep_each_other_waiting(self):
        # Between two tries of one, the others fail too, so most answers seem to fail.
        bad = [self.answer(self.essay) for _ in range(3)]
        for _ in range(3):
            for _ in range(4):
                for response, _ in bad:
                    self.fail_again(response)
            for response, job in bad:
                self.assertWaiting(response, job, "server_error")
            self.service_works_for_someone_else()
            EvaluationAttempt.objects.update(
                started_at=F("started_at") - timedelta(days=1),
                finished_at=F("finished_at") - timedelta(days=1),
            )
        for response, job in bad:
            self.fail_again(response)
            self.assertGivenUp(response, job)

    def test_partial_outage_never_fails_the_answer(self):
        # Someone gets through every time, but most answers do not.
        response, job = self.answer(self.sentence)
        for _ in range(12):
            self.fail_again(response)
            self.service_works_for_someone_else(self.sentence)
            for _ in range(2):
                self.fail_again(self.answer(self.sentence)[0])
        self.fail_again(response)
        self.assertWaiting(response, job, "server_error", "transcription")

    def test_outage_that_starts_while_others_still_get_through(self):
        # The first failure lands just before the service goes down for everyone.
        response, job = self.answer(self.essay)
        self.fail_again(response)
        self.service_works_for_someone_else()
        self.service_works_for_someone_else()
        self.service_works_for_someone_else()
        self.fail_again(response, times=20)
        self.assertWaiting(response, job, "server_error")

    def test_one_more_error_just_after_a_long_outage_ends(self):
        response, job = self.answer(self.essay)
        self.fail_again(response, times=20)
        self.service_works_for_someone_else()
        self.fail_again(response)
        self.assertWaiting(response, job, "server_error")

    def test_unanswered_zero_does_not_prove_the_service_works(self):
        response, job = self.answer(self.essay)
        for _ in range(12):
            self.fail_again(response)
            self.service_works_for_someone_else(answer_data={"text": ""})
        self.fail_again(response)
        self.assertWaiting(response, job, "server_error")

    def test_marks_that_did_not_use_the_service_prove_nothing(self):
        for unused in ({"provider_called": False}, {"cached": True}):
            with self.subTest(unused=unused):
                response, job = self.answer(self.essay)
                for _ in range(12):
                    self.fail_again(response)
                    self.service_works_for_someone_else()
                    marked = EvaluationJob.objects.latest("pk").attempts.get()
                    marked.normalized_result = {**marked.normalized_result, **unused}
                    marked.save(update_fields=["normalized_result"])
                self.fail_again(response)
                self.assertWaiting(response, job, "server_error")

    def test_other_question_types_do_not_prove_this_one_works(self):
        summary = self.question("summarize_spoken_text", "Listening", {"content": {"max": 6}})
        summary.correct_answer = "Buses are cheap."
        summary.save()
        response, job = self.answer(self.essay)
        for _ in range(12):
            self.fail_again(response)
            with patch("examinor.services.orchestrator.audit_source_fidelity",
                       return_value={"status": "not_applicable", "is_source_invalid": False}):
                self.service_works_for_someone_else(summary)
        self.fail_again(response)
        self.assertWaiting(response, job, "server_error")

    def test_a_refused_key_is_never_one_answers_fault(self):
        response, job = self.answer(self.essay)
        for _ in range(12):
            self.marking.side_effect = WRONG_KEY
            self.mark(response)
            self.service_works_for_someone_else()
        self.marking.side_effect = WRONG_KEY
        self.mark(response)
        self.assertWaiting(response, job, "auth")


@override_settings(EVALUATION_OUTBOX_STALE_SECONDS=300)
class RuntimeCheckTests(WaitingTestCase):
    def setUp(self):
        super().setUp()
        self.marking.side_effect = NO_CONNECTION
        response, self.job = self.answer(self.essay)
        self.mark(response)
        self.waiting = self.job.outbox_events.filter(published_at__isnull=True)
        self.waiting.update(created_at=timezone.now() - timedelta(hours=2))

    def stuck(self):
        failures = []
        RuntimeCheck(stdout=StringIO())._check_evaluation_outbox(failures)
        return failures

    def due(self, when):
        EvaluationJob.objects.filter(pk=self.job.pk).update(available_at=when)

    def test_waiting_work_is_not_reported_as_stuck(self):
        self.due(timezone.now() + timedelta(minutes=5))
        self.assertEqual(self.stuck(), [])
        # Its next try was due an hour ago, so nothing is sending the queue.
        self.due(timezone.now() - timedelta(hours=1))
        self.assertEqual(len(self.stuck()), 1)

    def test_work_that_cannot_be_published_is_still_reported(self):
        # Each failed publish moves the next try later, which must not hide the problem.
        self.due(timezone.now() + timedelta(minutes=5))
        self.waiting.update(last_error="ConnectionError: Redis unavailable", publish_attempts=8)
        self.assertEqual(len(self.stuck()), 1)
