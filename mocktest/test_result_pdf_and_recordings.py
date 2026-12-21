import shutil
import tempfile
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.files.base import ContentFile
from django.template.loader import render_to_string
from django.test import SimpleTestCase, TestCase, override_settings

from mocktest.models import (
    MockTest,
    MockTestSection,
    Question,
    QuestionOption,
    Section,
    SessionResult,
    SingleResponse,
    SubSection,
    UserMockTestSession,
    UserResponse,
)
from mocktest.services.correct_answers import correct_answer_for
from mocktest.services.pdf_service import build_session_pdf_context


def option(option_id, text, *, correct=False, position=None, sub_question_id=None):
    return {
        "id": option_id,
        "text": text,
        "is_correct": correct,
        "order_position": position,
        "sub_question_id": sub_question_id,
    }


class CorrectAnswerFormattingTests(SimpleTestCase):
    def test_single_and_multiple_choice_list_the_correct_options(self):
        question = {"options": [option(1, "Paris", correct=True), option(2, "Rome")]}
        self.assertEqual(correct_answer_for("mc_single", question)["lines"], ["Paris"])

        question = {"options": [
            option(1, "Red", correct=True), option(2, "Blue"), option(3, "Green", correct=True),
        ]}
        self.assertEqual(correct_answer_for("l_mc_multiple", question)["lines"], ["Red", "Green"])

    def test_reorder_paragraphs_lists_the_correct_order(self):
        question = {"options": [
            option(7, "Third", position=3), option(8, "First", position=1), option(9, "Second", position=2),
        ]}
        self.assertEqual(
            correct_answer_for("reorder_paragraphs", question)["lines"],
            ["1. First", "2. Second", "3. Third"],
        )

    def test_drag_and_drop_lists_the_word_for_each_blank(self):
        question = {"options": [
            option(1, "river", correct=True, position=2),
            option(2, "decoy"),
            option(3, "bank", correct=True, position=1),
        ]}
        self.assertEqual(
            correct_answer_for("fib_drag_drop", question)["lines"],
            ["Blank 1: bank", "Blank 2: river"],
        )

    def test_dropdown_lists_the_correct_choice_for_each_blank(self):
        question = {
            "options": [option(5, "ran", correct=True, sub_question_id=11)],
            "sub_questions": [
                {"id": 12, "blank_number": 2, "options": [option(6, "quickly", correct=True), option(7, "quick")]},
                {"id": 11, "blank_number": 1, "options": [option(5, "ran", correct=True), option(8, "run")]},
            ],
        }
        self.assertEqual(
            correct_answer_for("fib_dropdown", question)["lines"],
            ["Blank 1: ran", "Blank 2: quickly"],
        )

    def test_listening_blanks_use_blank_answers_or_the_delimited_key(self):
        question = {"sub_questions": [
            {"id": 2, "blank_number": 2, "correct_answer": "climate"},
            {"id": 1, "blank_number": 1, "correct_answer": "Global"},
        ]}
        self.assertEqual(
            correct_answer_for("l_fill_in_blanks", question)["lines"],
            ["Blank 1: Global", "Blank 2: climate"],
        )
        self.assertEqual(
            correct_answer_for("l_fill_in_blanks", {"correct_answer": "Global, climate"})["lines"],
            ["Blank 1: Global", "Blank 2: climate"],
        )

    def test_highlight_incorrect_words_names_each_wrong_word(self):
        question = {
            "text": "The students studied in the library every evening.",
            "correct_answer": "The students worked in the library every morning.",
        }
        self.assertEqual(
            correct_answer_for("highlight_incorrect_words", question)["lines"],
            ['studied (recording says "worked")', 'evening (recording says "morning")'],
        )

    def test_text_keys_and_model_answers(self):
        dictation = correct_answer_for("write_from_dictation", {"correct_answer": "Lectures start at nine."})
        self.assertEqual(dictation, {"label": "Correct answer", "lines": ["Lectures start at nine."]})

        essay = correct_answer_for("write_essay", {"correct_answer": "A model essay."})
        self.assertEqual(essay, {"label": "Model answer", "lines": ["A model essay."]})

    def test_nothing_is_shown_when_no_key_is_configured(self):
        self.assertEqual(correct_answer_for("write_essay", {"correct_answer": None})["lines"], [])
        self.assertEqual(correct_answer_for("mc_single", {"options": [option(1, "A")]})["lines"], [])
        self.assertEqual(correct_answer_for("highlight_incorrect_words", {"text": "Words"})["lines"], [])


class ResultPdfCorrectAnswerTests(TestCase):
    def setUp(self):
        self.mock_test = MockTest.objects.create(title="PDF answer key exam")
        section = Section.objects.create(name="Reading")
        self.mts = MockTestSection.objects.create(mock_test=self.mock_test, section=section, order=1)
        subsection = SubSection.objects.create(
            section=section, name="mc_single", order=1, evaluation_type="rule",
        )
        self.question = Question.objects.create(
            mock_test_section=self.mts, subsection=subsection, name="R-1",
            text="Pick the capital of France.", reading_score_max=1,
        )
        self.right = QuestionOption.objects.create(question=self.question, option_text="Paris", is_correct=True)
        self.wrong = QuestionOption.objects.create(question=self.question, option_text="Rome")
        MockTest.objects.filter(pk=self.mock_test.pk).update(is_active=True)

    def _response_entry(self, context):
        return context["sections"][0]["subsections"][0]["responses"][0]

    @patch("mocktest.tasks.evaluate_user_response.delay")
    def test_finalized_pdf_shows_the_correct_answer(self, _):
        started = self.client.post(
            "/mocktest/start-test/",
            {"name": "Candidate", "mocktest_id": str(self.mock_test.pk)},
            content_type="application/json",
        )
        session = UserMockTestSession.objects.get(session_id=started.json()["session_id"])
        self.client.post(
            "/mocktest/user-response/",
            {"session_id": session.session_id, "question_name": "R-1", "answer": self.wrong.pk},
        )
        saved = UserResponse.objects.get(user_session=session)
        saved.evaluated = True
        saved.evaluation_status = "completed"
        saved.evaluation_result = {"ok": True, "evaluation": {"scores": {}, "feedback": {}}}
        saved.save(update_fields=["evaluated", "evaluation_status", "evaluation_result"])
        session.aggregate_scores()
        session.refresh_from_db()

        context = build_session_pdf_context(session)
        entry = self._response_entry(context)

        self.assertEqual(context["meta"]["result_version"], 1)
        self.assertEqual(entry["answer"], "Rome")
        self.assertEqual(entry["correct_answer"], {"label": "Correct answer", "lines": ["Paris"]})
        html = render_to_string("pdf/session_report.html", context)
        self.assertIn("<strong>Correct answer:</strong>", html)
        self.assertIn("Paris", html)

    def test_pdf_for_a_session_without_a_manifest_shows_the_correct_answer(self):
        session = UserMockTestSession.objects.create(
            name="Older candidate", session_id="legacy-pdf-session", mock_test=self.mock_test,
        )
        UserResponse.objects.create(
            user_session=session, question=self.question, mock_test=self.mock_test,
            answer_data=self.wrong.pk, evaluated=True, evaluation_status="completed",
        )

        entry = self._response_entry(build_session_pdf_context(session))

        self.assertEqual(entry["correct_answer"]["lines"], ["Paris"])


class ResultPdfScoreTableTests(TestCase):
    def setUp(self):
        self.mock_test = MockTest.objects.create(title="Score table exam")
        reading = Section.objects.create(name="Reading")
        listening = Section.objects.create(name="Listening")
        self.reading_mts = MockTestSection.objects.create(mock_test=self.mock_test, section=reading, order=1)
        listening_mts = MockTestSection.objects.create(mock_test=self.mock_test, section=listening, order=2)
        choice = SubSection.objects.create(section=reading, name="mc_single", order=1, evaluation_type="rule")
        words = SubSection.objects.create(
            section=listening, name="highlight_incorrect_words", order=1, evaluation_type="rule",
        )
        self.choice = Question.objects.create(
            mock_test_section=self.reading_mts, subsection=choice, name="R-1", text="Pick one.",
            reading_score_max=4,
        )
        self.words = Question.objects.create(
            mock_test_section=listening_mts, subsection=words, name="L-1", text="Find the words.",
            reading_score_max=2, listening_score_max=10,
        )

    def _session(self, **fields):
        return UserMockTestSession.objects.create(
            name="Candidate", session_id="score-table-session", mock_test=self.mock_test, **fields,
        )

    def _finalized_context(self):
        session = self._session(finalized_result_version=1)

        def item(question, section, subsection, maxima, scores):
            return {
                "order": question.pk, "question_id": question.pk, "section": section,
                "subsection": subsection, "status": "answered", "question": {"text": question.text},
                "skill_maxima": maxima,
                "response": {"id": question.pk, "answer_data": "", "scores": scores} if scores else None,
            }

        SessionResult.objects.create(
            session=session, version=1, engine_version="test", scoring_mode=session.scoring_mode,
            expected_question_count=2, resolved_question_count=2, evaluated_response_count=1,
            overall_score=39.38, content_hash="score-table",
            skill_scores={
                "speaking": {"awarded": 0, "maximum": 0, "scaled": 0},
                "writing": {"awarded": 0, "maximum": 0, "scaled": 0},
                "reading": {"awarded": 2, "maximum": 6, "scaled": 30},
                "listening": {"awarded": 5, "maximum": 10, "scaled": 45},
            },
            response_snapshot=[
                item(self.choice, "Reading", "mc_single", {"reading": 4}, None),
                item(self.words, "Listening", "highlight_incorrect_words",
                     {"speaking": 0, "reading": 2, "listening": 10}, {"reading": 2, "listening": 5}),
            ],
        )
        return build_session_pdf_context(session)

    def test_finalized_pdf_shows_how_the_marks_make_the_overall_score(self):
        context = self._finalized_context()

        self.assertEqual(context["score_table"], {
            "rows": [
                {"label": "Reading", "awarded": 2.0, "maximum": 6.0, "scaled": 30},
                {"label": "Listening", "awarded": 5.0, "maximum": 10.0, "scaled": 45},
            ],
            "total": {"awarded": 7.0, "maximum": 16.0, "scaled": 39.38},
        })
        html = render_to_string("pdf/session_report.html", context)
        self.assertIn("How the overall score is worked out", html)
        self.assertIn("7.00 ÷ 16.00 × 90 = 39.38", html)

    def test_each_question_shows_marks_only_for_the_skills_it_tests(self):
        context = self._finalized_context()
        unanswered = context["sections"][0]["subsections"][0]["responses"][0]
        answered = context["sections"][1]["subsections"][0]["responses"][0]

        self.assertEqual(unanswered["skill_marks"], [{"label": "Reading", "awarded": 0.0, "maximum": 4.0}])
        self.assertEqual(answered["skill_marks"], [
            {"label": "Reading", "awarded": 2.0, "maximum": 2.0},
            {"label": "Listening", "awarded": 5.0, "maximum": 10.0},
        ])
        html = " ".join(render_to_string("pdf/session_report.html", context).split())
        self.assertIn("Reading 2.00 / 2.00 | Listening 5.00 / 10.00", html)
        self.assertNotIn("Speaking: 0.00", html)

    def _older_context(self, total_score):
        session = self._session(total_score=total_score)
        for question, scores in (
            (self.choice, {"reading_score_awarded": 0}),
            (self.words, {"reading_score_awarded": 2, "listening_score_awarded": 5}),
        ):
            UserResponse.objects.create(
                user_session=session, question=question, mock_test=self.mock_test,
                answer_data="", evaluated=True, evaluation_status="completed", **scores,
            )
        return build_session_pdf_context(session)

    def test_older_session_shows_the_same_table(self):
        context = self._older_context(39.38)

        self.assertEqual(context["score_table"]["total"], {"awarded": 7.0, "maximum": 16.0, "scaled": 39.38})
        entry = context["sections"][1]["subsections"][0]["responses"][0]
        self.assertEqual(entry["skill_marks"][1], {"label": "Listening", "awarded": 5.0, "maximum": 10.0})

    def test_table_is_left_out_when_the_marks_do_not_make_the_stored_score(self):
        context = self._older_context(50)

        self.assertIsNone(context["score_table"])
        self.assertNotIn(
            "How the overall score is worked out", render_to_string("pdf/session_report.html", context),
        )


class ResultPdfTrainerFeedbackTests(TestCase):
    def setUp(self):
        self.mock_test = MockTest.objects.create(title="Feedback exam")
        writing = Section.objects.create(name="Writing")
        mts = MockTestSection.objects.create(mock_test=self.mock_test, section=writing, order=1)
        self.swt = Question.objects.create(
            mock_test_section=mts, name="SWT-1", text="Summarise.", writing_score_max=7,
            subsection=SubSection.objects.create(section=writing, name="summarize_written_text", order=1),
        )
        self.wfd = Question.objects.create(
            mock_test_section=mts, name="WFD-1", text="Type it.", writing_score_max=7,
            subsection=SubSection.objects.create(
                section=writing, name="write_from_dictation", order=2, evaluation_type="rule",
            ),
        )
        self.session = UserMockTestSession.objects.create(
            name="Candidate", session_id="feedback-pdf-session", mock_test=self.mock_test,
        )

    def _entry(self, question, answer, evaluation_result):
        UserResponse.objects.create(
            user_session=self.session, question=question, mock_test=self.mock_test, answer_data=answer,
            evaluated=True, evaluation_status="completed", evaluation_result=evaluation_result,
        )
        context = build_session_pdf_context(self.session)
        entry = next(
            r for s in context["sections"] for sub in s["subsections"] for r in sub["responses"]
            if r["question"] == question.text
        )
        return entry, " ".join(render_to_string("pdf/session_report.html", context).split())

    def test_writing_answers_show_their_word_count_and_limit(self):
        entry, html = self._entry(self.swt, "Cities grow quickly; moreover, they need new parks.", {})

        self.assertEqual(entry["word_count"], {"count": 8, "minimum": 5, "maximum": 75})
        self.assertIn("<strong>Word count:</strong> 8 (allowed 5–75)", html)
        dictation, _ = self._entry(self.wfd, "Students gather.", {})
        self.assertIsNone(dictation["word_count"])

    def test_a_forced_zero_shows_its_reason_and_the_marks_it_replaced(self):
        entry, html = self._entry(self.swt, "An answer.", {"ok": True, "evaluation": {
            "scores": {"content": {"score": 0.0, "max": 2.0}, "form": {"score": 0.0, "max": 1.0}},
        }, "score_overrides": [{
            "code": "repetitive_template_answer", "applied": True,
            "reason": "Large portion of answer consists of repeated descriptive patterns.",
            "original_scores": {"content": {"score": 2.0, "max": 2.0}, "form": {"score": 1.0, "max": 1.0}},
        }]})

        self.assertEqual(entry["score_overrides"], [{
            "reason": "Large portion of answer consists of repeated descriptive patterns.",
            "original": "Content 2 / 2, Form 1 / 1",
        }])
        self.assertIn(
            "<strong>Marked zero:</strong> Large portion of answer consists of repeated descriptive patterns. "
            "Marks before this check: Content 2 / 2, Form 1 / 1.", html,
        )

    def test_long_decimal_marks_are_rounded(self):
        entry, html = self._entry(self.wfd, "Students gather.", {"ok": True, "evaluation": {
            "scores": {"listening_and_writing": {"score": 0.7272727272727273, "max": 1.0}},
        }})

        self.assertEqual(entry["scores"][0]["score"], 0.73)
        self.assertIn("Listening And Writing: 0.73 / 1.0", html)
        self.assertNotIn("0.7272", html)


class CandidateNameInAdminTests(TestCase):
    def test_user_responses_list_shows_the_candidate_instead_of_an_object_number(self):
        mock_test = MockTest.objects.create(title="Names exam")
        section = Section.objects.create(name="Reading")
        mts = MockTestSection.objects.create(mock_test=mock_test, section=section, order=1)
        subsection = SubSection.objects.create(
            section=section, name="mc_single", order=1, evaluation_type="rule",
        )
        question = Question.objects.create(
            mock_test_section=mts, subsection=subsection, name="R-1", text="Pick.", reading_score_max=1,
        )
        session = UserMockTestSession.objects.create(
            name="Asha Nair", session_id="fcab7cb0-28f1-40cf-8153-318a9175e1dc", mock_test=mock_test,
        )
        UserResponse.objects.create(user_session=session, question=question, mock_test=mock_test)
        self.client.force_login(get_user_model().objects.create_superuser("boss", "", "pw-unused"))

        page = self.client.get("/admin/mocktest/userresponse/").content.decode()

        self.assertIn("Asha Nair (fcab7cb0)", page)
        self.assertNotIn("UserMockTestSession object", page)


class RecordingFileNameTests(TestCase):
    def setUp(self):
        self.media = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.media, ignore_errors=True)
        override = override_settings(MEDIA_ROOT=self.media)
        override.enable()
        self.addCleanup(override.disable)

        self.mock_test = MockTest.objects.create(title="Recording names exam")
        section = Section.objects.create(name="Speaking")
        mts = MockTestSection.objects.create(mock_test=self.mock_test, section=section, order=1)
        subsection = SubSection.objects.create(section=section, name="read_aloud", order=1)
        self.question = Question.objects.create(
            mock_test_section=mts, subsection=subsection, name="RA 12 - Climate", text="Read this.",
        )

    def test_exam_recording_is_named_after_the_candidate(self):
        session = UserMockTestSession.objects.create(
            name="Anjali Menon", session_id="3f2a9c1b-7d4e-4c1a-9b2f-1234567890ab", mock_test=self.mock_test,
        )
        response = UserResponse.objects.create(
            user_session=session, question=self.question, mock_test=self.mock_test,
            answer_audio=ContentFile(b"audio", name="answer.webm"),
        )

        self.assertEqual(
            response.answer_audio.name,
            "response/audio/anjali-menon_3f2a9c1b_ra-12-climate.webm",
        )

    def test_names_without_usable_letters_and_long_names_stay_valid(self):
        session = UserMockTestSession.objects.create(
            name="***", session_id="abc", mock_test=self.mock_test,
        )
        response = UserResponse.objects.create(
            user_session=session, question=self.question, mock_test=self.mock_test,
            answer_audio=ContentFile(b"audio", name="answer.webm"),
        )
        self.assertEqual(response.answer_audio.name, "response/audio/candidate_abc_ra-12-climate.webm")

        long_session = UserMockTestSession.objects.create(
            name="A" * 200, session_id="f" * 36, mock_test=self.mock_test,
        )
        long_response = UserResponse.objects.create(
            user_session=long_session, question=self.question, mock_test=self.mock_test,
            answer_audio=ContentFile(b"audio", name="answer.webm"),
        )
        self.assertLessEqual(len(long_response.answer_audio.name), 100)
        self.assertTrue(long_response.answer_audio.name.startswith("response/audio/" + "a" * 30 + "_"))

    def test_second_recording_for_the_same_name_does_not_overwrite_the_first(self):
        session = UserMockTestSession.objects.create(
            name="Anjali Menon", session_id="3f2a9c1b", mock_test=self.mock_test,
        )
        first = UserResponse.objects.create(
            user_session=session, question=self.question, mock_test=self.mock_test,
            answer_audio=ContentFile(b"first", name="answer.webm"),
        )
        UserResponse.objects.filter(pk=first.pk).delete()
        second = UserResponse.objects.create(
            user_session=session, question=self.question, mock_test=self.mock_test,
            answer_audio=ContentFile(b"second", name="answer.webm"),
        )
        self.assertNotEqual(first.answer_audio.name, second.answer_audio.name)

    def test_practice_recording_is_named_after_the_candidate(self):
        response = SingleResponse.objects.create(
            name="Rahul K", question=self.question,
            answer_audio=ContentFile(b"audio", name="answer.webm"),
        )
        self.assertEqual(response.answer_audio.name, "response/audio/practice_rahul-k_ra-12-climate.webm")


@patch("mocktest.views.can_download_session_pdf", return_value=True)
@patch("mocktest.views.generate_session_pdf", return_value=b"%PDF-1.7 answer key")
class SessionPdfAccessTests(TestCase):
    def setUp(self):
        self.mock_test = MockTest.objects.create(title="PDF access exam")
        self.session = UserMockTestSession.objects.create(
            name="Candidate", session_id="pdf-access-session", mock_test=self.mock_test,
        )
        self.url = f"/mocktest/sessions/{self.session.session_id}/pdf/"
        users = get_user_model().objects
        self.staff = users.create_user(username="trainer", password="pw-unused", is_staff=True)
        self.student = users.create_user(username="student", password="pw-unused")

    def test_anyone_without_a_login_is_refused(self, generate_pdf, _):
        response = self.client.get(self.url)

        self.assertEqual(response.status_code, 403)
        generate_pdf.assert_not_called()

    def test_a_logged_in_user_who_is_not_staff_is_refused(self, generate_pdf, _):
        self.client.force_login(self.student)

        response = self.client.get(self.url)

        self.assertEqual(response.status_code, 403)
        generate_pdf.assert_not_called()

    def test_refused_requests_do_not_reveal_whether_a_session_exists(self, generate_pdf, _):
        response = self.client.get("/mocktest/sessions/no-such-session/pdf/")

        self.assertEqual(response.status_code, 403)

    def test_staff_can_download_the_pdf(self, generate_pdf, _):
        self.client.force_login(self.staff)

        response = self.client.get(self.url)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(b"".join(response.streaming_content), b"%PDF-1.7 answer key")
        generate_pdf.assert_called_once_with(self.session)
