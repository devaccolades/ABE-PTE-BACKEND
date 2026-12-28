"""An answer is sent for marking again when Redis loses its message.

The queue is Celery's in-memory one. Sending is replaced, so each test decides
whether a message is still in the queue.
"""

import tempfile
from contextlib import contextmanager
from datetime import timedelta

from django.conf import settings
from django.contrib.auth.models import User
from django.contrib.messages import get_messages
from django.core.files.base import ContentFile
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone
from kombu import Connection

from mocktest.models import EvaluationJob, EvaluationOutbox, UserResponse
from mocktest.services.evaluation_jobs import (
    dispatch_outbox_event, dispatch_pending_outbox_events, prepare_evaluation_dispatch,
)
from mocktest.services.evaluation_queue import queue_response_evaluation
from mocktest.tasks import recover_stale_evaluations
from mocktest.test_waiting_for_service import HEARD, MARKED, NO_CONNECTION, WaitingTestCase


@override_settings(EVALUATION_STALE_AFTER_MINUTES=20)
class LostMessageTests(WaitingTestCase):
    def setUp(self):
        super().setUp()
        media = tempfile.TemporaryDirectory()
        self.addCleanup(media.cleanup)
        self.enterContext(override_settings(MEDIA_ROOT=media.name))
        self.send = self.replace("mocktest.services.evaluation_jobs.publish_response_work")
        self.send.return_value = "evaluation"
        self.connect = self.replace("celery.app.base.Celery.connection_for_read")
        self.connect.side_effect = lambda: Connection("memory://")

    def recording(self):
        return {"answer_audio": ContentFile(b"\x1aE\xdf\xa3" + b"0" * 4000, name="answer.webm")}

    def sent(self, question, minutes_ago=21, **options):
        """An answer whose message was sent and has not been picked up."""
        fields = self.recording() if question == self.sentence else {}
        response, job = self.answer(question, **options, **fields)
        self.send_all(job, minutes_ago)
        return response, job

    def send_all(self, job, minutes_ago=21):
        event = job.outbox_events.get(published_at__isnull=True)
        self.assertEqual(dispatch_outbox_event(event.event_id)["status"], "published")
        sent_at = timezone.now() - timedelta(minutes=minutes_ago)
        job.outbox_events.update(published_at=sent_at)
        job.refresh_from_db()
        self.assertEqual(job.status, "dispatched")
        self.send.reset_mock()

    @contextmanager
    def message_in(self, queue_name):
        with Connection("memory://") as connection:
            queue = connection.SimpleQueue(queue_name)
            queue.put("a message")
            try:
                yield
            finally:
                queue.clear()

    def answers_sent(self):
        return [call.args[0] for call in self.send.call_args_list]

    def test_lost_message_is_sent_again(self):
        for question in (self.essay, self.sentence):
            for practice in (False, True):
                with self.subTest(question=question.name, practice=practice):
                    self.send.reset_mock()
                    response, job = self.sent(question, practice=practice)

                    self.assertEqual(recover_stale_evaluations()["resent"], 1)

                    self.assertEqual(self.answers_sent(), [response])
                    job.refresh_from_db()
                    self.assertEqual(job.status, "dispatched")
                    # Sent a moment ago, so the next check leaves it alone.
                    self.assertEqual(recover_stale_evaluations()["resent"], 0)
                    self.assertEqual(self.send.call_count, 1)

    def test_answer_sent_again_is_marked_once(self):
        self.marking.return_value = MARKED
        response, job = self.sent(self.essay)
        recover_stale_evaluations()

        # The first message was not lost after all, so both arrive.
        self.mark(response)
        marks = response.evaluation_result
        self.assertEqual(self.mark(response).result["status"], "already_completed")

        self.assertEqual(self.marking.call_count, 1)
        self.assertEqual((response.evaluation_status, response.evaluated), ("completed", True))
        self.assertEqual(response.evaluation_result, marks)
        job.refresh_from_db()
        self.assertEqual(job.status, "completed")

    def test_slow_queue_is_left_alone(self):
        self.sent(self.essay, minutes_ago=600)
        self.sent(self.sentence, minutes_ago=600)
        for queue_name in (settings.CELERY_EVALUATION_QUEUE, settings.CELERY_TRANSCRIPTION_QUEUE):
            with self.subTest(queue=queue_name), self.message_in(queue_name):
                self.assertEqual(recover_stale_evaluations()["resent"], 0)
        self.send.assert_not_called()
        self.assertEqual(recover_stale_evaluations()["resent"], 2)

    def test_recent_message_is_left_alone(self):
        self.sent(self.essay, minutes_ago=19)
        self.assertEqual(recover_stale_evaluations()["resent"], 0)
        self.send.assert_not_called()

    def test_age_counts_from_when_the_message_was_sent(self):
        # Redis was down for hours, so an old answer was sent a minute ago.
        _, job = self.sent(self.essay, minutes_ago=1)
        long_ago = timezone.now() - timedelta(hours=5)
        EvaluationJob.objects.filter(pk=job.pk).update(created_at=long_ago, updated_at=long_ago)
        EvaluationOutbox.objects.filter(job=job).update(created_at=long_ago)
        self.assertEqual(recover_stale_evaluations()["resent"], 0)
        self.send.assert_not_called()

    def test_nothing_is_sent_when_the_queue_cannot_be_read(self):
        self.sent(self.essay)
        stuck, _ = self.answer(self.essay)
        UserResponse.objects.filter(pk=stuck.pk).update(
            evaluation_status="evaluating",
            last_evaluation_attempt_at=timezone.now() - timedelta(minutes=30),
        )
        self.connect.side_effect = ConnectionRefusedError("Redis is down")
        with self.assertLogs("mocktest.services.evaluation_queue", "WARNING"):
            result = recover_stale_evaluations()
        # Answers left in the middle of marking are still recovered.
        self.assertEqual((result["resent"], result["recovered"]), (0, 1))
        self.assertEqual(self.answers_sent(), [stuck])

    def test_answer_waiting_for_the_service_keeps_its_own_time(self):
        # Transcribed, then queued again as a second job that waits for OpenAI.
        self.speech.return_value = HEARD
        self.marking.side_effect = NO_CONNECTION
        response, first_job = self.sent(self.sentence)
        self.transcribe(response)
        second_job, _ = prepare_evaluation_dispatch(response)
        self.assertNotEqual(first_job, second_job)
        self.mark(response)
        self.assertWaiting(response, second_job, "connection")
        first_job.refresh_from_db()
        self.assertEqual(first_job.status, "dispatched")
        EvaluationOutbox.objects.filter(published_at__isnull=False).update(
            published_at=timezone.now() - timedelta(minutes=21),
        )

        self.assertEqual(recover_stale_evaluations()["resent"], 0)
        self.send.assert_not_called()

    def test_message_lost_while_waiting_for_the_service(self):
        self.marking.side_effect = NO_CONNECTION
        response, job = self.sent(self.essay)
        self.mark(response)
        EvaluationJob.objects.update(available_at=timezone.now())
        self.assertEqual(dispatch_pending_outbox_events()["published"], 1)
        job.outbox_events.update(published_at=timezone.now() - timedelta(minutes=21))
        self.send.reset_mock()

        self.assertEqual(recover_stale_evaluations()["resent"], 1)
        self.assertEqual(self.answers_sent(), [response])

    def test_failed_answers_are_not_sent_again(self):
        response, _ = self.sent(self.essay)
        UserResponse.objects.filter(pk=response.pk).update(evaluation_status="failed")
        self.assertEqual(recover_stale_evaluations()["resent"], 0)
        self.send.assert_not_called()

    def waiting_to_retry(self, minutes_ago, result, **options):
        response, job = self.sent(self.essay, minutes_ago=90, **options)
        response.evaluation_status, response.evaluation_result = "failed", result
        response.save()
        EvaluationJob.objects.filter(pk=job.pk).update(
            status="waiting_retry", updated_at=timezone.now() - timedelta(minutes=minutes_ago),
        )
        return response

    def test_lost_retry_is_sent_again(self):
        retry = {"ok": False, "retryable": True}
        for practice in (False, True):
            with self.subTest(practice=practice):
                response = self.waiting_to_retry(21, retry, practice=practice)
                self.send.reset_mock()
                recover_stale_evaluations()
                self.assertEqual(self.answers_sent(), [response])
                response.refresh_from_db()
                self.assertEqual(response.evaluation_status, "pending")

    def test_recent_retry_is_left_alone(self):
        self.waiting_to_retry(19, {"ok": False, "retryable": True})
        recover_stale_evaluations()
        self.send.assert_not_called()

    def test_old_answers_whose_retries_ran_out_are_left_alone(self):
        # Earlier versions left these as "waiting to retry" too, without this flag.
        self.waiting_to_retry(9000, {"ok": False, "error": "connection reset"})
        recover_stale_evaluations()
        self.send.assert_not_called()

    def test_answer_that_already_has_a_mark_waits_for_staff(self):
        response, _ = self.sent(self.essay)
        UserResponse.objects.filter(pk=response.pk).update(evaluated=True)
        self.assertEqual(recover_stale_evaluations()["resent"], 0)
        self.send.assert_not_called()
        response.refresh_from_db()
        self.assertEqual(queue_response_evaluation(response), "evaluation")

    def test_batch_size_limits_how_many_are_sent(self):
        for practice in (False, False, True, True):
            self.sent(self.essay, practice=practice)
        self.assertEqual(recover_stale_evaluations(batch_size=3)["resent"], 3)
        self.assertEqual(self.send.call_count, 3)

    def test_missing_recording_fails_and_the_rest_are_sent(self):
        broken, _ = self.sent(self.sentence)
        UserResponse.objects.filter(pk=broken.pk).update(answer_audio="")
        fine, _ = self.sent(self.essay)
        self.assertEqual(recover_stale_evaluations()["resent"], 1)
        self.assertEqual(self.answers_sent(), [fine])
        broken.refresh_from_db()
        self.assertEqual(broken.evaluation_status, "failed")

    def test_one_odd_answer_does_not_stop_the_others(self):
        # A question type that no longer exists, as very old rows can have.
        odd, _ = self.sent(self.question("read_aloud_old", "Speaking", {"content": {"max": 5}}))
        fine, _ = self.sent(self.essay)
        stuck, _ = self.answer(self.essay)
        UserResponse.objects.filter(pk=stuck.pk).update(
            evaluation_status="evaluating",
            last_evaluation_attempt_at=timezone.now() - timedelta(minutes=30),
        )
        with self.assertLogs("mocktest.services.evaluation_queue", "WARNING") as logs:
            result = recover_stale_evaluations()
        self.assertEqual((result["resent"], result["recovered"]), (1, 1))
        self.assertEqual(self.answers_sent(), [fine, stuck])
        self.assertIn(f"UserResponse id={odd.pk}", "".join(logs.output))

    def test_answer_marked_during_the_check_is_left_alone(self):
        response, job = self.sent(self.essay)

        def marked_meanwhile():
            UserResponse.objects.filter(pk=response.pk).update(
                evaluated=True, evaluation_status="completed",
            )
            EvaluationJob.objects.filter(pk=job.pk).update(status="completed")
            return Connection("memory://")

        self.connect.side_effect = marked_meanwhile
        self.assertEqual(recover_stale_evaluations()["resent"], 0)
        self.send.assert_not_called()
        response.refresh_from_db()
        self.assertEqual(response.evaluation_status, "completed")

    def test_log_does_not_claim_that_answers_were_sent(self):
        broken, _ = self.sent(self.sentence)
        UserResponse.objects.filter(pk=broken.pk).update(answer_audio="")
        with self.assertNoLogs("mocktest.services.evaluation_queue", "WARNING"):
            self.assertEqual(recover_stale_evaluations()["resent"], 0)

    def test_staff_retry_sends_a_lost_message(self):
        answers = [self.sent(self.essay)[0], self.sent(self.sentence)[0]]
        with self.message_in(settings.CELERY_EVALUATION_QUEUE):
            for response in answers:
                self.assertEqual(queue_response_evaluation(response), "evaluation")
        self.assertEqual(self.answers_sent(), answers)

    def test_staff_retry_does_not_repeat_a_recent_message(self):
        response, _ = self.sent(self.essay, minutes_ago=19)
        self.assertEqual(queue_response_evaluation(response), "already_processing")
        self.send.assert_not_called()

    def press(self, path):
        """Press a button in Django admin and return the message staff see."""
        self.client.force_login(User.objects.get_or_create(
            username="staff", is_staff=True, is_superuser=True,
        )[0])
        return str(list(get_messages(self.client.get(path).wsgi_request))[-1])

    def test_staff_are_told_when_nothing_was_sent(self):
        for practice in (False, True):
            with self.subTest(practice=practice):
                response, _ = self.sent(self.essay, minutes_ago=10, practice=practice)
                message = self.press(
                    f"/admin/mocktest/{response._meta.model_name}/{response.pk}/retry-evaluation/"
                )
                self.assertIn("nothing was sent", message)
                self.assertNotIn("queued for", message)
        self.send.assert_not_called()

        session = UserResponse.objects.get().user_session
        self.assertIn("0 response(s) queued",
                      self.press(reverse("admin:retry-session-evaluations", args=[session.pk])))

    def test_session_retry_includes_an_answer_that_was_being_marked_again(self):
        response, _ = self.sent(self.essay)
        UserResponse.objects.filter(pk=response.pk).update(evaluated=True)
        message = self.press(
            reverse("admin:retry-session-evaluations", args=[response.user_session_id])
        )
        self.assertIn("1 response(s) queued", message)
        self.assertEqual(self.answers_sent(), [response])
