from django.test import SimpleTestCase

from examinor.scoring.validators import validate_and_normalize_language_feedback
from examinor.services.prompt_builder import build_prompt


def correct(answer, errors, *, strict=True, grammar=1, spelling=2):
    return validate_and_normalize_language_feedback(
        {"ok": True, "evaluation": {
            "scores": {
                "grammar": {"score": grammar, "max": 2},
                "spelling": {"score": spelling, "max": 2},
            },
            "feedback": {"summary": "Feedback.", "errors": errors},
        }},
        answer,
        strict=strict,
    )


def grammar_error(text, suggestion):
    return {"type": "grammar", "text": text, "suggestion": suggestion, "explanation": "Reason."}


class UnchangedCorrectionTests(SimpleTestCase):
    ANSWER = "The industry grew quickly; moreover, it created jobs."

    def test_a_correction_that_changes_nothing_is_sent_back_for_repair(self):
        for suggestion in (self.ANSWER, f"  {self.ANSWER.replace(' ', '  ')} "):
            with self.subTest(suggestion=suggestion):
                valid, _, error = correct(self.ANSWER, [grammar_error(self.ANSWER, suggestion)])
                self.assertFalse(valid)
                self.assertIn("does not change", error)

    def test_swapping_the_apostrophe_style_is_not_a_correction(self):
        valid, _, error = correct("It doesn’t work.", [grammar_error("doesn’t", "doesn't")])
        self.assertFalse(valid)
        self.assertIn("does not change", error)

    def test_after_repair_it_is_dropped_and_the_score_is_kept(self):
        valid, normalized, error = correct(
            self.ANSWER, [grammar_error(self.ANSWER, self.ANSWER)], strict=False,
        )
        self.assertTrue(valid, error)
        evaluation = normalized["evaluation"]
        self.assertEqual(evaluation["feedback"]["errors"], [])
        self.assertEqual(evaluation["scores"]["grammar"]["score"], 1)
        self.assertIn("does not change", evaluation["feedback"]["annotation_issues"][0])

    def test_capital_letters_and_missing_suggestions_are_still_accepted(self):
        for text, suggestion in (("english", "English"), ("english", "")):
            with self.subTest(suggestion=suggestion):
                valid, normalized, error = correct(
                    "I study english daily.", [grammar_error(text, suggestion)],
                )
                self.assertTrue(valid, error)
                self.assertEqual(normalized["evaluation"]["feedback"]["errors"][0]["suggestion"], suggestion)


class ChangedWordsTests(SimpleTestCase):
    def changed(self, answer, text, suggestion):
        valid, normalized, error = correct(answer, [grammar_error(text, suggestion)])
        self.assertTrue(valid, error)
        (item,) = normalized["evaluation"]["feedback"]["errors"]
        self.assertIn(item["text"], answer)
        return item["text"], item["suggestion"]

    def test_only_the_word_with_the_removed_comma_is_shown(self):
        answer = "It changed the industry, and created jobs; moreover, wages rose."
        self.assertEqual(
            self.changed(answer, answer, answer.replace("industry,", "industry")),
            ("industry,", "industry"),
        )

    def test_a_changed_word_is_separated_from_its_sentence(self):
        self.assertEqual(
            self.changed("The results highlight and shows growth.",
                         "The results highlight and shows growth.",
                         "The results highlight and show growth."),
            ("shows", "show"),
        )

    def test_added_and_removed_words_keep_a_neighbour_for_context(self):
        self.assertEqual(
            self.changed("She is interested music today.", "is interested music", "is interested in music"),
            ("interested", "interested in"),
        )
        self.assertEqual(
            self.changed("The answer is mostly fine.", "is mostly fine", "is fine"),
            ("is mostly", "is"),
        )
        self.assertEqual(
            self.changed("Cat sat down.", "Cat sat", "The cat sat"), ("Cat", "The cat"),
        )
        self.assertEqual(
            self.changed("Government must act.", "Government must", "The Government must"),
            ("Government", "The Government"),
        )

    def test_a_word_used_elsewhere_keeps_enough_words_to_point_at_the_mistake(self):
        self.assertEqual(
            self.changed("They go home but he go to work.", "he go to work", "he goes to work"),
            ("he go", "he goes"),
        )

    def test_a_word_inside_a_longer_word_does_not_count_as_used_elsewhere(self):
        self.assertEqual(
            self.changed("Good goals help; he go home.", "he go home", "he goes home"), ("go", "goes"),
        )

    def test_narrowing_again_gives_the_same_result(self):
        for answer, text, suggestion in (
            ("They go home but he go to work.", "he go to work", "he goes to work"),
            ("She is interested music today.", "is interested music", "is interested in music"),
        ):
            with self.subTest(text=text):
                once = self.changed(answer, text, suggestion)
                self.assertEqual(self.changed(answer, *once), once)


class SemicolonPromptTests(SimpleTestCase):
    def test_every_writing_prompt_accepts_a_correct_semicolon(self):
        for task in ("summarize_written_text", "write_essay", "summarize_spoken_text"):
            with self.subTest(task=task):
                prompt, _ = build_prompt(task, "Summarise the text.", {"answer_data": "An answer."}, {})
                self.assertIn("A semicolon joining two complete clauses is correct", prompt)
                self.assertIn("error.suggestion must differ from error.text", prompt)
