import math
import re
from copy import deepcopy
from difflib import SequenceMatcher
from html import unescape

from examinor.services.prompt_builder import evaluation_answer_text
from examinor.services.text_normalization import spelling_key, straighten_apostrophes
from mocktest.services.audio_analysis import FILLERS


WORD_RE = re.compile(r"[^\W_]+(?:['-][^\W_]+)?", re.UNICODE)
HTML_TAG_RE = re.compile(r"<[^>]+>")
REFERENCE_CONTENT_TASKS = {"read_aloud", "repeat_sentence"}
REPEAT_SENTENCE_MINIMUM_WORDS = 3
MEASURED_EVIDENCE_VERSIONS = {
    "speech-evidence-v2",
    "speech-evidence-v3",
    "speech-evidence-v4",
}


def apply_speech_score_guardrails(
    evaluation,
    *,
    task_type,
    question_text,
    evaluation_payload,
):
    """Limit speech scores using evidence stored with the transcript.

    Scores are only ever lowered, except Repeat Sentence content: the words that
    were repeated set a minimum band as well.
    """
    result = deepcopy(evaluation)
    scores = result.get("scores")
    if not isinstance(scores, dict):
        return result

    transcript_data = evaluation_payload.get("transcribed_audio_data")
    if not isinstance(transcript_data, dict):
        return result

    adjustments = []
    if task_type in REFERENCE_CONTENT_TASKS and "content" in scores:
        answer = _transcript_text(transcript_data)
        maximum = _score_maximum(scores["content"])
        reference_text = question_text
        reference_source = "question_text"
        if task_type == "repeat_sentence":
            configured_reference = evaluation_payload.get("reference_answer")
            if isinstance(configured_reference, str) and configured_reference.strip():
                reference_text = configured_reference
                reference_source = "reference_answer"
        content_cap, similarity = _content_cap(
            task_type,
            reference_text,
            answer,
            maximum,
        )
        content_floor, matched_words, reference_words = 0.0, 0, 0
        if task_type == "repeat_sentence":
            content_floor, matched_words, reference_words = _repeat_content_floor(
                reference_text,
                answer,
                maximum,
            )
            content_cap = max(content_cap, content_floor)
        _cap_score(
            scores,
            "content",
            content_cap,
            adjustments,
            reason="reference_word_alignment",
            evidence={
                "word_alignment_ratio": similarity,
                "reference_source": reference_source,
            },
        )
        _raise_score(
            scores,
            "content",
            content_floor,
            adjustments,
            reason="reference_word_count",
            evidence={
                "matched_words": matched_words,
                "reference_words": reference_words,
                "reference_source": reference_source,
            },
        )

    if transcript_data.get("analysis_version") in MEASURED_EVIDENCE_VERSIONS:
        fluency_band = _nested_number(
            transcript_data,
            "fluency_analysis",
            "overall_score_0_to_5",
        )
        if fluency_band is not None:
            _cap_score(
                scores,
                "oral_fluency",
                fluency_band,
                adjustments,
                reason="measured_fluency_band",
                evidence={
                    "speech_rate_wpm": transcript_data.get("fluency_analysis", {}).get("speech_rate_wpm"),
                    "speech_span_seconds": transcript_data.get("fluency_analysis", {}).get("speech_span_seconds"),
                },
            )

        pronunciation_band = _nested_number(
            transcript_data,
            "pronunciation_analysis",
            "overall_score_0_to_5",
        )
        if pronunciation_band is not None:
            _cap_score(
                scores,
                "pronunciation",
                pronunciation_band,
                adjustments,
                reason="acoustic_recognition_confidence",
            )

    if adjustments:
        result["score_guardrails"] = adjustments
        result["weighted_score"] = sum(
            float(payload.get("score") or 0)
            for payload in scores.values()
            if isinstance(payload, dict)
        )
    return result


def _content_cap(task_type, reference, answer, maximum):
    reference_tokens = _tokens(reference)
    answer_tokens = _tokens(answer)
    if not reference_tokens or not answer_tokens:
        return 0.0, 0.0
    matcher = SequenceMatcher(
        None,
        reference_tokens,
        answer_tokens,
        autojunk=False,
    )
    if task_type == "read_aloud":
        # Read Aloud bands are the share of prompt words reproduced correctly:
        # 15% per band, so 90% earns the maximum of 6.
        reproduced = sum(block.size for block in matcher.get_matching_blocks())
        share = reproduced / len(reference_tokens)
        return float(min(maximum, math.floor(share * maximum / 0.9 + 1e-9))), round(share, 4)
    similarity = matcher.ratio()
    if similarity >= 0.80:
        cap = maximum
    elif similarity >= 0.55:
        cap = min(maximum, 2.0)
    elif similarity >= 0.25:
        cap = min(maximum, 1.0)
    else:
        cap = 0.0
    return float(cap), round(similarity, 4)


def _repeat_content_floor(reference, answer, maximum):
    """Lowest Repeat Sentence content band the repeated words justify.

    Every word in order earns 3, at least half of them earns 2 and any three
    earn 1, so a partly repeated sentence is not zeroed. This is only
    a minimum because a transcript may spell a correct word differently, such as
    "4" for "four"; the model may still score those answers higher.
    """
    expected = _spoken_words(reference)
    spoken = _spoken_words(answer)
    if not expected:
        return 0.0, 0, 0
    matched = _words_in_order(expected, spoken)
    exact = any(
        spoken[start:start + len(expected)] == expected
        for start in range(len(spoken) - len(expected) + 1)
    )
    if exact:
        floor = 3.0
    elif matched * 2 >= len(expected):
        floor = 2.0
    elif matched >= REPEAT_SENTENCE_MINIMUM_WORDS:
        floor = 1.0
    else:
        floor = 0.0
    return min(floor, maximum), matched, len(expected)


def _spoken_words(value):
    """Words without the hesitations and repeats that content ignores."""
    words = []
    for word in _tokens(str(value or "").replace("-", " ")):
        if word not in FILLERS and (not words or words[-1] != word):
            words.append(word)
    return words


def _words_in_order(expected, spoken):
    """Length of the longest common subsequence of two word lists."""
    previous = [0] * (len(spoken) + 1)
    for word in expected:
        current = [0]
        for index, candidate in enumerate(spoken, start=1):
            current.append(
                previous[index - 1] + 1
                if word == candidate
                else max(previous[index], current[-1])
            )
        previous = current
    return previous[-1]


def _raise_score(scores, key, floor, adjustments, *, reason, evidence):
    payload = scores.get(key)
    if not isinstance(payload, dict):
        return
    current = float(payload.get("score") or 0)
    if current >= floor:
        return
    payload["score"] = floor
    adjustments.append({
        "criterion": key,
        "original_score": current,
        "adjusted_score": floor,
        "reason": reason,
        "evidence": evidence,
    })


def _cap_score(scores, key, cap, adjustments, *, reason, evidence=None):
    payload = scores.get(key)
    if not isinstance(payload, dict):
        return
    current = float(payload.get("score") or 0)
    maximum = _score_maximum(payload)
    normalized_cap = min(max(float(cap), 0.0), maximum)
    if current <= normalized_cap:
        return
    payload["score"] = normalized_cap
    adjustment = {
        "criterion": key,
        "original_score": current,
        "adjusted_score": normalized_cap,
        "reason": reason,
    }
    if evidence:
        adjustment["evidence"] = evidence
    adjustments.append(adjustment)


def _transcript_text(transcript_data):
    return evaluation_answer_text({"transcribed_audio_data": transcript_data})


def _tokens(value):
    text = straighten_apostrophes(unescape(HTML_TAG_RE.sub(" ", str(value or ""))))
    return [spelling_key(token.casefold()) for token in WORD_RE.findall(text)]


def _score_maximum(payload):
    return float(payload.get("max", payload.get("maximum")) or 0)


def _nested_number(value, *keys):
    current = value
    for key in keys:
        if not isinstance(current, dict):
            return None
        current = current.get(key)
    try:
        return float(current)
    except (TypeError, ValueError):
        return None
