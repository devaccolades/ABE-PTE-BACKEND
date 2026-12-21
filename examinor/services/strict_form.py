"""Company policy: full Form eligibility or zero for the complete answer."""

import re
import unicodedata

from django.conf import settings
import pysbd

from examinor.services.repetitive_answer import apply_answer_integrity_override


WORD_LIMITS = {
    "summarize_spoken_text": (50, 70),
    "summarize_written_text": (5, 75),
    "write_essay": (200, 300),
}
# Form 0 in each task's rubric: "written in capital letters" and "consists only of
# bullet points". Cased letters this upper-case count as all capitals, which leaves
# room for acronyms and capitalised names in ordinary writing.
CAPITALS_SHARE = 0.9
BULLET_RE = re.compile(r"^\s*(?:[-*•·‣▪●◦–]|\d{1,2}[.)])\s+")


def count_words(answer):
    """Words as the company word limits count them."""
    text = unicodedata.normalize("NFKC", str(answer or "")).strip()
    return sum(any(character.isalnum() for character in token) for token in text.split())


def inspect_strict_form(answer, task_type, evaluation=None):
    enabled = getattr(settings, "STRICT_FORM_POLICY_ENABLED", True)
    applicable = enabled and task_type in WORD_LIMITS
    result = {
        "detector_version": "company-strict-form-v1",
        "policy_source": "company",
        "enabled": enabled,
        "applicable": applicable,
        "is_invalid": False,
        "reason": "Strict Form policy is not applicable.",
    }
    if not applicable:
        return result
    text = unicodedata.normalize("NFKC", str(answer or "")).strip()
    count = count_words(text)
    minimum, maximum = WORD_LIMITS[task_type]
    violations = []
    if not minimum <= count <= maximum:
        violations.append("word_count_outside_full_credit_range")
    if _written_in_capitals(text):
        violations.append("written_in_capitals")
    if _only_bullet_points(text):
        violations.append("only_bullet_points")
    sentence_count = None
    if task_type == "summarize_written_text":
        sentence_count = len(pysbd.Segmenter(language="en", clean=False).segment(text))
        if sentence_count != 1:
            violations.append("not_one_sentence")
    form = evaluation.get("scores", {}).get("form") if isinstance(evaluation, dict) else None
    if isinstance(form, dict):
        score = float(form.get("score") or 0)
        form_maximum = float(form.get("max", form.get("maximum")) or 0)
        if form_maximum <= 0 or score != form_maximum:
            violations.append("form_credit_below_maximum")
    if violations:
        details = f"Company policy requires {minimum}-{maximum} words; this answer contains {count}."
        if "not_one_sentence" in violations:
            details += f" A written summary must be one sentence; detected {sentence_count}."
        if "written_in_capitals" in violations:
            details += " The answer is written in capital letters."
        if "only_bullet_points" in violations:
            details += " The answer consists only of bullet points."
        if "form_credit_below_maximum" in violations:
            details += " The assessed Form score is below full credit."
        reason = f"{details} The whole answer receives zero under the company strict Form policy."
    else:
        reason = "The answer meets the company strict Form checks performed so far."
    return {
        **result,
        "is_invalid": bool(violations),
        "word_count": count,
        "minimum_words": minimum,
        "maximum_words": maximum,
        "sentence_count": sentence_count,
        "assessed_form": form,
        "violations": violations,
        "reason": reason,
    }


def _written_in_capitals(text):
    cased = [character for character in text if character.isalpha() and character.lower() != character.upper()]
    return len(cased) >= 20 and sum(character.isupper() for character in cased) / len(cased) >= CAPITALS_SHARE


def _only_bullet_points(text):
    lines = [line for line in text.splitlines() if line.strip()]
    return len(lines) >= 2 and all(BULLET_RE.match(line) for line in lines)


def apply_strict_form_override(result, detection):
    if not detection["applicable"]:
        return result
    result = apply_answer_integrity_override(
        result, detection, check_name="strict_form", trigger_field="is_invalid",
        override_code="company_strict_form",
    )
    if detection["is_invalid"]:
        feedback = result["evaluation"].get("feedback")
        if isinstance(feedback, dict):
            feedback["summary"] = detection["reason"]
        else:
            result["evaluation"]["feedback"] = {"summary": detection["reason"], "errors": []}
    return result


def apply_strict_form_policy(result, task_type, answer):
    evaluation = result.get("evaluation")
    if result.get("provider_called") is False:
        evaluation = None
    else:
        # Another gate may already have zeroed Form. Inspect the original marks
        # so a template/repetition zero is not falsely blamed on Form eligibility.
        for override in result.get("score_overrides") or []:
            if isinstance(override, dict) and isinstance(override.get("original_scores"), dict):
                evaluation = {"scores": override["original_scores"]}
                break
    return apply_strict_form_override(result, inspect_strict_form(answer, task_type, evaluation))


def strict_form_instructions(task_type, answer):
    detection = inspect_strict_form(answer, task_type)
    if not detection["applicable"]:
        return ""
    return (
        "COMPANY STRICT FORM POLICY (overrides partial-credit Form bands):\n"
        f"- The backend counted {detection['word_count']} words. The inclusive full-credit "
        f"range is {detection['minimum_words']}-{detection['maximum_words']}. "
        "Use this count; do not estimate a different word count.\n"
        "- Form may receive its rubric maximum only when ALL Form requirements "
        "are met; otherwise score Form zero. Do not use an intermediate Form band.\n"
        "- For Summarize Written Text, verify it is one complete sentence; "
        "sentence-boundary detection alone does not prove grammatical completeness.\n"
        "  Clauses joined by semicolons, colons, commas or connectives (however, moreover,\n"
        "  while, and) still form one sentence, even when a connective is capitalised or a\n"
        "  comma is missing. Mark such punctuation and grammar slips under grammar, not form.\n"
        "  Score form zero only when there is no complete sentence, e.g. a fragment with no\n"
        "  main verb or a list of phrases.\n"
        "- Grade the other criteria normally. Backend policy separately zeros "
        "the whole answer if full Form eligibility fails.\n"
    )
