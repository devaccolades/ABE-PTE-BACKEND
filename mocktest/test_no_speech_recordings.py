import shutil
import tempfile
from unittest.mock import patch

import numpy as np
import soundfile as sf
from django.contrib.auth import get_user_model
from django.core.files.base import ContentFile
from django.test import TestCase, override_settings

from mocktest.models import (
    MockTest,
    MockTestSection,
    Question,
    Section,
    SingleResponse,
    SubSection,
    UserMockTestSession,
    UserResponse,
)
from mocktest.services.evaluation_queue import queue_response_evaluation
from mocktest.services.pdf_service import build_session_pdf_context
from mocktest.tasks import (
    evaluate_single_response,
    evaluate_user_response,
    transcribe_single_task,
    transcribe_task,
)


SPEAKING_TASKS = (
    "read_aloud",
    "repeat_sentence",
    "describe_image",
    "retell_lecture",
    "answer_short_question",
    "summarise_group_discussion",
    "respond_to_a_situation",
)
NO_SPEECH_SUMMARY = "No speech was detected in the recording. This question received zero."


def write_background_noise(command, **kwargs):
    """Stand in for ffmpeg: ten seconds of quiet noise, not digital silence."""
    noise = np.random.default_rng(0).normal(0, 0.001, 16000 * 10)
    sf.write(command[-1], noise, 16000)


class NoSpeechRecordingTests(TestCase):
    def setUp(self):
        media = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, media, ignore_errors=True)
        settings_override = override_settings(MEDIA_ROOT=media)
        settings_override.enable()
        self.addCleanup(settings_override.disable)

        for target in (
            patch("mocktest.tasks.subprocess.run", side_effect=write_background_noise),
            patch("celery.canvas._chain.delay"),
        ):
            target.start()
            self.addCleanup(target.stop)
        ai = patch("mocktest.tasks._run_ai_evaluation")
        self.run_ai = ai.start()
        self.addCleanup(ai.stop)

    def _question(self, task="answer_short_question"):
        mock_test = MockTest.objects.create(title=f"No speech {task}")
        section, _ = Section.objects.get_or_create(name="Speaking")
        mock_test_section = MockTestSection.objects.create(
            mock_test=mock_test, section=section, order=1,
        )
        traits = ["content"]
        if task != "answer_short_question":
            traits += ["oral_fluency", "pronunciation"]
        subsection = SubSection.objects.create(
            section=section, name=task, order=1, evaluation_type="ai",
            rubric={trait: {"max": 1} for trait in traits},
            trait_skill_map={trait: ["speaking"] for trait in traits},
        )
        question = Question.objects.create(
            mock_test_section=mock_test_section, subsection=subsection, name=task,
            text="Where do you borrow books?", correct_answer="library",
            speaking_score_max=len(traits),
        )
        MockTest.objects.filter(pk=mock_test.pk).update(is_active=True)
        return question

    def _submit(self, question):
        started = self.client.post(
            "/mocktest/start-test/",
            {"name": "Quiet student", "mocktest_id": str(question.mock_test_section.mock_test_id)},
            content_type="application/json",
        )
        session = UserMockTestSession.objects.get(session_id=started.json()["session_id"])
        saved = self.client.post("/mocktest/user-response/", {
            "session_id": session.session_id,
            "question_id": question.pk,
            "answer_audio": ContentFile(b"x" * 5000, name="recording.webm"),
        })
        self.assertEqual(saved.status_code, 201, saved.content)
        return session, UserResponse.objects.get(user_session=session)

    def _mark(self, response, heard=""):
        single = isinstance(response, SingleResponse)
        transcribe = transcribe_single_task if single else transcribe_task
        evaluate = evaluate_single_response if single else evaluate_user_response
        with patch(
            "mocktest.services.transcription._transcribe_audio_with_evidence",
            return_value=(heard, [], []),
        ):
            transcribe.apply(args=[response.pk])
        evaluate.apply(args=[response.pk, response.question_id])
        response.refresh_from_db()

    def test_every_speaking_task_scores_zero_and_finishes_the_session(self):
        for task in SPEAKING_TASKS:
            with self.subTest(task=task):
                session, response = self._submit(self._question(task))

                self._mark(response)

                session.refresh_from_db()
                evaluation = response.evaluation_result["evaluation"]
                self.assertTrue(response.evaluated, response.evaluation_error)
                self.assertEqual(response.evaluation_status, "completed")
                self.assertEqual(response.speaking_score_awarded, 0)
                self.assertEqual(evaluation["answer_status"], "no_speech")
                self.assertTrue(session.is_completed)
        self.run_ai.assert_not_called()

    def test_result_pdf_says_no_speech_was_detected(self):
        session, response = self._submit(self._question())
        self._mark(response)
        session.refresh_from_db()

        entry = build_session_pdf_context(session)["sections"][0]["subsections"][0]["responses"][0]

        self.assertIn(NO_SPEECH_SUMMARY, [item["text"] for item in entry["feedback"]])

    def test_practice_recording_without_speech_scores_zero(self):
        question = self._question()
        response = SingleResponse.objects.create(
            name="Quiet student", question=question,
            answer_audio=ContentFile(b"x" * 5000, name="recording.webm"),
        )

        self._mark(response)

        self.assertTrue(response.evaluated, response.evaluation_error)
        self.assertEqual(
            response.evaluation_result["evaluation"]["answer_status"], "no_speech",
        )

    def test_recording_that_was_never_transcribed_still_fails(self):
        session, response = self._submit(self._question())

        evaluate_user_response.apply(args=[response.pk, response.question_id])

        response.refresh_from_db()
        session.refresh_from_db()
        self.assertFalse(response.evaluated)
        self.assertEqual(response.evaluation_status, "failed")
        self.assertIn("Audio transcription is missing", response.evaluation_error)
        self.assertFalse(session.is_completed)

    def test_requeue_transcribes_again_and_marks_speech_found_the_second_time(self):
        session, response = self._submit(self._question())
        self._mark(response)
        self.run_ai.return_value = {
            "ok": True,
            "evaluation": {"scores": {"content": {"score": 1, "max": 1}}, "feedback": {}},
        }

        self.assertEqual(
            queue_response_evaluation(response), "transcription_and_evaluation",
        )
        self._mark(response, heard="library")

        session.refresh_from_db()
        self.assertEqual(response.evaluation_status, "completed")
        self.assertEqual(response.speaking_score_awarded, 1)
        self.assertNotIn("answer_status", response.evaluation_result["evaluation"])
        self.assertTrue(session.is_completed)

    def test_admin_flags_and_filters_answers_without_speech(self):
        _, silent = self._submit(self._question())
        self._mark(silent)
        _, waiting = self._submit(self._question("repeat_sentence"))
        self.client.force_login(get_user_model().objects.create_superuser("trainer"))

        page = self.client.get("/admin/mocktest/userresponse/?speech=none")

        self.assertEqual(page.status_code, 200)
        self.assertEqual([row.pk for row in page.context["cl"].result_list], [silent.pk])
        self.assertContains(page, "No speech: check recording")
        session_page = self.client.get(
            f"/admin/mocktest/usermocktestsession/{silent.user_session_id}/change/"
        )
        self.assertContains(session_page, "No speech: check recording")
        self.assertNotContains(session_page, 'name="userresponse_set-0-evaluation_status"')
        everything = self.client.get("/admin/mocktest/userresponse/")
        self.assertEqual(
            {row.pk for row in everything.context["cl"].result_list},
            {silent.pk, waiting.pk},
        )
        self.assertEqual(
            self.client.get("/admin/mocktest/singleresponse/?speech=none").status_code, 200,
        )
