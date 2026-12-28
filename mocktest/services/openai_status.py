"""OpenAI availability as seen by staff, derived from recent evaluation outcomes."""

from django.db.models import Max, Min, Q
from django.urls import reverse

from examinor.services.openai_errors import SERVICE_UNAVAILABLE_CODE
from mocktest.models import EvaluationAttempt, SingleResponse, UserResponse
from mocktest.services.evaluation_jobs import response_type_for


BILLING_URL = "https://platform.openai.com/settings/organization/billing/"
CREDIT_MARKERS = ("credits exhausted", "insufficient_quota", "credit_balance_exhausted", "no credits remaining")
# Before credit exhaustion was reported separately it was stored as a rate limit.
RATE_LIMIT_MARKERS = ("rate limit", "too many requests", "429", "quota")
RESPONSE_MODELS = (UserResponse, SingleResponse)


def _matches(markers):
    query = Q()
    for marker in markers:
        query |= Q(evaluation_error__icontains=marker)
    return query


def _failures(markers, *, excluding=()):
    count, latest = 0, None
    for model in RESPONSE_MODELS:
        failed = model.objects.filter(evaluation_status="failed").filter(_matches(markers))
        if excluding:
            failed = failed.exclude(_matches(excluding))
        count += failed.count()
        latest = _later(latest, failed.aggregate(latest=Max("last_evaluation_attempt_at"))["latest"])
    return count, latest


def _later(*values):
    present = [value for value in values if value is not None]
    return max(present) if present else None


def _waiting_answers():
    """Count the answers waiting for the AI service, with the latest reason and first outage."""
    count, latest, since = 0, None, None
    for model in RESPONSE_MODELS:
        # The outage stays in the result while an answer is being tried again, so it still counts.
        waiting = model.objects.filter(
            evaluation_status__in=("pending", "transcribing", "evaluating"),
            evaluation_result__code=SERVICE_UNAVAILABLE_CODE,
        )
        newest = waiting.order_by("-last_evaluation_attempt_at").first()
        if newest is None:
            continue
        count += waiting.count()
        if latest is None or newest.last_evaluation_attempt_at > latest.last_evaluation_attempt_at:
            latest = newest
        first_outage = EvaluationAttempt.objects.filter(
            job__response_type=response_type_for(newest),
            job__response_id__in=waiting.values("pk"),
            error_category=SERVICE_UNAVAILABLE_CODE,
        ).aggregate(first=Min("started_at"))["first"]
        since = min(filter(None, (since, first_outage)), default=None)
    reason = latest.evaluation_result.get("service_reason") if latest else None
    return count, reason, since


def _waiting_status(count, reason, since):
    answers, they = ("1 answer is", "it") if count == 1 else (f"{count} answers are", "they")
    if reason == "credits":
        state, tone, title = "credits_exhausted", "danger", "OpenAI credits exhausted"
        advice = f"Add credits and {they} will be marked automatically."
    elif reason == "auth":
        state, tone, title = "waiting", "danger", "The AI service refused our key"
        advice = "Check the key in the server settings."
    else:
        state, tone, title = "waiting", "warning", "The AI service is not answering"
        advice = f"{they.capitalize()} will be marked automatically when the service is back."
    return {"state": state, "tone": tone, "since": since, "title": title,
            "detail": f"{answers} waiting. {advice}"}


def openai_status():
    """Return the current OpenAI state for the dashboard and admin warnings.

    Answers waiting for the service show that it is down, whatever else completes.
    Otherwise an outage is current when its latest failure is newer than the latest
    successful evaluation; once evaluations succeed again, earlier failures are
    reported as needing a retry.
    """
    waiting_count, waiting_reason, waiting_since = _waiting_answers()
    credit_count, credit_latest = _failures(CREDIT_MARKERS)
    limit_count, limit_latest = _failures(RATE_LIMIT_MARKERS, excluding=CREDIT_MARKERS)
    last_success = None
    for model in RESPONSE_MODELS:
        last_success = _later(
            last_success,
            model.objects.filter(evaluation_status="completed")
            .aggregate(latest=Max("last_evaluation_attempt_at"))["latest"],
        )

    def current(latest):
        return latest is not None and (last_success is None or latest > last_success)

    status = {
        "affected": credit_count + limit_count,
        "waiting": waiting_count,
        "last_success": last_success,
        "billing_url": BILLING_URL,
        "failed_url": reverse("admin:mocktest_userresponse_changelist") + "?evaluation_status__exact=failed",
        "single_failed_url": reverse("admin:mocktest_singleresponse_changelist") + "?evaluation_status__exact=failed",
    }
    if waiting_count:
        return {**status, **_waiting_status(waiting_count, waiting_reason, waiting_since)}
    if credit_count and current(credit_latest):
        return {**status, "state": "credits_exhausted", "tone": "danger", "since": credit_latest,
                "title": "OpenAI credits exhausted",
                "detail": "Speaking and writing evaluations are failing. Add credits, then retry the failed responses."}
    if limit_count and current(limit_latest):
        return {**status, "state": "rate_limited", "tone": "warning", "since": limit_latest,
                "title": "OpenAI is rejecting requests",
                "detail": "Rate limit or credits: evaluations are failing. Check the OpenAI billing page, then retry the failed responses."}
    detail = "Evaluations are completing normally."
    if status["affected"]:
        detail = (f"Working again. {status['affected']} response(s) failed during an earlier "
                  "OpenAI outage and need a retry.")
    return {**status, "state": "working", "tone": "success", "since": None,
            "title": "OpenAI working", "detail": detail}
