"""Keep an answer waiting while the AI service it needs is down."""

from datetime import timedelta
from itertools import pairwise

from django.db import transaction
from django.utils import timezone

from examinor.services.openai_errors import SERVICE_UNAVAILABLE_CODE
from mocktest.models import EvaluationAttempt, EvaluationJob, EvaluationOutbox, Question
from mocktest.services.evaluation_jobs import _latest_job


WAITING_STAGE = "waiting_for_service"
RETRY_DELAYS_SECONDS = (60, 120, 300)
MAX_FAILURES_WHILE_SERVICE_WORKS = 10
# One mark between two tries can be the edge of an outage; three are not.
MIN_TIMES_SERVICE_WORKED = 3
# A refused key, empty account, rate limit or lost connection is never one answer's fault.
REASONS_ONE_ANSWER_CAN_CAUSE = frozenset({"timeout", "server_error"})


def wait_for_service(response, stage, error, reason):
    """Put an answer that met an outage back in the queue, to be tried again later.

    stage is "transcription" or "evaluation". Returns False, having changed nothing,
    when the answer should be marked as failed instead.
    """
    job = _latest_job(response)
    if job is None:
        return False

    with transaction.atomic():
        events = EvaluationOutbox.objects.filter(job=job, published_at__isnull=True)
        # The dispatcher locks an event before its job, so the same order avoids a deadlock.
        list(events.select_for_update())
        job = EvaluationJob.objects.select_for_update().get(pk=job.pk)
        attempt = job.attempts.filter(finished_at__isnull=True).order_by("-attempt_number").first()
        earlier = _earlier_outages(job, stage)
        if attempt and _is_this_answers_fault(job, stage, reason, [attempt, *earlier]):
            return False

        now = timezone.now()
        error = str(error)
        if attempt:
            attempt.finished_at = now
            attempt.latency_ms = max(0, int((now - attempt.started_at).total_seconds() * 1000))
            attempt.retryable = True
            attempt.error_category = SERVICE_UNAVAILABLE_CODE
            attempt.error_code = reason
            attempt.error_detail = error
            attempt.save(update_fields=[
                "finished_at", "latency_ms", "retryable",
                "error_category", "error_code", "error_detail",
            ])

        delay = RETRY_DELAYS_SECONDS[min(len(earlier), len(RETRY_DELAYS_SECONDS) - 1)]
        job.status = "waiting_dispatch"
        job.available_at = now + timedelta(seconds=delay)
        job.lease_owner = ""
        job.lease_expires_at = None
        job.save(update_fields=[
            "status", "available_at", "lease_owner", "lease_expires_at", "updated_at",
        ])
        # A dispatcher may still be recording the publish that started this task.
        # Close that event first, or it would close the new one.
        events.update(published_at=now, locked_at=None, lock_token=None)
        EvaluationOutbox.objects.create(job=job, event_type="dispatch")

        response.evaluation_result = {
            "ok": False,
            "code": SERVICE_UNAVAILABLE_CODE,
            "service_reason": reason,
            "stage": stage,
            "error": error,
            "retryable": True,
        }
        response.evaluation_status = "pending"
        response.evaluation_stage = WAITING_STAGE
        response.evaluation_error = error
        response.save(update_fields=[
            "evaluation_result", "evaluation_status", "evaluation_stage", "evaluation_error",
        ])
    return True


def _earlier_outages(job, stage):
    """Tries at this stage that ended in an outage, newest first, back to the last that did not."""
    outages = []
    tries = job.attempts.filter(stage=stage, finished_at__isnull=False).order_by("-attempt_number")
    for attempt in tries[:MAX_FAILURES_WHILE_SERVICE_WORKS - 1]:
        if attempt.error_category != SERVICE_UNAVAILABLE_CODE:
            break
        outages.append(attempt)
    return outages


def _is_this_answers_fault(job, stage, reason, outages):
    """True when only this answer keeps failing: the service worked for others between its tries."""
    if reason not in REASONS_ONE_ANSWER_CAN_CAUSE or len(outages) < MAX_FAILURES_WHILE_SERVICE_WORKS:
        return False
    tries = [attempt.started_at for attempt in reversed(outages)]
    worked_at = _times_service_worked(job, stage, since=tries[0])
    gaps_it_worked_in = sum(
        any(start < worked < end for worked in worked_at) for start, end in pairwise(tries)
    )
    return gaps_it_worked_in >= MIN_TIMES_SERVICE_WORKED


def _times_service_worked(job, stage, since):
    """When the service finished other answers at this stage."""
    finished = EvaluationAttempt.objects.filter(
        stage=stage, finished_at__gt=since, error_category="",
    ).exclude(job=job)
    if stage == "transcription":
        return list(finished.values_list("finished_at", flat=True))

    # Long answers can time out while short ones work, so compare like with like.
    subsection = Question.objects.filter(pk=job.question_id).values("subsection__name")
    same_type = Question.objects.filter(subsection__name__in=subsection).values("pk")
    return [
        finished_at
        for finished_at, result in finished.filter(job__question_id__in=same_type)
        .values_list("finished_at", "normalized_result")
        if _used_the_service(result)
    ]


def _used_the_service(result):
    evaluation = result.get("evaluation") or {}
    return not (
        evaluation.get("evaluation_source") == "system"
        or result.get("provider_called") is False
        or result.get("cached")
    )
