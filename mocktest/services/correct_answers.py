"""Correct answers for the result PDF, so trainers can check a candidate against the key.

Works on the question snapshot shape stored on each session (SessionQuestion.question_snapshot),
which keeps the answer key exactly as it was when the candidate sat the paper. Older sessions
without a snapshot build the same shape from the live question.

How each task stores its key mirrors examinor.services.rule_evaluator, which scores them.
"""
import re

from examinor.services.highlight_incorrect_words import (
    HighlightIncorrectWordsError,
    compare_displayed_text_to_source,
)

CORRECT_OPTION_TASKS = {
    "mc_single",
    "mc_multiple",
    "l_mc_single",
    "l_mc_multiple",
    "highlight_correct_summary",
    "select_missing_word",
}

# Open tasks have no single right answer; a configured answer there is a model answer.
OPEN_TASKS = {
    "read_aloud",
    "describe_image",
    "retell_lecture",
    "respond_to_a_situation",
    "summarise_group_discussion",
    "summarize_written_text",
    "write_essay",
    "summarize_spoken_text",
}

TEXT_ANSWER_SEPARATORS = re.compile(r"[,|\n;]+")


def _text(value):
    return str(value or "").strip()


def _correct_options(options):
    return [_text(option.get("text")) for option in options if option.get("is_correct")]


def _reorder_lines(options):
    ordered = sorted(
        (option for option in options if option.get("order_position") is not None),
        key=lambda option: (option["order_position"], option.get("id") or 0),
    )
    return [f"{number}. {_text(option.get('text'))}" for number, option in enumerate(ordered, 1)]


def _drag_drop_lines(options):
    ordered = sorted(
        (
            option
            for option in options
            if option.get("is_correct") and option.get("order_position") is not None
        ),
        key=lambda option: option["order_position"],
    )
    return [f"Blank {option['order_position']}: {_text(option.get('text'))}" for option in ordered]


def _dropdown_lines(sub_questions):
    lines = []
    for sub_question in sub_questions:
        correct = _correct_options(sub_question.get("options") or [])
        if correct:
            lines.append(f"Blank {sub_question.get('blank_number')}: {' / '.join(correct)}")
    return lines


def _typed_blank_lines(sub_questions, reference):
    answers = [_text(item.get("correct_answer")) for item in sub_questions]
    answers = [answer for answer in answers if answer]
    if not answers and reference:
        answers = [part.strip() for part in TEXT_ANSWER_SEPARATORS.split(reference) if part.strip()]
    return [f"Blank {number}: {answer}" for number, answer in enumerate(answers, 1)]


def _highlight_lines(displayed_text, source_transcript):
    if not _text(displayed_text) or not _text(source_transcript):
        return []
    try:
        comparison = compare_displayed_text_to_source(displayed_text, source_transcript)
    except HighlightIncorrectWordsError:
        return []
    return [
        f'{item.word} (recording says "{item.expected}")'
        if item.expected
        else f"{item.word} (not in the recording)"
        for item in comparison.incorrect_words
    ]


def correct_answer_for(subsection, question):
    """Return {"label", "lines"} for one question; lines is empty when no key is configured."""
    question = question or {}
    # Dropdown options belong to their blank, not to the question itself.
    options = [
        option for option in question.get("options") or [] if not option.get("sub_question_id")
    ]
    sub_questions = sorted(
        question.get("sub_questions") or [],
        key=lambda item: (item.get("blank_number") or 0, item.get("id") or 0),
    )
    reference = _text(question.get("correct_answer"))

    if subsection in CORRECT_OPTION_TASKS:
        lines = _correct_options(options)
    elif subsection == "reorder_paragraphs":
        lines = _reorder_lines(options)
    elif subsection == "fib_drag_drop":
        lines = _drag_drop_lines(options)
    elif subsection == "fib_dropdown":
        lines = _dropdown_lines(sub_questions)
    elif subsection == "l_fill_in_blanks":
        lines = _typed_blank_lines(sub_questions, reference)
    elif subsection == "highlight_incorrect_words":
        lines = _highlight_lines(question.get("text"), reference)
    else:
        # Write from Dictation, Repeat Sentence, Answer Short Question and open tasks keep
        # their key or model answer as text.
        lines = [reference] if reference else []

    return {
        "label": "Model answer" if subsection in OPEN_TASKS else "Correct answer",
        "lines": [line for line in lines if line],
    }
