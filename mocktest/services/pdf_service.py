import json
import re
from collections import OrderedDict

from reportlab.platypus import (
    SimpleDocTemplate, Spacer, Paragraph, Table, TableStyle, Flowable
)
from reportlab.lib import colors
from reportlab.lib.styles import getSampleStyleSheet

from examinor.services.strict_form import WORD_LIMITS, count_words
from mocktest.services.correct_answers import correct_answer_for
from mocktest.services.evaluation_input import question_requires_audio
from mocktest.services.session_finalization import (
    SKILL_NAMES,
    _question_snapshot,
    current_session_result,
)

# ======================
# LAYOUT CONSTANTS
# ======================
PAGE_WIDTH = 520
LEFT_COL = 320
RIGHT_COL = 160


# ======================
# HEADER (CANVAS)
# ======================
def draw_header(canvas, doc):
    canvas.saveState()

    canvas.setFillColorRGB(0.16, 0.62, 0.56)
    canvas.rect(0, doc.height + doc.topMargin - 10, doc.width + 80, 50, fill=1)

    canvas.setFillColorRGB(1, 1, 1)
    canvas.setFont("Helvetica-Bold", 14)
    canvas.drawString(40, doc.height + doc.topMargin + 10, "Axon Careers")

    canvas.setFont("Helvetica", 10)
    canvas.drawString(40, doc.height + doc.topMargin - 2, "Mock Test Score Report")

    canvas.restoreState()


# ======================
# SCORE BLOCK
# ======================
class ScoreBlock(Flowable):
    def __init__(self, score):
        super().__init__()
        self.score = int(score or 0)

    def wrap(self, availWidth, availHeight):
        return (120, 120)

    def draw(self):
        c = self.canv

        # Card background
        c.setFillColorRGB(0.42, 0.1, 0.6)
        c.roundRect(0, 0, 120, 120, 10, fill=1)

        # Label
        c.setFillColorRGB(1, 1, 1)
        c.setFont("Helvetica", 10)
        c.drawCentredString(60, 85, "Overall")

        # Score
        c.setFont("Helvetica-Bold", 28)
        c.drawCentredString(60, 45, str(self.score))


# ======================
# SKILL ROW
# ======================
class SkillRow(Flowable):
    def __init__(self, label, score):
        super().__init__()
        self.label = label
        self.score = round(score or 0, 1)

    def wrap(self, availWidth, availHeight):
        return (PAGE_WIDTH, 20)

    def draw(self):
        c = self.canv

        # Label
        c.setFont("Helvetica", 10)
        c.drawString(0, 8, self.label)

        # Background bar
        c.setFillColorRGB(0.9, 0.9, 0.9)
        c.roundRect(100, 5, 200, 10, 3, fill=1)

        # Filled bar
        width = min(self.score * 2, 200)
        c.setFillColorRGB(0.2, 0.4, 0.6)
        c.roundRect(100, 5, width, 10, 3, fill=1)

        # Score text
        c.setFillColorRGB(0, 0, 0)
        c.drawRightString(320, 8, str(self.score))


# ======================
# SECTION WRAPPER
# ======================
def section(title, content):
    return Table(
        [
            [Paragraph(f"<b>{title}</b>", getSampleStyleSheet()["Normal"])],
            [content]
        ],
        style=[
            ("BACKGROUND", (0, 0), (-1, 0), colors.lightgrey),
            ("LEFTPADDING", (0, 0), (-1, 0), 8),
            ("TOPPADDING", (0, 0), (-1, 0), 6),
            ("BOTTOMPADDING", (0, 0), (-1, 0), 6),

            ("LEFTPADDING", (0, 1), (-1, -1), 10),
            ("TOPPADDING", (0, 1), (-1, -1), 10),
            ("BOTTOMPADDING", (0, 1), (-1, -1), 10),
        ],
        colWidths=[PAGE_WIDTH]
    )


# ======================
# MAIN GENERATOR
# ======================
from django.template.loader import render_to_string
from weasyprint import HTML
from django.utils.timezone import localtime
from mocktest.models import SubSection, UserResponse


def _as_display_text(value):
    if value in (None, ""):
        return ""

    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False, indent=2)

    return str(value)


CHOICE_SUBSECTIONS = {
    "mc_single",
    "mc_multiple",
    "l_mc_single",
    "l_mc_multiple",
    "highlight_correct_summary",
    "select_missing_word",
}


def _answer_ids(value):
    if isinstance(value, dict):
        for key in (
            "answer",
            "selected",
            "selected_id",
            "selected_option_id",
            "selected_options",
            "selected_ids",
            "option_id",
            "option_ids",
        ):
            if key in value:
                return _answer_ids(value[key])
        value = list(value.values())

    if not isinstance(value, (list, tuple, set)):
        value = [value]

    ids = []
    for item in value:
        try:
            ids.append(int(item))
        except (TypeError, ValueError):
            continue
    return ids


def _response_answer_display(response):
    question = response.question
    subsection = question.subsection
    if subsection:
        transcription = response.transcribed_audio_data or {}
        transcript_text = (
            transcription.get("transcription", {}).get("text", "")
            if isinstance(transcription, dict)
            else ""
        )
        answer_is_empty = response.answer_data in (None, "", {}, [])
        if transcript_text and (
            question_requires_audio(question) or answer_is_empty
        ):
            return str(transcript_text)
    if subsection and subsection.name in CHOICE_SUBSECTIONS:
        selected_ids = _answer_ids(response.answer_data)
        options = {option.id: option for option in question.options.all()}
        labels = [
            str(options[option_id].option_text or f"Option {option_id}").strip()
            for option_id in selected_ids
            if option_id in options
        ]
        if labels:
            return ", ".join(labels)
    return _as_display_text(response.answer_data)


def _section_css_class(section_name):
    section_name = (section_name or "").lower()

    if "speaking" in section_name:
        return "section-speaking"
    if "writing" in section_name:
        return "section-writing"
    if "reading" in section_name:
        return "section-reading"

    return "section-listening"


def _section_anchor(section_name):
    slug = re.sub(r"[^a-z0-9]+", "-", str(section_name or "section").lower())
    return f"section-{slug.strip('-') or 'other'}"


def _section_links(sections):
    links = {}
    for section in sections:
        title = section["title"].lower()
        for skill in ("speaking", "writing", "reading", "listening"):
            if skill in title and skill not in links:
                links[skill] = f"#{section['anchor']}"
    return links


def _score_percent(score, maximum=100):
    try:
        score = float(score or 0)
        maximum = float(maximum or 0)
        if maximum <= 0:
            return 0
        return min(max((score / maximum) * 100, 0), 100)
    except (TypeError, ValueError):
        return 0


def _skill_marks(awarded, maxima):
    """Marks for each skill a question tests."""
    return [
        {
            "label": skill.title(),
            "awarded": float(awarded.get(skill) or 0),
            "maximum": float(maxima.get(skill) or 0),
        }
        for skill in SKILL_NAMES
        if float(maxima.get(skill) or 0) > 0
    ]


def _score_table(skill_totals, overall_score):
    """Show how the marks for each skill make up the overall score.

    Returns None when they do not, as for an older session whose stored score was
    worked out differently, so the report never explains a score incorrectly.
    """
    rows = [
        {
            "label": skill.title(),
            "awarded": float(skill_totals[skill].get("awarded") or 0),
            "maximum": float(skill_totals[skill].get("maximum") or 0),
            "scaled": skill_totals[skill].get("scaled") or 0,
        }
        for skill in SKILL_NAMES
        if float((skill_totals.get(skill) or {}).get("maximum") or 0) > 0
    ]
    awarded = sum(row["awarded"] for row in rows)
    maximum = sum(row["maximum"] for row in rows)
    if maximum <= 0:
        return None
    calculated = min(max(awarded / maximum * 90, 0), 90)
    if abs(calculated - float(overall_score or 0)) > 0.011:
        return None
    return {
        "rows": rows,
        "total": {"awarded": awarded, "maximum": maximum, "scaled": overall_score or 0},
    }


def _skill_total(responses, skill):
    awarded_field = f"{skill}_score_awarded"
    maximum_field = f"{skill}_score_max"
    evaluated = [response for response in responses if response.evaluated]
    awarded = sum(getattr(response, awarded_field) or 0 for response in evaluated)
    maximum = sum(
        getattr(response.question, maximum_field) or 0
        for response in evaluated
    )

    scaled = round(min((awarded / maximum) * 90, 90), 2) if maximum > 0 else 0
    return {"awarded": awarded, "maximum": maximum, "scaled": scaled}


def _score_gate(evaluation_result):
    if not isinstance(evaluation_result, dict):
        return {"applied": False, "triggered_by": []}
    evidence = evaluation_result.get("scoring_evidence")
    promoted = evidence.get("promoted") if isinstance(evidence, dict) else None
    gate = promoted.get("gate") if isinstance(promoted, dict) else None
    if not isinstance(gate, dict):
        return {"applied": False, "triggered_by": []}
    return {
        "applied": bool(gate.get("applied")),
        "triggered_by": [str(item) for item in gate.get("triggered_by", [])],
    }


def _word_count(task_type, answer):
    if task_type not in WORD_LIMITS:
        return None
    minimum, maximum = WORD_LIMITS[task_type]
    return {"count": count_words(answer), "minimum": minimum, "maximum": maximum}


def _number(value):
    try:
        return f"{float(value):g}"
    except (TypeError, ValueError):
        return str(value)


def _score_overrides(evaluation_result):
    """Why an answer was forced to zero, and the marks it would otherwise have had."""
    if not isinstance(evaluation_result, dict):
        return []
    items = []
    for override in evaluation_result.get("score_overrides") or []:
        if not isinstance(override, dict) or not override.get("applied"):
            continue
        original = override.get("original_scores")
        original = original if isinstance(original, dict) else {}
        items.append({
            "reason": str(override.get("reason") or "A scoring rule set this answer to zero."),
            "original": ", ".join(
                f"{str(key).replace('_', ' ').title()} {_number(value.get('score'))} / "
                f"{_number(value.get('max', value.get('maximum')))}"
                for key, value in original.items()
                if isinstance(value, dict)
            ),
        })
    return items


def _rounded(value):
    return round(value, 2) if isinstance(value, float) else value


def _score_items(scores, evaluation_result=None):
    if not isinstance(scores, dict):
        return []

    gate = _score_gate(evaluation_result)
    items = []
    for key, value in scores.items():
        score = value.get("score") if isinstance(value, dict) else value
        maximum = None
        if isinstance(value, dict):
            maximum = value.get("max", value.get("maximum"))
        items.append({
            "label": str(key).replace("_", " ").title(),
            "score": 0 if gate["applied"] else _rounded(score),
            "assessed_score": _rounded(score),
            "maximum": maximum,
            "gated": gate["applied"],
        })

    return items


def _feedback_items(feedback):
    if isinstance(feedback, str):
        return [{"label": "Feedback", "text": feedback}] if feedback.strip() else []

    if not isinstance(feedback, dict):
        return []

    return [
        {
            "label": str(key).replace("_", " ").title(),
            "text": _as_display_text(value),
        }
        for key, value in feedback.items()
        if key not in {"details", "errors", "explanation"}
        if value not in (None, "")
    ]


def _feedback_details(feedback):
    if not isinstance(feedback, dict):
        return []
    details = feedback.get("details")
    return details if isinstance(details, list) else []


def _language_errors(feedback):
    if not isinstance(feedback, dict) or not isinstance(feedback.get("errors"), list):
        return []

    errors = []
    for item in feedback["errors"]:
        if not isinstance(item, dict):
            continue
        error_type = str(item.get("type") or "").strip().lower()
        text = str(item.get("text") or item.get("original") or "").strip()
        if error_type not in {"spelling", "grammar"} or not text:
            continue
        errors.append({
            "type": error_type,
            "label": error_type.title(),
            "text": text,
            "suggestion": str(item.get("suggestion") or "").strip(),
            "explanation": str(item.get("explanation") or "").strip(),
        })
    return errors


def _answer_segments(answer, errors):
    answer = str(answer or "")
    if not answer:
        return []

    candidates = []
    for error in errors:
        error_text = error["text"]
        pattern = re.escape(error_text)
        if error_text[0].isalnum() or error_text[0] == "_":
            pattern = rf"(?<!\w){pattern}"
        if error_text[-1].isalnum() or error_text[-1] == "_":
            pattern = rf"{pattern}(?!\w)"

        for match in re.finditer(pattern, answer):
            candidates.append({
                "start": match.start(),
                "end": match.end(),
                "type": error["type"],
                "suggestion": error["suggestion"],
                "explanation": error["explanation"],
            })

    # Spelling wins when model-provided grammar and spelling spans overlap.
    priority = {"spelling": 0, "grammar": 1}
    selected = []
    for candidate in sorted(
        candidates,
        key=lambda item: (
            priority[item["type"]],
            -(item["end"] - item["start"]),
            item["start"],
        ),
    ):
        if any(
            candidate["start"] < existing["end"]
            and candidate["end"] > existing["start"]
            for existing in selected
        ):
            continue
        selected.append(candidate)

    segments = []
    cursor = 0
    for span in sorted(selected, key=lambda item: item["start"]):
        if span["start"] > cursor:
            segments.append({"text": answer[cursor:span["start"]], "type": ""})
        segments.append({
            "text": answer[span["start"]:span["end"]],
            "type": span["type"],
            "suggestion": span["suggestion"],
            "explanation": span["explanation"],
        })
        cursor = span["end"]
    if cursor < len(answer):
        segments.append({"text": answer[cursor:], "type": ""})
    return segments or [{"text": answer, "type": ""}]


def _section_performance_summary(subsections, label):
    scored = [subsection for subsection in subsections if subsection["total_max"] > 0]
    if not scored:
        return None

    total_score = sum(subsection["total_score"] for subsection in scored)
    total_max = sum(subsection["total_max"] for subsection in scored)
    accuracy = round((total_score / total_max) * 100, 1)
    strongest = max(scored, key=lambda subsection: subsection["percent"])
    focus = min(scored, key=lambda subsection: subsection["percent"])
    return {
        "label": label,
        "accuracy": accuracy,
        "strongest": strongest["title"],
        "strongest_percent": strongest["percent"],
        "focus": focus["title"],
        "focus_percent": focus["percent"],
    }


def _evaluation_summary(responses):
    total = len(responses)
    completed = sum(1 for r in responses if r.evaluated or r.evaluation_status == "completed")
    failed = sum(1 for r in responses if r.evaluation_status == "failed")
    pending = total - completed - failed
    duplicate_groups = _duplicate_response_groups(responses)
    duplicate_rows = sum(max(0, len(group) - 1) for group in duplicate_groups.values())

    return {
        "total": total,
        "completed": completed,
        "failed": failed,
        "pending": pending,
        "duplicate_groups": len(duplicate_groups),
        "duplicate_rows": duplicate_rows,
        "is_complete": total == completed,
    }


def _duplicate_response_groups(responses):
    groups = {}
    for response in responses:
        key = (response.user_session_id, response.question_id)
        groups.setdefault(key, []).append(response)

    return {
        key: group
        for key, group in groups.items()
        if len(group) > 1
    }


def _build_finalized_session_pdf_context(session, result):
    structured = OrderedDict()
    subsection_labels = dict(SubSection.SUBSECTION_CHOICES)

    for item in result.response_snapshot:
        section_title = item.get("section") or "Other"
        subsection_name = item.get("subsection") or ""
        subsection_title = subsection_labels.get(
            subsection_name,
            subsection_name.replace("_", " ").title() or "Other",
        )
        question = item.get("question") or {}
        response = item.get("response") or {}
        evaluation_result = response.get("evaluation_result") or {}
        evaluation = (
            evaluation_result.get("evaluation", {})
            if isinstance(evaluation_result, dict)
            else {}
        )
        scores = evaluation.get("scores", {})
        feedback = evaluation.get("feedback", {})
        answer = _snapshot_answer_display(item)
        supports_language_annotations = (
            "writing" in section_title.lower()
            or subsection_name == "summarize_spoken_text"
        )
        language_errors = (
            _language_errors(feedback)
            if supports_language_annotations
            else []
        )

        section_data = structured.setdefault(section_title, {
            "title": section_title,
            "css_class": _section_css_class(section_title),
            "anchor": _section_anchor(section_title),
            "subsections": OrderedDict(),
        })
        subsection_data = section_data["subsections"].setdefault(
            subsection_title,
            {
                "title": subsection_title,
                "responses": [],
                "avg_score": 0,
                "avg_percent": 0,
            },
        )
        skill_scores = response.get("scores") or {}
        skill_maxima = item.get("skill_maxima") or {}
        total_score = sum(float(skill_scores.get(skill) or 0) for skill in (
            "speaking", "writing", "reading", "listening"
        ))
        max_score = sum(float(skill_maxima.get(skill) or 0) for skill in (
            "speaking", "writing", "reading", "listening"
        ))

        subsection_data["responses"].append({
            "question": question.get("text") or question.get("name") or (
                f"Question {item.get('question_id')}"
            ),
            "answer": answer,
            "answer_segments": _answer_segments(answer, language_errors),
            "correct_answer": correct_answer_for(subsection_name, question),
            "language_errors": language_errors,
            "response_id": response.get("id"),
            "is_duplicate": False,
            "duplicate_count": 0,
            "evaluation_status": (
                "completed" if response else item.get("status", "skipped")
            ),
            "evaluation_stage": "finalized" if response else "submission",
            "evaluation_error": "",
            "skill_marks": _skill_marks(skill_scores, skill_maxima),
            "scores": _score_items(scores, evaluation_result),
            "score_gate": _score_gate(evaluation_result),
            "score_overrides": _score_overrides(evaluation_result),
            "word_count": _word_count(subsection_name, answer),
            "feedback": _feedback_items(feedback),
            "feedback_details": _feedback_details(feedback),
            "answer_explanation": (
                feedback.get("explanation", "")
                if isinstance(feedback, dict)
                else ""
            ) or question.get("answer_explanation", ""),
            "total_score": total_score,
            "max_score": max_score,
        })

    sections = _finalize_structured_sections(structured)
    skill_scores = result.skill_scores or {}
    return {
        "meta": {
            "name": session.name,
            "test": (
                session.mock_test_snapshot.get("title")
                if session.mock_test_snapshot
                else session.mock_test.title
            ),
            "started_at": localtime(session.started_at),
            "result_version": result.version,
        },
        "skills": {
            skill: (skill_scores.get(skill) or {}).get("scaled", 0)
            for skill in ("speaking", "writing", "reading", "listening")
        } | {"overall": result.overall_score},
        "score_table": _score_table(skill_scores, result.overall_score),
        "section_links": _section_links(sections),
        "evaluation_summary": {
            "total": result.expected_question_count,
            "completed": result.evaluated_response_count,
            "failed": 0,
            "pending": 0,
            "duplicate_groups": 0,
            "duplicate_rows": 0,
            "is_complete": True,
        },
        "sections": sections,
    }


def _snapshot_answer_display(item):
    response = item.get("response") or {}
    transcription = response.get("transcribed_audio_data") or {}
    transcript_text = ""
    if isinstance(transcription, dict):
        nested = transcription.get("transcription") or {}
        if isinstance(nested, dict):
            transcript_text = nested.get("text") or ""
        transcript_text = transcript_text or transcription.get("text") or ""
    if transcript_text:
        return str(transcript_text)

    answer = response.get("answer_data")
    subsection = item.get("subsection")
    if subsection in CHOICE_SUBSECTIONS:
        option_map = {
            int(option["id"]): str(option.get("text") or f"Option {option['id']}")
            for option in (item.get("question") or {}).get("options", [])
            if option.get("id") is not None
        }
        labels = [
            option_map[option_id]
            for option_id in _answer_ids(answer)
            if option_id in option_map
        ]
        if labels:
            return ", ".join(labels)
    return _as_display_text(answer)


def _finalize_structured_sections(structured):
    sections = []
    for section_data in structured.values():
        subsections = []
        for subsection_data in section_data["subsections"].values():
            items = subsection_data["responses"]
            total = sum(item["total_score"] for item in items)
            maximum = sum(item["max_score"] for item in items)
            count = len(items) or 1
            avg_score = round(total / count, 2)
            avg_max = round(maximum / count, 2)
            subsection_data["avg_score"] = avg_score
            subsection_data["avg_max"] = avg_max
            subsection_data["avg_percent"] = _score_percent(avg_score, avg_max)
            subsection_data["total_score"] = total
            subsection_data["total_max"] = maximum
            subsection_data["percent"] = round(_score_percent(total, maximum), 1)
            subsections.append(subsection_data)

        section_data["subsections"] = subsections
        section_name = section_data["title"].lower()
        section_data["summary"] = None
        if "reading" in section_name:
            section_data["summary"] = _section_performance_summary(
                subsections,
                "Reading",
            )
        elif "listening" in section_name:
            section_data["summary"] = _section_performance_summary(
                subsections,
                "Listening",
            )
        sections.append(section_data)
    return sections


def build_session_pdf_context(session):
    finalized_result = current_session_result(session)
    if finalized_result:
        return _build_finalized_session_pdf_context(session, finalized_result)
    responses = list(
        UserResponse.objects
        .filter(user_session_id=session.pk)
        .select_related("question__subsection__section")
        .prefetch_related("question__options")
        .order_by(
            "question__mock_test_section__order",
            "question__subsection__order",
            "question__id",
            "submitted_at",
        )
    )

    structured = OrderedDict()
    duplicate_groups = _duplicate_response_groups(responses)
    duplicate_ids = {
        response.id
        for group in duplicate_groups.values()
        for response in group
    }

    for r in responses:
        question = r.question
        subsection_obj = question.subsection
        section_obj = subsection_obj.section if subsection_obj else None

        section_title = (
            section_obj.name
            if section_obj and section_obj.name
            else "Other"
        )

        subsection_title = (
            subsection_obj.get_name_display()
            if subsection_obj
            else "Other"
        )

        section_data = structured.setdefault(section_title, {
            "title": section_title,
            "css_class": _section_css_class(section_title),
            "anchor": _section_anchor(section_title),
            "subsections": OrderedDict(),
        })
        subsection_data = section_data["subsections"].setdefault(subsection_title, {
            "title": subsection_title,
            "responses": [],
            "avg_score": 0,
            "avg_percent": 0,
        })

        eval_data = r.evaluation_result or {}
        evaluation = (
            eval_data.get("evaluation", {})
            if isinstance(eval_data, dict)
            else {}
        )
        scores = evaluation.get("scores", {})
        feedback = evaluation.get("feedback", {})
        answer = _response_answer_display(r)
        supports_language_annotations = (
            "writing" in section_title.lower()
            or (
                subsection_obj
                and subsection_obj.name == "summarize_spoken_text"
            )
        )
        language_errors = (
            _language_errors(feedback)
            if supports_language_annotations
            else []
        )

        display_status = "completed" if r.evaluated else r.evaluation_status

        subsection_data["responses"].append({
            "question": question.text or question.name or f"Question {question.pk}",
            "answer": answer,
            "answer_segments": _answer_segments(answer, language_errors),
            "correct_answer": correct_answer_for(
                subsection_obj.name if subsection_obj else "",
                _question_snapshot(question),
            ),
            "language_errors": language_errors,
            "response_id": r.id,
            "is_duplicate": r.id in duplicate_ids,
            "duplicate_count": len(duplicate_groups.get((r.user_session_id, r.question_id), [])),
            "evaluation_status": display_status,
            "evaluation_stage": r.evaluation_stage,
            "evaluation_error": r.evaluation_error,
            "skill_marks": _skill_marks(
                {skill: getattr(r, f"{skill}_score_awarded") for skill in SKILL_NAMES},
                {skill: getattr(question, f"{skill}_score_max") for skill in SKILL_NAMES},
            ),
            "scores": _score_items(scores, eval_data),
            "score_gate": _score_gate(eval_data),
            "score_overrides": _score_overrides(eval_data),
            "word_count": _word_count(subsection_obj.name if subsection_obj else "", answer),
            "feedback": _feedback_items(feedback),
            "feedback_details": _feedback_details(feedback),
            "answer_explanation": (
                feedback.get("explanation", "")
                if isinstance(feedback, dict)
                else question.answer_explanation
            ) or question.answer_explanation,
            "total_score": (
                (r.speaking_score_awarded or 0) +
                (r.writing_score_awarded or 0) +
                (r.reading_score_awarded or 0) +
                (r.listening_score_awarded or 0)
            ),
            "max_score": (
                (question.speaking_score_max or 0) +
                (question.writing_score_max or 0) +
                (question.reading_score_max or 0) +
                (question.listening_score_max or 0)
            ),
        })

    # avg calculation
    sections = []
    for section_data in structured.values():
        subsections = []
        for subsection_data in section_data["subsections"].values():
            items = subsection_data["responses"]
            total = sum(i["total_score"] for i in items)
            maximum = sum(i["max_score"] for i in items)
            count = len(items) or 1
            avg_score = round(total / count, 2)
            avg_max = round(maximum / count, 2)
            subsection_data["avg_score"] = avg_score
            subsection_data["avg_max"] = avg_max
            subsection_data["avg_percent"] = _score_percent(avg_score, avg_max)
            subsection_data["total_score"] = total
            subsection_data["total_max"] = maximum
            subsection_data["percent"] = round(_score_percent(total, maximum), 1)
            subsections.append(subsection_data)

        section_data["subsections"] = subsections
        section_name = section_data["title"].lower()
        section_data["summary"] = None
        if "reading" in section_name:
            section_data["summary"] = _section_performance_summary(
                subsections,
                "Reading",
            )
        elif "listening" in section_name:
            section_data["summary"] = _section_performance_summary(
                subsections,
                "Listening",
            )
        sections.append(section_data)

    skill_totals = {skill: _skill_total(responses, skill) for skill in SKILL_NAMES}

    return {
        "meta": {
            "name": session.name,
            "test": session.mock_test.title,
            "started_at": localtime(session.started_at),
            "result_version": None,
        },
        "skills": {
            skill: totals["scaled"] for skill, totals in skill_totals.items()
        } | {"overall": session.total_score},
        "score_table": _score_table(skill_totals, session.total_score),
        "section_links": _section_links(sections),
        "evaluation_summary": _evaluation_summary(responses),
        "sections": sections,
    }


def generate_session_pdf(session):
    context = build_session_pdf_context(session)
    html = render_to_string("pdf/session_report.html", context)
    return HTML(string=html).write_pdf()
