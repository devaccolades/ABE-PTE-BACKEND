"""An answer survives a worker crash, and its saved state always says what happens next.

These run the real Celery tasks. Only the OpenAI client, ffmpeg and sending are replaced.
"""

from datetime import timedelta

from billiard.exceptions import SoftTimeLimitExceeded
from celery.exceptions import Ignore, Reject
from django.db import connection
from django.test import override_settings
from django.utils import timezone
from kombu.exceptions import OperationalError

from mocktest.models import EvaluationJob
from mocktest.services.evaluation_queue import queue_response_evaluation
from mocktest.services.service_waiting import wait_for_service
from mocktest.services.single_practice import build_single_practice_status
from mocktest.tasks import mark_evaluation_attempt, transcribe_single_task, transcribe_task
from mocktest.test_waiting_for_service import HEARD, MARKED, WaitingTestCase


@override_settings(EVALUATION_JOB_LEASE_SECONDS=360)
class WorkerCrashTests(WaitingTestCase):
    def setUp(self):
        super().setUp()
        self.send = self.replace("celery.app.task.Task.apply_async")
        self.marking.return_value = MARKED
        self.speech.return_value = HEARD

    def crash(self, response, times=1, minutes_ago=0):
        """The worker dies in the middle of a try, so nothing records its end."""
        stage, status = (
            ("transcription", "transcribing") if response.question == self.sentence
            else ("evaluation", "evaluating")
        )
        for _ in range(times):
            self.assertEqual(mark_evaluation_attempt(response, status, stage, "task-1"), "claimed")
            EvaluationJob.objects.filter(response_id=response.pk).update(
                lease_expires_at=timezone.now() + timedelta(minutes=6 - minutes_ago)
            )
        return status

    def test_answer_waits_until_the_crashed_try_is_over(self):
        for question, run in ((self.essay, self.mark), (self.sentence, self.transcribe)):
            for practice in (False, True):
                with self.subTest(question=question.name, practice=practice):
                    response, job = self.answer(question, practice=practice)
                    status = self.crash(response, minutes_ago=2)
                    self.send.reset_mock()

                    run(response)

                    self.assertEqual(response.evaluation_status, status)
                    job.refresh_from_db()
                    self.assertEqual((job.status, job.current_attempt), ("processing", 1))
                    self.send.assert_called_once()
                    self.assertAlmostEqual(self.send.call_args.kwargs["countdown"], 241, delta=2)
        self.marking.assert_not_called()
        self.speech.assert_not_called()

    def test_waiting_does_not_use_up_a_retry(self):
        response, _ = self.answer(self.essay)
        self.crash(response)

        self.run_task(response, retries=3)

        self.assertEqual(response.evaluation_status, "evaluating")
        self.assertEqual(self.send.call_args.kwargs["retries"], 3)

    def run_task(self, response, **options):
        from mocktest.tasks import evaluate_user_response

        return self.finish(response, evaluate_user_response.apply(
            args=(response.pk, response.question_id), **options,
        ))

    def test_redis_going_down_does_not_fail_the_waiting_answer(self):
        response, job = self.answer(self.essay)
        self.crash(response)
        self.send.side_effect = OperationalError("Redis is down")

        self.mark(response)

        self.assertEqual(response.evaluation_status, "evaluating")
        job.refresh_from_db()
        self.assertEqual(job.status, "processing")

    def test_answer_is_marked_once_the_crashed_try_is_over(self):
        response, job = self.answer(self.essay)
        self.crash(response, times=2, minutes_ago=7)

        self.mark(response)

        self.assertEqual(response.evaluation_status, "completed")
        self.assertTrue(response.evaluated)
        job.refresh_from_db()
        self.assertEqual(job.status, "completed")

    def test_answer_that_always_stops_the_worker_fails(self):
        for question, run, service in (
            (self.essay, self.mark, self.marking), (self.sentence, self.transcribe, self.speech),
        ):
            for practice in (False, True):
                with self.subTest(question=question.name, practice=practice):
                    response, job = self.answer(question, practice=practice)
                    self.crash(response, times=3, minutes_ago=7)

                    self.assertTrue(run(response).failed())

                    self.assertEqual(response.evaluation_status, "failed")
                    self.assertIn("stopped unexpectedly 3 times", response.evaluation_error)
                    self.assertEqual(response.evaluation_result["code"], "marking_stopped")
                    self.assertEqual(response.evaluation_attempts, 3)
                    job.refresh_from_db()
                    self.assertEqual(job.status, "failed_permanent")
                    service.assert_not_called()

    def test_leftover_message_does_not_start_a_stopped_answer_again(self):
        # When the whole worker dies, Redis keeps its message and returns it an hour later.
        for question, run, service in (
            (self.essay, self.mark, self.marking), (self.sentence, self.transcribe, self.speech),
        ):
            for practice in (False, True):
                with self.subTest(question=question.name, practice=practice):
                    response, job = self.answer(question, practice=practice)
                    self.crash(response, times=3, minutes_ago=7)

                    for _ in range(4):
                        run(response)

                        self.assertEqual(response.evaluation_status, "failed")
                        self.assertIn("stopped unexpectedly 3 times", response.evaluation_error)
                        job.refresh_from_db()
                        self.assertEqual((job.status, job.current_attempt), ("failed_permanent", 3))
                    service.assert_not_called()

    def test_recording_still_goes_on_to_marking_after_the_wait(self):
        for practice, task in ((False, transcribe_task), (True, transcribe_single_task)):
            with self.subTest(practice=practice):
                response, _ = self.answer(self.sentence, practice=practice)
                self.crash(response)
                # apply() drops the chain, so set the request that a worker would.
                task.push_request(id="task-1", args=(response.pk,), kwargs={}, chain=["marking"], retries=0)
                self.addCleanup(task.pop_request)

                with self.assertRaises(Ignore):
                    task.run(response.pk)

                self.assertEqual(self.send.call_args.kwargs["chain"], ["marking"])

    def test_staff_can_retry_an_answer_that_stopped_the_worker(self):
        response, _ = self.answer(self.essay)
        self.crash(response, times=3, minutes_ago=7)
        self.mark(response)
        queue_response_evaluation(response)
        self.crash(response, times=2, minutes_ago=7)

        self.mark(response)

        self.assertEqual(response.evaluation_status, "completed")

    def test_answer_that_failed_for_another_reason_can_run_again(self):
        # evaluate_response_now runs a failed answer directly, without a requeue.
        response, job = self.answer(self.essay)
        self.marking.side_effect = RuntimeError("unexpected")
        self.mark(response)
        job.refresh_from_db()
        self.assertEqual(job.status, "failed_permanent")
        self.marking.side_effect = None

        self.mark(response)

        self.assertEqual(response.evaluation_status, "completed")

    def test_only_crashes_in_a_row_are_counted(self):
        response, _ = self.answer(self.essay)
        self.crash(response, times=2, minutes_ago=7)
        self.crash(response)
        self.assertTrue(wait_for_service(response, "evaluation", "down", "server_error"))
        self.crash(response, minutes_ago=7)

        self.mark(response)

        self.assertEqual(response.evaluation_status, "completed")


class RetryStateTests(WaitingTestCase):
    """'Waiting to retry' must mean that another try is really coming."""

    def setUp(self):
        super().setUp()
        self.evaluate = self.replace("mocktest.tasks.run_evaluation_for_subsection")

    def tries(self, job):
        return list(job.attempts.order_by("attempt_number").values_list("retryable", flat=True))

    def assertFailedForGood(self, response, job, tries):
        self.assertEqual(response.evaluation_status, "failed")
        self.assertEqual(self.tries(job), tries)
        self.assertIs(response.evaluation_result["retryable"], False)
        job.refresh_from_db()
        self.assertEqual(job.status, "failed_permanent")

    def test_answer_fails_when_its_retries_run_out(self):
        for practice in (False, True):
            for problem in ({"return_value": {"ok": False, "error": "connection reset"}},
                            {"side_effect": SoftTimeLimitExceeded()}):
                with self.subTest(practice=practice, problem=problem):
                    self.evaluate.configure_mock(**{"side_effect": None, **problem})
                    response, job = self.answer(self.essay, practice=practice)
                    self.mark(response)
                    self.assertFailedForGood(response, job, [True, True, True, False])
                    if practice:
                        page = build_single_practice_status(response, job)
                        self.assertEqual((page["status"], page["terminal"]), ("failed", True))

    def test_recording_fails_only_when_its_retries_run_out(self):
        for error in ("connection reset", "unreadable audio"):
            for practice in (False, True):
                with self.subTest(error=error, practice=practice):
                    self.replace("mocktest.tasks.transcribe_and_analyse").side_effect = RuntimeError(error)
                    response, job = self.answer(self.sentence, practice=practice)
                    self.transcribe(response)
                    self.assertFailedForGood(response, job, [True, True, True, False])

    def test_unexpected_error_is_not_called_a_retry(self):
        self.evaluate.side_effect = RuntimeError("database connection closed")
        for practice in (False, True):
            with self.subTest(practice=practice):
                response, job = self.answer(self.essay, practice=practice)
                self.mark(response)
                self.assertFailedForGood(response, job, [False])

    def test_retry_that_redis_refused_is_still_a_retry(self):
        self.evaluate.return_value = {"ok": False, "error": "connection reset"}
        for name, practice in (("evaluate_user_response", False), ("evaluate_single_response", True)):
            with self.subTest(task=name):
                self.replace(f"mocktest.tasks.{name}.retry").side_effect = Reject("Redis is down", requeue=False)
                response, job = self.answer(self.essay, practice=practice)
                self.mark(response)
                job.refresh_from_db()
                self.assertEqual(job.status, "waiting_retry")
                self.assertIs(response.evaluation_result["retryable"], True)


class PracticePageTimingTests(WaitingTestCase):
    def test_page_never_says_completed_without_the_score(self):
        self.marking.return_value = MARKED
        for query in range(1, 4):
            with self.subTest(marking_ends_before_query=query):
                response, job = self.answer(self.essay, practice=True)
                url = f"/mocktest/single-response-status/{job.outbox_events.get().event_id}/"
                seen = 0

                def finish_marking_first(execute, *args):
                    nonlocal seen
                    seen += 1
                    if seen == query:
                        self.mark(response)
                    return execute(*args)

                with connection.execute_wrapper(finish_marking_first):
                    page = self.client.get(url).json()

                self.assertGreaterEqual(seen, query)
                if page["terminal"]:
                    self.assertTrue(page["score_breakdown"])
