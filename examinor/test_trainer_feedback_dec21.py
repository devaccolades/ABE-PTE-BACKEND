from types import SimpleNamespace

from django.test import SimpleTestCase

from examinor.services.prompt_builder import build_prompt
from examinor.services.repetitive_answer import detect_repetitive_answer
from examinor.services.rule_evaluator import _normalized_text, _write_from_dictation_ratio
from examinor.services.speech_score_guardrails import apply_speech_score_guardrails
from examinor.services.text_normalization import spelling_key

# Session 265, BB-DI2, copied from the trainer's PDF screenshot.
PIE_CHART_ANSWER = (
    "The given image is a pie chart shows market share of pet services and products, there are "
    "five services indicates, first one is pet healthcare, there are the market share is 25.0% and "
    "the color shows pink, the another one is pet grooming, the services of the market share is "
    "around 15.0% and the color shows green, and again the market share of pet services and "
    "products is going to pet toys, it is 20.0% and the color shows orange, and the high share is "
    "the market share value is in pet food around 30.0% in the market share, overall the picture "
    "says the market share of pet services and products."
)


class BritishAndAmericanSpellingTests(SimpleTestCase):
    def test_common_variants_share_one_key(self):
        for british, american in (
            ("socialise", "socialize"), ("organised", "organized"), ("realising", "realizing"),
            ("organisation", "organization"), ("colour", "color"), ("favourite", "favorite"),
            ("neighbourhood", "neighborhood"), ("centre", "center"), ("metres", "meters"),
            ("travelled", "traveled"), ("cancelling", "canceling"), ("programme", "program"),
            ("defence", "defense"), ("analyse", "analyze"), ("enrolment", "enrollment"),
            ("grey", "gray"), ("catalogue", "catalog"), ("judgement", "judgment"),
        ):
            with self.subTest(british=british):
                self.assertEqual(spelling_key(british), spelling_key(american))

    def test_different_words_stay_different(self):
        for first, second in (
            ("four", "for"), ("your", "yor"), ("hour", "hor"), ("prise", "prize"),
            ("advise", "advice"), ("rise", "rice"), ("tour", "tor"), ("student", "students"),
        ):
            with self.subTest(first=first):
                self.assertNotEqual(spelling_key(first), spelling_key(second))

    def test_words_that_only_end_in_ise_are_not_changed(self):
        for word in ("advise", "exercise", "surprised", "promising", "wise", "otherwise", "raised"):
            with self.subTest(word=word):
                self.assertEqual(spelling_key(word), word)

    def test_dictation_accepts_british_spelling(self):
        question = SimpleNamespace(
            pk=1, correct_answer="Students often gather in the courtyard to socialize and relax together.",
        )
        ratio = _write_from_dictation_ratio(
            question, "Students often gather in the courtyard to socialise together.",
        )
        self.assertAlmostEqual(ratio, 9 / 11)

    def test_typed_blanks_accept_either_spelling(self):
        self.assertEqual(_normalized_text("Colour"), _normalized_text("color"))

    def test_repeat_sentence_matches_a_british_reference(self):
        result = apply_speech_score_guardrails(
            {"scores": {"content": {"score": 1.0, "max": 3.0}}, "weighted_score": 1.0},
            task_type="repeat_sentence",
            question_text="The organisation will analyse the colour samples",
            evaluation_payload={
                "reference_answer": "The organisation will analyse the colour samples",
                "transcribed_audio_data": {"transcription": {"text": "The organization will analyze the color samples"}},
            },
        )
        self.assertEqual(result["scores"]["content"]["score"], 3.0)

    def test_writing_prompts_accept_both_spellings(self):
        for task in ("summarize_written_text", "write_essay", "summarize_spoken_text"):
            with self.subTest(task=task):
                prompt, _ = build_prompt(task, "Summarise.", {"answer_data": "An answer."}, {})
                self.assertIn("British and American spellings are both correct", prompt)


class SpokenRepetitionTests(SimpleTestCase):
    def test_repeating_chart_labels_does_not_zero_a_spoken_answer(self):
        result = detect_repetitive_answer(PIE_CHART_ANSWER, "describe_image")

        self.assertFalse(result["is_repetitive"])
        self.assertEqual(result["status"], "moderate")
        self.assertIn("spoken", result["reason"])

    def test_the_same_phrases_still_zero_a_written_answer(self):
        self.assertTrue(detect_repetitive_answer(PIE_CHART_ANSWER, "summarize_written_text")["is_repetitive"])

    def test_one_sentence_said_over_and_over_is_still_zeroed(self):
        text = " ".join(["The picture clearly presents the same prepared description."] * 5)
        self.assertTrue(detect_repetitive_answer(text, "describe_image")["is_repetitive"])
