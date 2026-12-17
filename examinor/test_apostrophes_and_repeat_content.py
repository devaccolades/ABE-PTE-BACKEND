from types import SimpleNamespace

from django.test import SimpleTestCase

from examinor.services.rule_evaluator import (
    _normalized_text,
    _write_from_dictation_ratio,
)
from examinor.services.speech_score_guardrails import apply_speech_score_guardrails


CURLY = "’"


def content_score(reference, answer, *, model_score, task="repeat_sentence", maximum=3.0):
    result = apply_speech_score_guardrails(
        {
            "scores": {"content": {"score": model_score, "max": maximum}},
            "weighted_score": model_score,
        },
        task_type=task,
        question_text=reference,
        evaluation_payload={
            "reference_answer": reference,
            "transcribed_audio_data": {"transcription": {"text": answer}},
        },
    )
    return result["scores"]["content"]["score"], result


class CurlyApostropheTests(SimpleTestCase):
    def test_dictation_accepts_either_apostrophe(self):
        for key_mark, typed_mark in ((CURLY, "'"), ("'", CURLY), ("‘", "'")):
            with self.subTest(key=key_mark, typed=typed_mark):
                question = SimpleNamespace(
                    pk=1, correct_answer=f"We don{key_mark}t accept late work",
                )
                answer = f"We don{typed_mark}t accept late work"
                self.assertEqual(_write_from_dictation_ratio(question, answer), 1)

    def test_typed_blanks_accept_either_apostrophe(self):
        self.assertEqual(_normalized_text(f"don{CURLY}t"), _normalized_text("don't"))

    def test_perfect_read_aloud_keeps_full_content(self):
        score, _ = content_score(
            f"We don{CURLY}t accept late work", "We don't accept late work",
            model_score=6.0, task="read_aloud", maximum=6.0,
        )
        self.assertEqual(score, 6.0)

    def test_short_perfect_repeat_sentence_keeps_full_content(self):
        score, _ = content_score(
            f"It{CURLY}s late, let{CURLY}s go", "It's late, let's go.", model_score=3.0,
        )
        self.assertEqual(score, 3.0)


class RepeatSentenceWordCountTests(SimpleTestCase):
    SENTENCE = "That criticism will come later in your report card"

    def test_reported_answer_with_six_of_ten_words_earns_two(self):
        score, result = content_score(
            f"Let{CURLY}s meet this weekend to talk about our assignment together.",
            "Let's make in this week and to talk about the assignment.",
            model_score=1.0,
        )
        self.assertEqual(score, 2.0)
        self.assertEqual(result["weighted_score"], 2.0)
        self.assertEqual(result["score_guardrails"], [{
            "criterion": "content",
            "original_score": 1.0,
            "adjusted_score": 2.0,
            "reason": "reference_word_count",
            "evidence": {
                "matched_words": 6,
                "reference_words": 10,
                "reference_source": "reference_answer",
            },
        }])

    def test_every_word_in_order_earns_three_despite_hesitations(self):
        for answer in (
            self.SENTENCE,
            "That criticism, um, will come later in your report card.",
            "That that criticism will come later in your report card",
        ):
            with self.subTest(answer=answer):
                self.assertEqual(content_score(self.SENTENCE, answer, model_score=1.0)[0], 3.0)

    def test_hyphens_do_not_count_as_a_different_word(self):
        self.assertEqual(
            content_score("She is a well-known author", "She is a well known author", model_score=2.0)[0],
            3.0,
        )

    def test_one_changed_or_added_word_is_not_raised_to_three(self):
        for answer in (
            "That feedback will come later in your report card",
            "That criticism will probably come later in your report card",
        ):
            with self.subTest(answer=answer):
                self.assertEqual(content_score(self.SENTENCE, answer, model_score=1.0)[0], 2.0)

    def test_less_than_half_is_not_raised(self):
        self.assertEqual(
            content_score(self.SENTENCE, "That criticism will come", model_score=1.0)[0], 1.0,
        )

    def test_three_words_in_order_earn_at_least_one(self):
        score, result = content_score(
            self.SENTENCE, "Criticism later report.", model_score=0.0,
        )
        self.assertEqual(score, 1.0)
        self.assertEqual(result["score_guardrails"][-1]["evidence"]["matched_words"], 3)
        # A long sentence, where three words would otherwise be capped at zero.
        self.assertEqual(
            content_score(
                "The number of students visiting the library has risen since the new building opened",
                "Something about students and the library building", model_score=0.0,
            )[0],
            1.0,
        )

    def test_two_words_in_order_or_a_different_sentence_stay_at_zero(self):
        for answer in ("Criticism report.", "The library closes early on Sundays.", "um uh um"):
            with self.subTest(answer=answer):
                self.assertEqual(content_score(self.SENTENCE, answer, model_score=0.0)[0], 0.0)

    def test_words_in_the_wrong_order_do_not_reach_the_minimum(self):
        self.assertEqual(
            content_score(self.SENTENCE, "card report your in later come will", model_score=0.0)[0],
            0.0,
        )

    def test_a_number_written_as_a_digit_does_not_lower_the_model_score(self):
        self.assertEqual(
            content_score(
                "The laboratory allows four people inside",
                "The laboratory allows 4 people inside",
                model_score=3.0,
            )[0],
            3.0,
        )

    def test_read_aloud_is_never_raised(self):
        self.assertEqual(
            content_score(self.SENTENCE, self.SENTENCE, model_score=4.0, task="read_aloud", maximum=6.0)[0],
            4.0,
        )
