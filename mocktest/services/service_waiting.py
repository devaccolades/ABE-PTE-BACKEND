"""Keep an answer waiting while the AI service it needs is down."""

from bisect import bisect
from collections import Counter
from datetime import timedelta
from itertools import takewhile

from django.db import transaction
from django.utils import timezone

from examinor.services.openai_errors import SERVICE_UNAVAILABLE_CODE
from mocktest.models import EvaluationAttempt, EvaluationJob, EvaluationOutbox, Question
from mocktest.services.evaluation_jobs import _latest_job


WAITING_STAGE = "waiting_for_service"
RETRY_DELAYS_SECONDS = (60, 120, 300)
MAX_FAILURES_WHILE_SERVICE_WORKS = 10
# Working once between two tries can be the edge of an outage; three times is not.
MIN_TIMES_SERVICE_WORKED = 3
LONGEST_WAIT_WHILE_SERVICE_WORKS = timedelta(days=1)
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
        if attempt and _is_this_answers_fault(
            job, stage, [(attempt.started_at, reason), *earlier]
        ):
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


def service_worked_since(stage, when):
    """True when the service finished any answer at this stage after the given time."""
    finished = EvaluationAttempt.objects.filter(stage=stage, error_category="", finished_at__gt=when)
    if stage == "transcription":
        return finished.exists()
    return any(map(_used_the_service, finished.values_list("normalized_result", flat=True).iterator()))


def _earlier_outages(job, stage):
    """The unbroken run of outages before this try, latest first: (started_at, reason)."""
    tries = job.attempts.filter(stage=stage, finished_at__isnull=False).order_by("-attempt_number")
    outages = takewhile(
        lambda attempt: attempt[2] == SERVICE_UNAVAILABLE_CODE,
        tries.values_list("started_at", "error_code", "error_category"),
    )
    return [(started_at, reason) for started_at, reason, _ in outages]


def _is_this_answers_fault(job, stage, outages):
    """True when only this answer keeps failing while the service works for others.

    outages is the unbroken run up to and including this try, latest first.
    """
    own = takewhile(lambda outage: outage[1] in REASONS_ONE_ANSWER_CAN_CAUSE, outages)
    tries = [started_at for started_at, _ in own][::-1]
    if len(tries) < MAX_FAILURES_WHILE_SERVICE_WORKS:
        return False

    # Gap 1 is the time between the first and second try.
    worked, failed = Counter(), Counter()
    for finished_at, service_worked in _other_answers(job, stage, tries[0], tries[-1]):
        (worked if service_worked else failed)[bisect(tries, finished_at)] += 1

    # In a partial outage a few answers still get through. Count from when most of them do.
    outage_ended = max((gap for gap in failed if failed[gap] > worked[gap]), default=0)
    mostly_worked = [gap for gap in worked if gap > outage_ended and worked[gap] > failed[gap]]
    if len(_tries_while_it_worked(tries, mostly_worked)) >= MAX_FAILURES_WHILE_SERVICE_WORKS:
        return True

    # Several bad answers make it look as if most fail, so after a day any success counts.
    counted = _tries_while_it_worked(tries, worked)
    return (
        len(counted) >= MAX_FAILURES_WHILE_SERVICE_WORKS
        and counted[-1] - counted[0] >= LONGEST_WAIT_WHILE_SERVICE_WORKS
    )


def _tries_while_it_worked(tries, gaps):
    """The tries since the service first worked, or none if it worked in too few gaps."""
    return tries[min(gaps) - 1:] if len(gaps) >= MIN_TIMES_SERVICE_WORKED else []


def _other_answers(job, stage, after, before):
    """When other answers finished this stage, and whether the service worked for them."""
    others = EvaluationAttempt.objects.filter(
        stage=stage, finished_at__gt=after, finished_at__lt=before,
        error_category__in=("", SERVICE_UNAVAILABLE_CODE),
    ).exclude(job=job)
    if stage == "transcription":
        rows = others.values_list("finished_at", "error_category")
        return [(finished_at, not outage) for finished_at, outage in rows]

    # Long answers can time out while short ones work, so compare like with like.
    subsection = Question.objects.filter(pk=job.question_id).values("subsection__name")
    same_type = Question.objects.filter(subsection__name__in=subsection).values("pk")
    rows = others.filter(job__question_id__in=same_type).values_list(
        "finished_at", "error_category", "normalized_result",
    )
    return [
        (finished_at, not outage)
        for finished_at, outage, result in rows
        if outage or _used_the_service(result)
    ]


def _used_the_service(result):
    """False for marks made without AI: our own rules, automatic zeros and saved results."""
    return bool(
        result.get("model")
        and result.get("provider_called") is not False
        and not result.get("cached")
    )
