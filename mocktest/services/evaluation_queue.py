import logging

from celery import current_app
from django.conf import settings
from django.db import transaction
from kombu.exceptions import OperationalError
from redis.exceptions import RedisError

from mocktest.models import SingleResponse, UserResponse
from mocktest.services.evaluation_input import (
    response_input_issue,
)
from mocktest.services.evaluation_jobs import (
    dispatch_outbox_event,
    prepare_evaluation_dispatch,
    sent_but_never_started,
)


logger = logging.getLogger(__name__)


class EvaluationQueueUnavailable(RuntimeError):
    pass


class EvaluationInputUnavailable(EvaluationQueueUnavailable):
    pass


def _save_input_failure(response, issue):
    response.evaluation_result = issue.as_result()
    response.evaluation_status = "failed"
    response.evaluation_stage = "submission"
    response.evaluation_error = issue.message
    response.save(
        update_fields=[
            "evaluation_result",
            "evaluation_status",
            "evaluation_stage",
            "evaluation_error",
        ]
    )


def _save_queue_failure(response, error):
    error_type = error.__class__.__name__
    message = (
        f"Evaluation queue unavailable ({error_type}). Dispatch is saved and will "
        "retry automatically when Celery/Redis is healthy."
    )
    response.evaluation_result = {
        "ok": False,
        "stage": "queueing",
        "code": "evaluation_dispatch_pending",
        "retryable": True,
        "error": message,
    }
    response.evaluation_status = "pending"
    response.evaluation_stage = "queueing"
    response.evaluation_error = message
    response.save(
        update_fields=[
            "evaluation_result",
            "evaluation_status",
            "evaluation_stage",
            "evaluation_error",
        ]
    )
    return message


def prepare_response_evaluation(response):
    input_issue = response_input_issue(response)
    if input_issue:
        _save_input_failure(response, input_issue)
        raise EvaluationInputUnavailable(input_issue.message)

    with transaction.atomic():
        job, event = prepare_evaluation_dispatch(response)
        already_marked = (
            event is None and job.status == "completed" and response.evaluated
        )
        if already_marked:
            # This exact answer was already marked by the current engine, so
            # nothing will run. Resetting it to "pending" would leave it (and
            # its session) stuck forever; repair any answer an earlier requeue
            # left that way instead.
            repaired = type(response).objects.filter(
                pk=response.pk,
                evaluated=True,
                evaluation_status="pending",
            ).update(evaluation_status="completed")
            if repaired:
                response.evaluation_status = "completed"
        else:
            response.evaluation_status = "pending"
            response.evaluation_stage = ""
            response.evaluation_error = ""
            response.save(
                update_fields=[
                    "evaluation_status",
                    "evaluation_stage",
                    "evaluation_error",
                ]
            )
        if hasattr(response, "user_session_id"):
            from mocktest.services.session_finalization import (
                recalculate_session_state,
            )

            recalculate_session_state(response.user_session_id)

    return job, event


def dispatch_prepared_evaluation(response, job, event):

    if event is None:
        return "already_completed" if job.status == "completed" else "already_processing"

    outcome = dispatch_outbox_event(event.event_id)
    if outcome["status"] == "failed":
        exc = outcome["error"]
        logger.error(
            "Could not queue evaluation for %s id=%s error_type=%s",
            response.__class__.__name__,
            response.id,
            exc.__class__.__name__,
        )
        message = _save_queue_failure(response, exc)
        raise EvaluationQueueUnavailable(message) from exc
    return outcome["mode"]


def queue_response_evaluation(response):
    job, event = prepare_response_evaluation(response)
    return dispatch_prepared_evaluation(response, job, event)


def resend_lost_messages(limit):
    """Send answers for marking again when Redis lost their message.

    A message that is only slow is still in the queue, so nothing is sent until the
    queue is empty. Returns how many answers were sent.
    """
    lost = []
    for model in (UserResponse, SingleResponse):
        found = sent_but_never_started(model).values_list("pk", flat=True)
        lost += [(model, pk) for pk in found[:limit - len(lost)]]
    if not lost or not _queue_is_empty():
        return 0

    sent = 0
    for model, pk in lost:
        try:
            # Another worker may have picked it up since the search.
            response = sent_but_never_started(model).filter(pk=pk).first()
            if response is None:
                continue
            queue_response_evaluation(response)
        except EvaluationQueueUnavailable:
            continue  # The reason is saved on the answer.
        except Exception:
            # One odd answer must not stop the others from being recovered.
            logger.exception("Could not send %s id=%s for marking again", model.__name__, pk)
            continue
        sent += 1
    if sent:
        logger.warning("Sent %s answer(s) for marking again: their message was lost.", sent)
    return sent


def _queue_is_empty():
    queues = {settings.CELERY_EVALUATION_QUEUE, settings.CELERY_TRANSCRIPTION_QUEUE}
    try:
        with current_app.connection_for_read() as connection, connection.channel() as channel:
            return not any(channel.queue_declare(queue=name).message_count for name in queues)
    except (OSError, OperationalError, RedisError) as exc:
        logger.warning("Could not read the queue to look for lost messages: %s", exc)
        return False


def queue_user_response_evaluation(response):
    return queue_response_evaluation(response)
