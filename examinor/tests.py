from unittest.mock import patch
from types import SimpleNamespace

from django.test import SimpleTestCase, TestCase
from django.test import override_settings

from examinor.scoring.validators import (
    validate_and_normalize_evaluation_result,
    validate_and_normalize_language_feedback,
)
from examinor.models import EvaluationCache
from examinor.services.evaluator import evaluate_with_openai
from examinor.services.orchestrator import (
    run_evaluation,
    run_evaluation_for_subsection,
    save_evaluation_cache,
)
from examinor.services.prompt_builder import build_prompt, normalize_answer_text
from examinor.services.rule_evaluator import run_rule_evaluation, uses_rule_evaluation
from examinor.services.explanation_drafter import draft_question_explanation
from mocktest.services.transcription import transcribe_audio
from mocktest.models import Question, QuestionOption, Section, SubQuestion, SubSection


class EvaluationResultValidatorTests(SimpleTestCase):
    def test_accepts_and_normalizes_valid_scores(self):
        result = {
            "ok": True,
            "evaluation": {
                "scores": {
                    "content": {"score": "2", "max": "3"},
                    "form": {"score": 1, "max": 2},
                }
            },
        }
        rubric = {
            "content": {"max": 3},
            "form": {"max": 2},
        }

        is_valid, normalized, error = validate_and_normalize_evaluation_result(result, rubric)

        self.assertTrue(is_valid)
        self.assertIsNone(error)
        self.assertEqual(normalized["evaluation"]["scores"]["content"]["score"], 2.0)
        self.assertEqual(normalized["evaluation"]["scores"]["content"]["max"], 3.0)
        self.assertEqual(normalized["evaluation"]["weighted_score"], 3.0)
        self.assertEqual(normalized["evaluation"]["max_score"], 5.0)

    def test_rejects_missing_rubric_key(self):
        result = {
            "ok": True,
            "evaluation": {
                "scores": {
                    "content": {"score": 2, "max": 3},
                }
            },
        }
        rubric = {
            "content": {"max": 3},
            "form": {"max": 2},
        }

        is_valid, normalized, error = validate_and_normalize_evaluation_result(result, rubric)

        self.assertFalse(is_valid)
        self.assertIsNone(normalized)
        self.assertIn("missing rubric score keys", error)

    def test_rejects_score_above_max(self):
        result = {
            "ok": True,
            "evaluation": {
                "scores": {
                    "content": {"score": 4, "max": 3},
                }
            },
        }
        rubric = {
            "content": {"max": 3},
        }

        is_valid, normalized, error = validate_and_normalize_evaluation_result(result, rubric)

        self.assertFalse(is_valid)
        self.assertIsNone(normalized)
        self.assertIn("exceeds max", error)

    def test_language_feedback_rejects_missing_and_contradictory_annotations(self):
        result = {
            "ok": True,
            "evaluation": {
                "scores": {
                    "grammar": {"score": 1, "max": 2},
                    "spelling": {"score": 2, "max": 2},
                },
                "feedback": {
                    "errors": [{"type": "spelling", "text": "okay"}],
                },
            },
        }

        valid, normalized, error = validate_and_normalize_language_feedback(
            result,
            "This sentence is okay.",
        )

        self.assertFalse(valid)
        self.assertIsNone(normalized)
        self.assertIn("Grammar is below maximum", error)

    def test_language_feedback_requires_exact_candidate_text(self):
        result = {
            "ok": True,
            "evaluation": {
                "scores": {"grammar": {"score": 0, "max": 2}},
                "feedback": {
                    "errors": [{"type": "grammar", "text": "missing words"}],
                },
            },
        }

        valid, normalized, error = validate_and_normalize_language_feedback(
            result,
            "The saved answer does not contain that phrase.",
        )

        self.assertFalse(valid)
        self.assertIsNone(normalized)
        self.assertIn("exact substring", error)

    def test_language_feedback_adds_missing_terminal_punctuation_annotation(self):
        result = {
            "ok": True,
            "evaluation": {
                "scores": {
                    "grammar": {"score": 1, "max": 2},
                    "spelling": {"score": 2, "max": 2},
                },
                "feedback": {"errors": []},
            },
        }

        valid, normalized, error = validate_and_normalize_language_feedback(
            result,
            "This is otherwise grammatically correct",
        )

        self.assertTrue(valid)
        self.assertIsNone(error)
        self.assertEqual(
            normalized["evaluation"]["feedback"]["errors"],
            [{
                "type": "grammar",
                "text": "correct",
                "suggestion": "correct.",
                "explanation": "The final sentence is missing terminal punctuation.",
            }],
        )


class OpenAIServiceConfigurationTests(SimpleTestCase):
    @override_settings(OPENAI_API_KEY="")
    def test_evaluator_returns_structured_error_when_key_missing(self):
        result = evaluate_with_openai("prompt", "hash-1")

        self.assertFalse(result["success"])
        self.assertEqual(result["error"], "OPENAI_API_KEY is missing")
        self.assertEqual(result["prompt_hash"], "hash-1")

    @override_settings(OPENAI_WHISPER_API_KEY="")
    def test_transcription_raises_clear_error_when_key_missing(self):
        with self.assertRaisesRegex(RuntimeError, "OPENAI_WHISPER_API_KEY is missing"):
            transcribe_audio("/tmp/nonexistent-audio.wav")


@override_settings(STRICT_FORM_POLICY_ENABLED=False)
class EvaluationOrchestratorTests(TestCase):
    def test_name_based_evaluation_rejects_duplicate_subsections(self):
        section = Section.objects.create(name="Writing")
        SubSection.objects.create(
            section=section,
            name="write_essay",
            rubric={"content": {"max": 3}},
        )
        SubSection.objects.create(
            section=section,
            name="write_essay",
            rubric={"content": {"max": 5}},
        )

        result = run_evaluation(
            "write_essay",
            "Question text",
            {"answer_data": "Answer text"},
        )

        self.assertFalse(result["ok"])
        self.assertIn("Duplicate subsection name", result["error"])

    @patch("examinor.services.orchestrator.evaluate_with_openai")
    def test_summarize_spoken_text_requires_reference_material(self, mock_evaluate):
        section = Section.objects.create(name="Listening")
        subsection = SubSection.objects.create(
            section=section,
            name="summarize_spoken_text",
            rubric={"content": {"max": 4}},
        )

        result = run_evaluation_for_subsection(
            subsection,
            "SST-1",
            {"answer_data": "Candidate summary"},
        )

        self.assertFalse(result["ok"])
        self.assertIn("requires a reference transcript", result["error"])
        mock_evaluate.assert_not_called()

    def test_highlight_incorrect_words_uses_rule_evaluation(self):
        section = Section.objects.create(name="Listening")
        subsection = SubSection.objects.create(
            section=section,
            name="highlight_incorrect_words",
            evaluation_type="ai",
            rubric={"listening_and_reading": {"max": 3}},
        )

        self.assertTrue(uses_rule_evaluation(subsection))

    @patch("examinor.services.orchestrator.evaluate_with_openai")
    def test_object_based_evaluation_uses_linked_subsection_rubric(self, mock_evaluate):
        section = Section.objects.create(name="Writing")
        SubSection.objects.create(
            section=section,
            name="write_essay",
            rubric={"content": {"max": 3}},
        )
        linked_subsection = SubSection.objects.create(
            section=section,
            name="write_essay",
            rubric={"content": {"max": 5}},
        )
        mock_evaluate.return_value = {
            "success": True,
            "data": {
                "scores": {"content": {"score": 4, "max": 5}},
                "weighted_score": 4,
                "max_score": 5,
            },
        }

        result = run_evaluation_for_subsection(
            linked_subsection,
            "Question text",
            {"answer_data": "Answer text"},
        )

        self.assertTrue(result["ok"])
        prompt = mock_evaluate.call_args.args[0]
        self.assertIn('"content":{"max":5,', prompt)

    @patch("examinor.services.orchestrator.evaluate_with_openai")
    def test_language_evaluation_repairs_inconsistent_annotations_once(self, mock_evaluate):
        section = Section.objects.create(name="Writing")
        subsection = SubSection.objects.create(
            section=section,
            name="write_essay",
            rubric={"grammar": {"max": 2}, "spelling": {"max": 2}},
        )
        mock_evaluate.side_effect = [
            {
                "success": True,
                "data": {
                    "scores": {
                        "grammar": {"score": 1, "max": 2},
                        "spelling": {"score": 2, "max": 2},
                    },
                    "feedback": {"errors": []},
                },
            },
            {
                "success": True,
                "data": {
                    "scores": {
                        "grammar": {"score": 1, "max": 2},
                        "spelling": {"score": 2, "max": 2},
                    },
                    "feedback": {
                        "errors": [{
                            "type": "grammar",
                            "text": "This are",
                            "suggestion": "This is",
                            "explanation": "Subject-verb agreement.",
                        }],
                    },
                },
            },
        ]

        result = run_evaluation_for_subsection(
            subsection,
            "Question text",
            {"answer_data": "This are incorrect."},
        )

        self.assertTrue(result["ok"])
        self.assertEqual(mock_evaluate.call_count, 2)
        self.assertIn("FINAL LANGUAGE-ANNOTATION AUDIT", mock_evaluate.call_args.args[0])

    @patch("examinor.services.orchestrator.evaluate_with_openai")
    def test_language_audit_runs_at_full_marks_and_preserves_other_scores(self, mock_evaluate):
        section = Section.objects.create(name="Writing")
        subsection = SubSection.objects.create(
            section=section,
            name="write_essay",
            rubric={
                "content": {"max": 3},
                "grammar": {"max": 2},
                "spelling": {"max": 2},
            },
        )
        first = {
            "scores": {
                "content": {"score": 2, "max": 3},
                "grammar": {"score": 2, "max": 2},
                "spelling": {"score": 2, "max": 2},
            },
            "feedback": {"errors": []},
        }
        audited = {
            "scores": {
                "content": {"score": 0, "max": 3},
                "grammar": {"score": 1, "max": 2},
                "spelling": {"score": 2, "max": 2},
            },
            "feedback": {"errors": []},
        }
        mock_evaluate.side_effect = [
            {"success": True, "data": first},
            {"success": True, "data": audited},
        ]

        result = run_evaluation_for_subsection(
            subsection,
            "Question text",
            {"answer_data": "A grammatically correct response without a period"},
        )

        self.assertTrue(result["ok"])
        self.assertEqual(mock_evaluate.call_count, 2)
        self.assertEqual(result["evaluation"]["scores"]["content"]["score"], 2)
        self.assertEqual(result["evaluation"]["scores"]["grammar"]["score"], 1)
        self.assertEqual(
            result["evaluation"]["feedback"]["errors"][-1]["text"],
            "period",
        )

    @patch("examinor.services.orchestrator.evaluate_with_openai")
    def test_invalid_rubric_score_gets_one_bounded_repair(self, mock_evaluate):
        section = Section.objects.create(name="Writing")
        subsection = SubSection.objects.create(
            section=section,
            name="write_essay",
            rubric={
                "content": {"max": 6},
                "vocabulary_range": {"max": 2},
            },
        )
        invalid = {
            "scores": {
                "content": {"score": 5, "max": 6},
                "vocabulary_range": {"score": 5, "max": 2},
            },
            "weighted_score": 10,
            "max_score": 8,
        }
        repaired = {
            "scores": {
                "content": {"score": 0, "max": 6},
                "vocabulary_range": {"score": 2, "max": 2},
            },
            "weighted_score": 2,
            "max_score": 8,
        }
        mock_evaluate.side_effect = [
            {"success": True, "data": invalid},
            {"success": True, "data": invalid},
            {"success": True, "data": repaired},
        ]

        result = run_evaluation_for_subsection(
            subsection,
            "Question text",
            {"answer_data": "Candidate essay."},
        )

        self.assertTrue(result["ok"])
        self.assertEqual(mock_evaluate.call_count, 3)
        repair_prompt = mock_evaluate.call_args.args[0]
        self.assertIn("FINAL RUBRIC VALIDATION REPAIR", repair_prompt)
        self.assertIn("vocabulary_range", repair_prompt)
        self.assertIn("exceeds max", repair_prompt)
        self.assertEqual(
            result["evaluation"]["scores"]["content"]["score"],
            5,
        )
        self.assertEqual(
            result["evaluation"]["scores"]["vocabulary_range"]["score"],
            2,
        )
        self.assertEqual(result["evaluation"]["weighted_score"], 7)
        self.assertEqual(result["evaluation"]["max_score"], 8)

    @patch("examinor.services.orchestrator.evaluate_with_openai")
    def test_invalid_rubric_score_fails_after_single_repair(self, mock_evaluate):
        section = Section.objects.create(name="Writing")
        subsection = SubSection.objects.create(
            section=section,
            name="write_essay",
            rubric={"vocabulary_range": {"max": 2}},
        )
        invalid = {
            "scores": {
                "vocabulary_range": {"score": 5, "max": 2},
            },
        }
        mock_evaluate.side_effect = [
            {"success": True, "data": invalid},
            {"success": True, "data": invalid},
            {"success": True, "data": invalid},
        ]

        result = run_evaluation_for_subsection(
            subsection,
            "Question text",
            {"answer_data": "Candidate essay."},
        )

        self.assertFalse(result["ok"])
        self.assertEqual(mock_evaluate.call_count, 3)
        self.assertIn("exceeds max", result["error"])
        self.assertEqual(
            result["code"],
            "provider_output_validation_failed",
        )
        self.assertTrue(result["retryable"])

    @override_settings(OPENAI_EVALUATION_MODEL="new-model")
    @patch("examinor.services.orchestrator.evaluate_with_openai")
    def test_cache_is_scoped_by_evaluation_model(self, mock_evaluate):
        section = Section.objects.create(name="Writing")
        subsection = SubSection.objects.create(
            section=section,
            name="write_essay",
            rubric={"content": {"max": 5}},
        )
        prompt, prompt_hash = build_prompt(
            "write_essay",
            "Question text",
            {"answer_data": "Answer text"},
            {"content": {"max": 5}},
        )
        EvaluationCache.objects.create(
            prompt_hash=prompt_hash,
            model="old-model",
            result={
                "scores": {"content": {"score": 1, "max": 5}},
                "weighted_score": 1,
                "max_score": 5,
            },
        )
        mock_evaluate.return_value = {
            "success": True,
            "data": {
                "scores": {"content": {"score": 4, "max": 5}},
                "weighted_score": 4,
                "max_score": 5,
            },
        }

        result = run_evaluation_for_subsection(
            subsection,
            "Question text",
            {"answer_data": "Answer text"},
        )

        self.assertTrue(result["ok"])
        self.assertEqual(result["model"], "new-model")
        self.assertFalse(result.get("cached", False))
        self.assertEqual(result["evaluation"]["weighted_score"], 4)
        self.assertEqual(mock_evaluate.call_args.args[0], prompt)
        self.assertTrue(
            EvaluationCache.objects.filter(
                prompt_hash=prompt_hash,
                model="new-model",
            ).exists()
        )

    def test_cache_write_race_reuses_existing_result(self):
        EvaluationCache.objects.create(
            prompt_hash="hash-1",
            model="model-1",
            result={"weighted_score": 2},
        )
        from django.db import IntegrityError

        with patch(
            "examinor.services.orchestrator.EvaluationCache.objects.create",
            side_effect=IntegrityError("duplicate"),
        ):
            result = save_evaluation_cache(
                "hash-1",
                "model-1",
                {"weighted_score": 5},
            )

        self.assertEqual(result, {"weighted_score": 2})


class PromptBuilderTests(SimpleTestCase):
    def test_normalizes_common_text_answer_payloads(self):
        self.assertEqual(
            normalize_answer_text({"text": "Candidate answer"}),
            "Candidate answer",
        )
        self.assertEqual(
            normalize_answer_text({"answer": {"text": "Nested answer"}}),
            "Nested answer",
        )
        self.assertEqual(
            normalize_answer_text(["one", {"text": "two"}]),
            "one\ntwo",
        )

    def test_prompt_uses_candidate_text_not_raw_python_dict(self):
        prompt, _ = build_prompt(
            "write_essay",
            "Question text",
            {"answer_data": {"text": "Candidate answer"}},
            {"content": {"max": 3}},
        )

        self.assertIn('"""Candidate answer"""', prompt)
        self.assertNotIn("{'text': 'Candidate answer'}", prompt)

    def test_writing_prompt_requests_exact_spelling_and_grammar_errors(self):
        prompt, _ = build_prompt(
            "write_essay",
            "Question text",
            {"answer_data": "This are a bad sentnce."},
            {"grammar": {"max": 2}, "spelling": {"max": 2}},
        )

        self.assertIn('"errors":[{', prompt)
        self.assertIn('"type":"<spelling or grammar>"', prompt)
        self.assertIn("exact, case-preserving substring", prompt)
        self.assertIn("Do not include style preferences as grammar errors", prompt)
        self.assertIn(
            '"taking about" -> "talking about" is\n  spelling, not grammar',
            prompt,
        )
        self.assertIn(
            "Use grammar for sentence structure, agreement, tense, word order, and punctuation",
            prompt,
        )

    def test_writing_prompt_includes_full_exam_length_answer_and_rubric_bands(self):
        answer = "A" * 2086
        prompt, _ = build_prompt(
            "write_essay",
            "Question text",
            {"answer_data": answer},
            {
                "grammar": {
                    "0": "Contains mostly ungrammatical structures.",
                    "2": "Shows consistently correct grammar.",
                },
            },
        )

        self.assertIn(answer, prompt)
        self.assertIn("Contains mostly ungrammatical structures.", prompt)
        self.assertNotIn("…", prompt)

    def test_structured_answer_fallback_is_stable_json(self):
        first = normalize_answer_text({"b": 2, "a": 1})
        second = normalize_answer_text({"a": 1, "b": 2})

        self.assertEqual(first, second)
        self.assertEqual(first, '{"a": 1, "b": 2}')

    def test_summarize_spoken_text_prompt_is_grounded_and_requests_specific_feedback(self):
        prompt, _ = build_prompt(
            "summarize_spoken_text",
            "SST-1",
            {
                "answer_data": "Candidate summary",
                "reference_answer": "The lecture explains cultural exchange.",
            },
            {"content": {"max": 4}},
        )

        self.assertIn('"""The lecture explains cultural exchange."""', prompt)
        self.assertIn('"strengths"', prompt)
        self.assertIn('"improvements"', prompt)
        self.assertIn('"errors":[{', prompt)
        self.assertIn("exact, case-preserving substring", prompt)
        self.assertIn("Judge content only against REFERENCE_MATERIAL", prompt)

class RuleEvaluatorTests(TestCase):
    def setUp(self):
        self.section = Section.objects.create(name="Reading")

    def test_scores_single_choice_without_openai(self):
        subsection = SubSection.objects.create(
            section=self.section,
            name="mc_single",
            evaluation_type="rule",
            rubric={"reading": {"max": 1}},
        )
        question = Question.objects.create(subsection=subsection, text="Choose one.")
        wrong = QuestionOption.objects.create(question=question, option_text="Wrong")
        correct = QuestionOption.objects.create(
            question=question,
            option_text="Correct",
            is_correct=True,
        )

        class Answer:
            answer_data = {"selected_option_id": correct.id}

        result = run_rule_evaluation(
            user_answer=Answer(),
            question=question,
            subsection=subsection,
        )

        self.assertTrue(result["ok"])
        self.assertEqual(result["evaluation"]["scores"]["reading"]["score"], 1.0)

        Answer.answer_data = {"selected_option_id": wrong.id}
        result = run_rule_evaluation(
            user_answer=Answer(),
            question=question,
            subsection=subsection,
        )

        self.assertEqual(result["evaluation"]["scores"]["reading"]["score"], 0.0)

    def test_scores_fib_dropdown_by_blank_mapping(self):
        subsection = SubSection.objects.create(
            section=self.section,
            name="fib_dropdown",
            evaluation_type="rule",
            rubric={"reading": {"max": 2}},
        )
        question = Question.objects.create(subsection=subsection, text="Fill blanks.")
        blank_one = SubQuestion.objects.create(question=question, blank_number=1)
        blank_two = SubQuestion.objects.create(question=question, blank_number=2)
        correct_one = QuestionOption.objects.create(
            sub_question=blank_one,
            option_text="alpha",
            is_correct=True,
        )
        wrong_two = QuestionOption.objects.create(
            sub_question=blank_two,
            option_text="wrong",
        )
        correct_two = QuestionOption.objects.create(
            sub_question=blank_two,
            option_text="beta",
            is_correct=True,
        )

        class Answer:
            answer_data = {
                "1": correct_one.id,
                "2": wrong_two.id,
            }

        result = run_rule_evaluation(
            user_answer=Answer(),
            question=question,
            subsection=subsection,
        )

        self.assertTrue(result["ok"])
        self.assertEqual(result["evaluation"]["scores"]["reading"]["score"], 1.0)
        self.assertEqual(result["evaluation"]["scores"]["reading"]["max"], 2.0)

        Answer.answer_data = {
            "1": correct_one.id,
            "2": correct_two.id,
        }
        result = run_rule_evaluation(
            user_answer=Answer(),
            question=question,
            subsection=subsection,
        )

        self.assertEqual(result["evaluation"]["scores"]["reading"]["score"], 2.0)

    def test_scores_drag_drop_by_correct_blanks_not_option_pool_size(self):
        subsection = SubSection.objects.create(
            section=self.section,
            name="fib_drag_drop",
            evaluation_type="rule",
            rubric={"reading": {"max": 1}},
        )
        question = Question.objects.create(subsection=subsection, text="A ____ B ____ C ____ D ____")
        correct_options = [
            QuestionOption.objects.create(
                question=question,
                option_text=f"correct-{position}",
                is_correct=True,
                order_position=position,
            )
            for position in range(1, 5)
        ]
        distractors = [
            QuestionOption.objects.create(
                question=question,
                option_text=f"distractor-{position}",
                order_position=position,
            )
            for position in range(5, 10)
        ]

        class Answer:
            answer_data = {
                "1": correct_options[0].id,
                "2": distractors[0].id,
                "3": distractors[1].id,
                "4": distractors[2].id,
            }

        result = run_rule_evaluation(
            user_answer=Answer(),
            question=question,
            subsection=subsection,
        )

        self.assertEqual(result["evaluation"]["scores"]["reading"]["score"], 0.25)
        feedback = result["evaluation"]["feedback"]
        self.assertEqual(feedback["summary"], "1 of 4 blanks were correct.")
        self.assertEqual(len(feedback["details"]), 4)
        self.assertEqual(feedback["details"][0]["status"], "correct")
        self.assertEqual(feedback["details"][1]["status"], "incorrect")

    def test_scores_reorder_paragraphs_by_adjacent_pairs(self):
        subsection = SubSection.objects.create(
            section=self.section,
            name="reorder_paragraphs",
            evaluation_type="rule",
            rubric={"reading": {"max": 1}},
        )
        question = Question.objects.create(subsection=subsection, text="Reorder these paragraphs.")
        options = [
            QuestionOption.objects.create(
                question=question,
                option_text=f"paragraph-{position}",
                order_position=position,
            )
            for position in range(1, 6)
        ]

        class Answer:
            answer_data = {
                "1": options[0].id,
                "2": options[1].id,
                "3": options[3].id,
                "4": options[2].id,
                "5": options[4].id,
            }

        result = run_rule_evaluation(
            user_answer=Answer(),
            question=question,
            subsection=subsection,
        )

        self.assertEqual(result["evaluation"]["scores"]["reading"]["score"], 0.25)
        self.assertEqual(
            result["evaluation"]["feedback"]["summary"],
            "1 of 4 adjacent paragraph pair(s) were correct.",
        )

        Answer.answer_data = {
            str(position): option.id
            for position, option in enumerate(options, start=1)
        }
        result = run_rule_evaluation(
            user_answer=Answer(),
            question=question,
            subsection=subsection,
        )

        self.assertEqual(result["evaluation"]["scores"]["reading"]["score"], 1.0)

    def test_scores_listening_blanks_per_position_from_pipe_delimited_answer(self):
        subsection = SubSection.objects.create(
            section=self.section,
            name="l_fill_in_blanks",
            evaluation_type="ai",
            rubric={"listening_and_writing": {"max": 4}},
        )
        question = Question.objects.create(subsection=subsection, text="A ____ B ____ C ____ D ____")
        for position, answer in enumerate(("alpha", "beta", "gamma", "delta"), start=1):
            SubQuestion.objects.create(
                question=question,
                blank_number=position,
                correct_answer=answer,
            )

        class Answer:
            answer_data = "alpha|wrong|gamma|delta"

        result = run_rule_evaluation(
            user_answer=Answer(),
            question=question,
            subsection=subsection,
        )

        self.assertTrue(uses_rule_evaluation(subsection))
        self.assertEqual(
            result["evaluation"]["scores"]["listening_and_writing"]["score"],
            3.0,
        )
        self.assertEqual(
            result["evaluation"]["feedback"]["summary"],
            "3 of 4 answer(s) were correct.",
        )

    def _listening_blanks_result(self, answer):
        subsection = SubSection.objects.create(
            section=self.section,
            name="l_fill_in_blanks",
            evaluation_type="rule",
            rubric={"listening_and_writing": {"max": 4}},
        )
        question = Question.objects.create(
            subsection=subsection,
            text="A ____ B ____ C ____ D ____",
        )
        for position, correct in enumerate(("alpha", "beta", "gamma", "delta"), start=1):
            SubQuestion.objects.create(
                question=question,
                blank_number=position,
                correct_answer=correct,
            )

        class Answer:
            answer_data = answer

        return run_rule_evaluation(
            user_answer=Answer(),
            question=question,
            subsection=subsection,
        )["evaluation"]

    def test_empty_listening_blank_does_not_shift_later_answers(self):
        cases = (
            ("|beta|gamma|delta", 3.0),
            ("alpha||gamma|delta", 3.0),
            ("alpha|beta|gamma|", 3.0),
            ("|||delta", 1.0),
            ("|||", 0.0),
        )
        for answer, expected in cases:
            with self.subTest(answer=answer):
                evaluation = self._listening_blanks_result(answer)
                self.assertEqual(
                    evaluation["scores"]["listening_and_writing"]["score"],
                    expected,
                )

    def test_comma_inside_a_listening_blank_does_not_shift_later_answers(self):
        evaluation = self._listening_blanks_result("alp,ha|beta|gamma|delta")

        self.assertEqual(evaluation["scores"]["listening_and_writing"]["score"], 3.0)

    def test_empty_listening_blank_is_reported_as_no_answer(self):
        details = self._listening_blanks_result("|beta|gamma|delta")["feedback"]["details"]

        self.assertEqual(
            [detail["selected"] for detail in details],
            ["No answer", "beta", "gamma", "delta"],
        )

    def test_rejects_listening_blank_key_with_wrong_number_of_answers(self):
        subsection = SubSection.objects.create(
            section=self.section,
            name="l_fill_in_blanks",
            evaluation_type="rule",
            rubric={"listening_and_writing": {"max": 3}},
        )
        question = Question.objects.create(
            subsection=subsection,
            text="A ____ B ____ C ____ D",
        )
        SubQuestion.objects.create(
            question=question,
            blank_number=1,
            correct_answer="alpha",
        )

        class Answer:
            answer_data = "alpha|beta|gamma"

        result = run_rule_evaluation(
            user_answer=Answer(),
            question=question,
            subsection=subsection,
        )

        self.assertFalse(result["ok"])
        self.assertEqual(
            result["error"],
            f"Question {question.pk} has 3 visible blank(s), but "
            "1 configured correct answer(s).",
        )

    def test_scores_write_from_dictation_by_correct_words_in_sequence(self):
        subsection = SubSection.objects.create(
            section=self.section,
            name="write_from_dictation",
            evaluation_type="ai",
            rubric={"listening_and_writing": {"max": 10}},
        )
        question = Question.objects.create(
            subsection=subsection,
            correct_answer="The author expressed an idea which modern readers cannot accept",
        )

        class Answer:
            answer_data = "The author expressed an idea which modern readers cant accept."

        result = run_rule_evaluation(
            user_answer=Answer(),
            question=question,
            subsection=subsection,
        )

        self.assertEqual(
            result["evaluation"]["scores"]["listening_and_writing"]["score"],
            9.0,
        )
        self.assertEqual(
            result["evaluation"]["feedback"]["summary"],
            "9 of 10 words were correct and in sequence.",
        )

    def test_highlight_incorrect_words_is_always_rule_evaluated(self):
        subsection = SubSection.objects.create(
            section=self.section,
            name="highlight_incorrect_words",
            evaluation_type="rule",
            rubric={"listening_and_reading": {"max": 3}},
        )

        self.assertTrue(uses_rule_evaluation(subsection))


class ExplanationDrafterTests(TestCase):
    @patch("examinor.services.explanation_drafter.get_openai_client")
    def test_drafts_reusable_explanation_from_correct_answer_data(self, get_client):
        section = Section.objects.create(name="Reading")
        subsection = SubSection.objects.create(section=section, name="mc_single")
        question = Question.objects.create(
            subsection=subsection,
            text="Which option is correct?",
        )
        QuestionOption.objects.create(
            question=question,
            option_text="Correct option",
            is_correct=True,
        )
        create = get_client.return_value.responses.create
        create.return_value = SimpleNamespace(
            output_text="The correct option follows directly from the passage."
        )

        explanation = draft_question_explanation(question)

        self.assertEqual(
            explanation,
            "The correct option follows directly from the passage.",
        )
        prompt = create.call_args.kwargs["input"]
        self.assertIn("Correct option", prompt)
        self.assertIn("Which option is correct?", prompt)
