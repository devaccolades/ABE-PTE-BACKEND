import os
import uuid
import subprocess
import logging
from celery import shared_task
from celery.exceptions import Ignore, Reject, Retry
from billiard.exceptions import SoftTimeLimitExceeded
from kombu.exceptions import OperationalError

from examinor.services.rule_evaluator import run_rule_evaluation, uses_rule_evaluation
from .models import *
from django.core.exceptions import ObjectDoesNotExist
from django.conf import settings
from django.db import DatabaseError
from django.utils import timezone
from mocktest.services.evaluation_jobs import (
    MAX_UNFINISHED_TRIES, STOPPED_CODE, seconds_until_free,
)
from mocktest.services.evaluation_input import (
    NO_SPEECH_ANSWER_STATUS,
    question_requires_audio,
    response_input_issue,
)
from mocktest.services.transcription import transcribe_and_analyse
from mocktest.services.transcription_quality import TranscriptionReliabilityError
from examinor.services.evaluation_context import (
    EvaluationContextError,
    question_source_payload,
)
from examinor.scoring.task_contracts import (
    PayloadStatus,
    has_usable_transcript,
    inspect_answer_payload,
    recording_has_no_speech,
    get_task_contract,
)
from examinor.scoring.validators import (
    rubric_maxima,
    validate_and_normalize_evaluation_result,
)
from examinor.services.orchestrator import (
    PROVIDER_OUTPUT_VALIDATION_ERROR_CODE,
    build_task_rubric,
    run_evaluation_for_subsection,
)
from examinor.services.openai_errors import SERVICE_UNAVAILABLE_CODE, ServiceUnavailableError
from examinor.services.prompt_builder import evaluation_answer_text
from examinor.services.prompt_copy import detect_prompt_copy, apply_prompt_copy_override
from examinor.services.strict_form import apply_strict_form_policy
from examinor.services.minimum_duration import apply_minimum_duration_policy
from examinor.services.known_answer_templates import apply_known_template_score_override
from examinor.services.repetitive_answer import (
    apply_repetition_score_override,
)
from mocktest.services.answer_integrity import inspect_answer_integrity


logger = logging.getLogger(__name__)


class EvaluationTaskFailed(RuntimeError):
    pass


def save_evaluation_failure(response, stage, error, extra=None):
    """Save a failed try. Pass retryable=True in extra only when the task will run again."""
    result = {
        "ok": False,
        "stage": stage,
        "error": str(error),
        "retryable": False,
    }
    if extra:
        result.update(extra)
    retryable = result["retryable"]
    response.evaluation_result = result
    response.evaluation_status = "failed"
    response.evaluation_stage = stage
    response.evaluation_error = str(error)
    response.save(
        update_fields=[
            "evaluation_result",
            "evaluation_status",
            "evaluation_stage",
            "evaluation_error",
        ]
    )
    from mocktest.services.evaluation_jobs import finish_evaluation_attempt

    finish_evaluation_attempt(
        response,
        succeeded=False,
        error=error,
        retryable=retryable,
    )


def keep_waiting_for_service(response, stage, error, reason):
    """End the task without a result when the answer goes back in the queue."""
    from mocktest.services.service_waiting import wait_for_service

    if wait_for_service(response, stage, error, reason):
        # Celery skips the next task of the chain and does not record a failure.
        raise Ignore()


def mark_evaluation_attempt(response, status, stage, task_id=""):
    from mocktest.services.evaluation_jobs import start_evaluation_attempt

    claim_status = start_evaluation_attempt(response, stage, task_id=task_id)
    if claim_status in {"busy", "completed", "stopped"}:
        return claim_status
    response.evaluation_status = status
    response.evaluation_stage = stage
    response.evaluation_error = ""
    response.evaluation_attempts += 1
    response.last_evaluation_attempt_at = timezone.now()
    response.save(
        update_fields=[
            "evaluation_status",
            "evaluation_stage",
            "evaluation_error",
            "evaluation_attempts",
            "last_evaluation_attempt_at",
        ]
    )
    return claim_status


def _run_ai_evaluation(question, evaluation_payload):
    try:
        evaluation_payload.update(question_source_payload(question))
    except EvaluationContextError as exc:
        return exc.as_result()
    return run_evaluation_for_subsection(
        question.subsection,
        question.text,
        evaluation_payload,
    )


def is_transient_evaluation_error(evaluation_result):
    if not isinstance(evaluation_result, dict):
        return False

    explicit_retryable = evaluation_result.get("retryable")
    if isinstance(explicit_retryable, bool):
        return explicit_retryable

    error = str(evaluation_result.get("error", "")).lower()
    transient_terms = (
        "timeout",
        "time limit",
        "rate limit",
        "connection",
        "temporarily",
        "service unavailable",
    )
    return any(term in error for term in transient_terms)


def claim_answer(task, response, status, stage):
    """Start a try. Returns False when the answer is already marked.

    Ends the task when another try holds the answer, or when the answer keeps
    stopping the worker.
    """
    claim_status = mark_evaluation_attempt(response, status, stage, task_id=task.request.id or "")
    if claim_status == "busy":
        run_again_when_free(task, response)
    if claim_status == "stopped":
        error = f"Marking stopped unexpectedly {MAX_UNFINISHED_TRIES} times in a row."
        save_evaluation_failure(response, stage, error, {"code": STOPPED_CODE})
        raise EvaluationTaskFailed(error)
    return claim_status != "completed"


def run_again_when_free(task, response):
    """Look at the answer again when the try that holds it must be over.

    After a crash, Celery returns the message at once but the crashed try still holds
    the answer. Another worker may also really be marking it, so it is not taken over.
    """
    # task.retry() would use up one of the answer's real retries.
    message = task.signature_from_request(
        countdown=seconds_until_free(response) + 1, retries=task.request.retries,
    )
    try:
        message.apply_async()
    except OperationalError as exc:
        # The five-minute recovery check finds the answer later.
        logger.warning("Could not queue %s id=%s to run again: %s", type(response).__name__, response.pk, exc)
    raise Ignore()


def has_retries_left(task):
    return task.request.retries < task.max_retries


def evaluation_retry_allowed(evaluation_result, current_retries):
    if not is_transient_evaluation_error(evaluation_result):
        return False
    if (
        evaluation_result.get("code")
        == PROVIDER_OUTPUT_VALIDATION_ERROR_CODE
    ):
        return current_retries < 1
    return True


def validation_rubric_for_subsection(subsection):
    if uses_rule_evaluation(subsection):
        return subsection.rubric
    return build_task_rubric(subsection)


def build_no_speech_evaluation_result(subsection):
    """Zero for a recording in which transcription heard no words."""
    result = build_unanswered_evaluation_result(subsection)
    result["evaluation"]["answer_status"] = NO_SPEECH_ANSWER_STATUS
    result["evaluation"]["feedback"]["summary"] = (
        "No speech was detected in the recording. This question received zero."
    )
    return result


def build_unanswered_evaluation_result(subsection):
    maxima = rubric_maxima(validation_rubric_for_subsection(subsection))
    if not maxima:
        maxima = {"score": 1.0}

    scores = {
        key: {"score": 0.0, "max": max_score}
        for key, max_score in maxima.items()
    }
    return {
        "ok": True,
        "evaluation": {
            "scores": scores,
            "weighted_score": 0.0,
            "max_score": sum(maxima.values()),
            "answer_status": PayloadStatus.UNANSWERED.value,
            "evaluation_source": "system",
            "feedback": {
                "summary": "No answer was submitted. This question received zero.",
                "details": [],
            },
        },
    }


def inspect_response_answer(response, subsection_name):
    return inspect_answer_payload(
        subsection_name,
        response.answer_data,
        has_audio=bool(response.answer_audio and response.answer_audio.name),
        has_transcript=has_usable_transcript(response.transcribed_audio_data),
    )


def save_missing_audio_failure(response):
    input_issue = response_input_issue(response)
    if input_issue:
        error = input_issue.message
        extra = {
            "code": input_issue.code,
            "retryable": input_issue.retryable,
        }
    else:
        error = "Original response audio is unavailable for transcription."
        extra = {"code": "response_audio_unavailable", "retryable": False}

    save_evaluation_failure(response, "transcription", error, extra)
    return error


def validate_evaluation_or_fail(response, evaluation_result, subsection):
    is_valid, normalized_result, error = validate_and_normalize_evaluation_result(
        evaluation_result,
        validation_rubric_for_subsection(subsection),
    )

    if is_valid:
        return apply_answer_integrity_policy(
            response,
            normalized_result,
            subsection,
        )

    save_evaluation_failure(
        response,
        "scoring",
        error,
        {"raw_evaluation": evaluation_result},
    )
    return None


def apply_answer_integrity_policy(response, evaluation_result, subsection):
    contract = get_task_contract(subsection.name)
    if not contract.repetition_profile:
        return evaluation_result

    payload = {
        "answer_data": response.answer_data,
        "transcribed_audio_data": response.transcribed_audio_data,
    }
    answer_text = evaluation_answer_text(payload)
    if not answer_text and isinstance(response.transcribed_audio_data, dict):
        transcription = response.transcribed_audio_data.get("transcription")
        if isinstance(transcription, str):
            answer_text = transcription
        else:
            answer_text = str(response.transcribed_audio_data.get("text") or "")

    integrity = inspect_answer_integrity(answer_text, subsection.name)
    result = apply_prompt_copy_override(
        evaluation_result,
        detect_prompt_copy(answer_text, response.question.text, subsection.name),
    )

    repetition_check = integrity["checks"]["repetition"]
    detection = repetition_check["evidence"]
    if repetition_check["enabled"]:
        result = apply_repetition_score_override(result, detection)

        if detection["is_repetitive"]:
            logger.warning(
                "Repetitive answer score override applied: response_model=%s "
                "response_id=%s subsection=%s score=%.4f ratio=%.4f version=%s",
                type(response).__name__,
                response.pk,
                subsection.name,
                detection["repetition_score"],
                detection["repetition_ratio"],
                detection["detector_version"],
            )
        elif detection["status"] == "moderate":
            logger.info(
                "Moderate answer repetition detected: response_model=%s "
                "response_id=%s subsection=%s score=%.4f ratio=%.4f version=%s",
                type(response).__name__,
                response.pk,
                subsection.name,
                detection["repetition_score"],
                detection["repetition_ratio"],
                detection["detector_version"],
            )

    template_check = integrity["checks"]["known_template"]
    template_detection = template_check["evidence"]
    semantic = result.get("integrity_checks", {}).get("template_content", {})
    if semantic.get("is_template_dominated"):
        logger.warning(
            "Template-content score override applied: response_model=%s response_id=%s "
            "subsection=%s generic_ratio=%.4f version=%s",
            type(response).__name__, response.pk, subsection.name,
            semantic["generic_word_ratio"], semantic["detector_version"],
        )
    if (
        template_detection["is_template_dominated"]
        and semantic.get("source_available") and semantic.get("context_complete")
        and semantic.get("assessment", {}).get("specific_points")
    ):
        template_detection = {
            **template_detection,
            "is_template_dominated": False,
            "status": "moderate",
            "lexical_match_would_block": True,
            "reason": "Known framework matched, but meaningful source-specific content was identified; review instead of automatic zero.",
        }
    if template_check["enabled"]:
        result = apply_known_template_score_override(result, template_detection)

    if template_detection["is_template_dominated"]:
        matched = template_detection["matched_template"] or {}
        logger.warning(
            "Known-template score override applied: response_model=%s "
            "response_id=%s subsection=%s template_id=%s ratio=%.4f "
            "original_words=%s version=%s",
            type(response).__name__,
            response.pk,
            subsection.name,
            matched.get("id"),
            template_detection["answer_match_ratio"],
            template_detection["original_word_count"],
            template_detection["detector_version"],
        )
    elif template_detection["status"] == "moderate":
        matched = template_detection["matched_template"] or {}
        logger.info(
            "Known-template usage detected: response_model=%s response_id=%s "
            "subsection=%s template_id=%s ratio=%.4f original_words=%s "
            "version=%s",
            type(response).__name__,
            response.pk,
            subsection.name,
            matched.get("id"),
            template_detection["answer_match_ratio"],
            template_detection["original_word_count"],
            template_detection["detector_version"],
        )

    result = apply_minimum_duration_policy(result, subsection.name, payload)
    return apply_strict_form_policy(result, subsection.name, answer_text)


def normalize_queued_question_id(response, question_id):
    try:
        queued_question_id = int(question_id)
    except (TypeError, ValueError):
        error = f"Queued question_id {question_id!r} is not a valid integer"
        save_evaluation_failure(response, "evaluation", error)
        return None, error

    if response.question_id != queued_question_id:
        error = (
            f"Queued question_id {queued_question_id} does not match "
            f"response question_id {response.question_id}"
        )
        save_evaluation_failure(response, "evaluation", error)
        return None, error

    return queued_question_id, None


    # print("Running Whisper transcription...")

    # if not os.path.exists(input_path):
    #     return {"error": "Audio file not found", "path": input_path}
    # try:
    #     subprocess.run(
    #         [
    #             "ffmpeg", "-y",
    #             "-i", input_path,
    #             "-ar", "16000",
    #             "-ac", "1",
    #             output_path
    #         ],
    #         check=True,
    #         stdout=subprocess.DEVNULL,
    #         stderr=subprocess.DEVNULL
    #     )
    # except Exception as e:
    #     return {
    #         "error": "FFmpeg conversion failed",
    #         "details": str(e)
    #     }

    # try:
    #     transcription = transcribe_and_analyse(output_path)
    # except Exception as e:
    #     return {
    #         "error": "Failed to transcribe audio",
    #         "details": str(e)
    #     }

    # user_response = UserResponse.objects.get(id=user_response_id)
    # user_response.transcribed_audio_data = transcription
    # user_response.save()

    # # cleanup
    # os.remove(input_path)
    # os.remove(output_path)

    # return {"status": "success", "transcription": transcription}
@shared_task(bind=True, max_retries=3, default_retry_delay=60)
def transcribe_task(self,user_response_id,):
    user_response = (
        UserResponse.objects
        .select_related("question__subsection")
        .get(id=user_response_id)
    )
    if not claim_answer(self, user_response, "transcribing", "transcription"):
        return user_response_id

    if not user_response.answer_audio:
        error = save_missing_audio_failure(user_response)
        raise EvaluationTaskFailed(error)

    input_path = user_response.answer_audio.path
    output_path = f"/tmp/{uuid.uuid4()}.wav"

    try:
        # Convert audio to wav
        subprocess.run([
            "ffmpeg",
            "-y",
            "-i", input_path,
            "-ar", "16000",
            "-ac", "1",
            output_path
        ], check=True)

        transcript = transcribe_and_analyse(output_path)

        user_response.transcribed_audio_data = transcript
        user_response.save()
        from mocktest.services.evaluation_jobs import finish_evaluation_attempt

        finish_evaluation_attempt(
            user_response,
            succeeded=True,
            result={"transcription": transcript},
            final=False,
        )
    except TranscriptionReliabilityError as e:
        save_evaluation_failure(user_response, "transcription", e, {
            "code": "unreliable_transcription", "retryable": False,
            "transcription_report": e.report,
        })
        raise EvaluationTaskFailed(str(e)) from e
    except ServiceUnavailableError as e:
        keep_waiting_for_service(user_response, "transcription", e, e.reason)
        save_evaluation_failure(user_response, "transcription", e, {
            "code": SERVICE_UNAVAILABLE_CODE, "service_reason": e.reason, "retryable": False,
        })
        raise EvaluationTaskFailed(str(e)) from e
    except Exception as e:
        save_evaluation_failure(
            user_response, "transcription", e, {"retryable": has_retries_left(self)},
        )
        raise self.retry(exc=e)
    finally:
        if os.path.exists(output_path):
            os.remove(output_path)

    return user_response_id

from django.db import transaction

@shared_task(bind=True, max_retries=3, default_retry_delay=60)
def evaluate_user_response(self, user_answer_id, question_id):
    print("Evaluation begins...")

    try:
        try:
            user_answer = (
                UserResponse.objects
                .select_related("question__subsection", "user_session")
                .get(id=user_answer_id)
            )
        except UserResponse.DoesNotExist:
            return {"error": f"UserResponse {user_answer_id} does not exist"}

        if not claim_answer(self, user_answer, "evaluating", "evaluation"):
            return {
                "status": "already_completed",
                "user_answer_id": user_answer_id,
                "question_id": user_answer.question_id,
            }

        queued_question_id, error = normalize_queued_question_id(
            user_answer,
            question_id,
        )
        if error:
            raise EvaluationTaskFailed(error)

        question = user_answer.question

        if not question.subsection:
            error = f"Question {question.id} has no subsection assigned"
            save_evaluation_failure(user_answer, "evaluation", error)
            raise EvaluationTaskFailed(error)
        
        evaluation_payload = {}

        if user_answer.answer_data:
            evaluation_payload["answer_data"] = user_answer.answer_data

        if question.correct_answer:
            evaluation_payload["reference_answer"] = question.correct_answer

        subsection = question.subsection.name
        subsection_obj = question.subsection

        no_speech = False
        if question_requires_audio(question):
            input_issue = response_input_issue(user_answer)
            no_speech = input_issue is None and recording_has_no_speech(
                user_answer.transcribed_audio_data
            )
            if not no_speech and not has_usable_transcript(
                user_answer.transcribed_audio_data
            ):
                if input_issue:
                    error = input_issue.message
                    extra = {
                        "code": input_issue.code,
                        "retryable": input_issue.retryable,
                    }
                else:
                    error = (
                        "Audio transcription is missing; queue transcription "
                        "before evaluation."
                    )
                    extra = None
                save_evaluation_failure(
                    user_answer,
                    "transcription",
                    error,
                    extra,
                )
                raise EvaluationTaskFailed(error)
            evaluation_payload["transcribed_audio_data"] = user_answer.transcribed_audio_data

        payload_inspection = inspect_response_answer(user_answer, subsection)

        if no_speech:
            evaluation_result = build_no_speech_evaluation_result(subsection_obj)
        elif payload_inspection.status == PayloadStatus.UNANSWERED:
            evaluation_result = build_unanswered_evaluation_result(subsection_obj)
        elif uses_rule_evaluation(subsection_obj):
            evaluation_result = run_rule_evaluation(
                user_answer=user_answer,
                question=question,
                subsection=subsection_obj,
            )
        else:
            # -------------------------
            # AI-BASED EVALUATION
            # -------------------------

            evaluation_result = _run_ai_evaluation(question, evaluation_payload)

        if not evaluation_result.get("ok", False):
            if evaluation_result.get("code") == SERVICE_UNAVAILABLE_CODE:
                keep_waiting_for_service(
                    user_answer,
                    "evaluation",
                    evaluation_result.get("error"),
                    evaluation_result.get("service_reason"),
                )
                evaluation_result = {**evaluation_result, "retryable": False}
            retryable = has_retries_left(self) and evaluation_retry_allowed(
                evaluation_result,
                self.request.retries,
            )
            evaluation_result = dict(evaluation_result)
            evaluation_result["retryable"] = retryable
            user_answer.evaluation_result = evaluation_result
            user_answer.evaluation_status = "failed"
            user_answer.evaluation_stage = "evaluation"
            user_answer.evaluation_error = evaluation_result.get("error") or "Evaluation failed"
            user_answer.save(
                update_fields=[
                    "evaluation_result",
                    "evaluation_status",
                    "evaluation_stage",
                    "evaluation_error",
                ]
            )
            from mocktest.services.evaluation_jobs import finish_evaluation_attempt

            finish_evaluation_attempt(
                user_answer,
                succeeded=False,
                error=user_answer.evaluation_error,
                retryable=retryable,
            )
            if retryable:
                raise self.retry(exc=Exception(evaluation_result.get("error")))
            raise EvaluationTaskFailed(user_answer.evaluation_error)

        evaluation_result = validate_evaluation_or_fail(
            user_answer,
            evaluation_result,
            subsection_obj,
        )
        if evaluation_result is None:
            raise EvaluationTaskFailed("Evaluation validation failed")

        with transaction.atomic():

            # 1️⃣ Save raw evaluation output
            user_answer.evaluation_result = evaluation_result
            user_answer.save(update_fields=["evaluation_result"])

            # 2️⃣ Apply trait → skill routing (UserResponse)
            user_answer.apply_skill_scores()

            # 3️⃣ Aggregate to session totals (UserMockTestSession)
            user_answer.user_session.aggregate_scores()

        from mocktest.services.evaluation_jobs import finish_evaluation_attempt

        finish_evaluation_attempt(
            user_answer,
            succeeded=True,
            result=evaluation_result,
        )

        return {
            "status": "success",
            "user_answer_id": user_answer_id,
            "question_id": queued_question_id,
            "subsection": subsection,
            "evaluation_result": evaluation_result,
        }

    except (Ignore, Reject, Retry):
        raise
    except EvaluationTaskFailed:
        raise
    except SoftTimeLimitExceeded:
        error = "Evaluation task exceeded its soft time limit"
        try:
            user_answer = UserResponse.objects.get(id=user_answer_id)
            save_evaluation_failure(
                user_answer, "evaluation", error, {"retryable": has_retries_left(self)},
            )
        except UserResponse.DoesNotExist:
            pass
        raise self.retry(exc=TimeoutError(error))
    except Exception as e:
        try:
            user_answer = UserResponse.objects.get(id=user_answer_id)
            save_evaluation_failure(user_answer, "evaluation", e)
        except UserResponse.DoesNotExist:
            pass
        raise
    


##### single answer gimmiks


@shared_task(bind=True, max_retries=3, default_retry_delay=60)
def transcribe_single_task(self,user_response_id,):
    user_response = (
        SingleResponse.objects
        .select_related("question__subsection")
        .get(id=user_response_id)
    )
    if not claim_answer(self, user_response, "transcribing", "transcription"):
        return user_response_id

    if not user_response.answer_audio:
        error = save_missing_audio_failure(user_response)
        raise EvaluationTaskFailed(error)

    input_path = user_response.answer_audio.path
    output_path = f"/tmp/{uuid.uuid4()}.wav"

    try:
        # Convert audio to wav
        subprocess.run([
            "ffmpeg",
            "-y",
            "-i", input_path,
            "-ar", "16000",
            "-ac", "1",
            output_path
        ], check=True)

        transcript = transcribe_and_analyse(output_path)

        user_response.transcribed_audio_data = transcript
        user_response.save()
        from mocktest.services.evaluation_jobs import finish_evaluation_attempt

        finish_evaluation_attempt(
            user_response,
            succeeded=True,
            result={"transcription": transcript},
            final=False,
        )
    except TranscriptionReliabilityError as e:
        save_evaluation_failure(user_response, "transcription", e, {
            "code": "unreliable_transcription", "retryable": False,
            "transcription_report": e.report,
        })
        raise EvaluationTaskFailed(str(e)) from e
    except ServiceUnavailableError as e:
        keep_waiting_for_service(user_response, "transcription", e, e.reason)
        save_evaluation_failure(user_response, "transcription", e, {
            "code": SERVICE_UNAVAILABLE_CODE, "service_reason": e.reason, "retryable": False,
        })
        raise EvaluationTaskFailed(str(e)) from e
    except Exception as e:
        save_evaluation_failure(
            user_response, "transcription", e, {"retryable": has_retries_left(self)},
        )
        raise self.retry(exc=e)
    finally:
        if os.path.exists(output_path):
            os.remove(output_path)

    return user_response_id

@shared_task(bind=True, max_retries=3, default_retry_delay=60)
def evaluate_single_response(self, user_answer_id, question_id):
    print("Evaluation begins...")

    try:
        try:
            user_answer = (
                SingleResponse.objects
                .select_related("question__subsection")
                .get(id=user_answer_id)
            )
        except SingleResponse.DoesNotExist:
            return {"error": f"UserResponse {user_answer_id} does not exist"}

        if not claim_answer(self, user_answer, "evaluating", "evaluation"):
            return {
                "status": "already_completed",
                "user_answer_id": user_answer_id,
                "question_id": user_answer.question_id,
            }

        queued_question_id, error = normalize_queued_question_id(
            user_answer,
            question_id,
        )
        if error:
            raise EvaluationTaskFailed(error)

        question = user_answer.question

        if not question.subsection:
            error = f"Question {question.id} has no subsection assigned"
            save_evaluation_failure(user_answer, "evaluation", error)
            raise EvaluationTaskFailed(error)
        
        evaluation_payload = {}

        if user_answer.answer_data:
            evaluation_payload["answer_data"] = user_answer.answer_data

        if question.correct_answer:
            evaluation_payload["reference_answer"] = question.correct_answer

        subsection = question.subsection.name
        subsection_obj = question.subsection

        no_speech = False
        if question_requires_audio(question):
            input_issue = response_input_issue(user_answer)
            no_speech = input_issue is None and recording_has_no_speech(
                user_answer.transcribed_audio_data
            )
            if not no_speech and not has_usable_transcript(
                user_answer.transcribed_audio_data
            ):
                if input_issue:
                    error = input_issue.message
                    extra = {
                        "code": input_issue.code,
                        "retryable": input_issue.retryable,
                    }
                else:
                    error = (
                        "Audio transcription is missing; queue transcription "
                        "before evaluation."
                    )
                    extra = None
                save_evaluation_failure(
                    user_answer,
                    "transcription",
                    error,
                    extra,
                )
                raise EvaluationTaskFailed(error)
            evaluation_payload["transcribed_audio_data"] = user_answer.transcribed_audio_data

        payload_inspection = inspect_response_answer(user_answer, subsection)

        if no_speech:
            evaluation_result = build_no_speech_evaluation_result(subsection_obj)
        elif payload_inspection.status == PayloadStatus.UNANSWERED:
            evaluation_result = build_unanswered_evaluation_result(subsection_obj)
        elif uses_rule_evaluation(subsection_obj):
            evaluation_result = run_rule_evaluation(
                user_answer=user_answer,
                question=question,
                subsection=subsection_obj,
            )
        else:
            # -------------------------
            # AI-BASED EVALUATION
            # -------------------------

            evaluation_result = _run_ai_evaluation(question, evaluation_payload)

        if not evaluation_result.get("ok", False):
            if evaluation_result.get("code") == SERVICE_UNAVAILABLE_CODE:
                keep_waiting_for_service(
                    user_answer,
                    "evaluation",
                    evaluation_result.get("error"),
                    evaluation_result.get("service_reason"),
                )
                evaluation_result = {**evaluation_result, "retryable": False}
            retryable = has_retries_left(self) and evaluation_retry_allowed(
                evaluation_result,
                self.request.retries,
            )
            evaluation_result = dict(evaluation_result)
            evaluation_result["retryable"] = retryable
            user_answer.evaluation_result = evaluation_result
            user_answer.evaluation_status = "failed"
            user_answer.evaluation_stage = "evaluation"
            user_answer.evaluation_error = evaluation_result.get("error") or "Evaluation failed"
            user_answer.save(
                update_fields=[
                    "evaluation_result",
                    "evaluation_status",
                    "evaluation_stage",
                    "evaluation_error",
                ]
            )
            from mocktest.services.evaluation_jobs import finish_evaluation_attempt

            finish_evaluation_attempt(
                user_answer,
                succeeded=False,
                error=user_answer.evaluation_error,
                retryable=retryable,
            )
            if retryable:
                raise self.retry(exc=Exception(evaluation_result.get("error")))
            raise EvaluationTaskFailed(user_answer.evaluation_error)

        evaluation_result = validate_evaluation_or_fail(
            user_answer,
            evaluation_result,
            subsection_obj,
        )
        if evaluation_result is None:
            raise EvaluationTaskFailed("Evaluation validation failed")

        with transaction.atomic():

            # 1️⃣ Save raw evaluation output
            user_answer.evaluation_result = evaluation_result
            user_answer.save(update_fields=["evaluation_result"])

            # 2️⃣ Apply trait → skill routing (UserResponse)
            user_answer.apply_skill_scores()

            # 3️⃣ Aggregate to session totals (UserMockTestSession)
            # user_answer.user_session.aggregate_scores()

        from mocktest.services.evaluation_jobs import finish_evaluation_attempt

        finish_evaluation_attempt(
            user_answer,
            succeeded=True,
            result=evaluation_result,
        )

        return {
            "status": "success",
            "user_answer_id": user_answer_id,
            "question_id": queued_question_id,
            "subsection": subsection,
            "evaluation_result": evaluation_result,
        }

    except (Ignore, Reject, Retry):
        raise
    except EvaluationTaskFailed:
        raise
    except SoftTimeLimitExceeded:
        error = "Evaluation task exceeded its soft time limit"
        try:
            user_answer = SingleResponse.objects.get(id=user_answer_id)
            save_evaluation_failure(
                user_answer, "evaluation", error, {"retryable": has_retries_left(self)},
            )
        except SingleResponse.DoesNotExist:
            pass
        raise self.retry(exc=TimeoutError(error))
    except Exception as e:
        try:
            user_answer = SingleResponse.objects.get(id=user_answer_id)
            save_evaluation_failure(user_answer, "evaluation", e)
        except SingleResponse.DoesNotExist:
            pass
        raise


@shared_task
def dispatch_evaluation_outbox(batch_size=None):
    """Publish durable evaluation events that were not accepted by Redis."""
    from django.conf import settings
    from mocktest.services.evaluation_jobs import dispatch_pending_outbox_events

    batch_size = (
        settings.EVALUATION_OUTBOX_BATCH_SIZE
        if batch_size is None
        else int(batch_size)
    )
    return dispatch_pending_outbox_events(batch_size=batch_size)


@shared_task
def recover_stale_evaluations(stale_after_minutes=None, batch_size=None):
    """Requeue evaluations that an interrupted worker or a lost message left behind."""
    from django.conf import settings
    from mocktest.services.evaluation_queue import (
        queue_response_evaluation,
        resend_lost_messages,
    )

    stale_after_minutes = (
        settings.EVALUATION_STALE_AFTER_MINUTES
        if stale_after_minutes is None
        else int(stale_after_minutes)
    )
    batch_size = (
        settings.EVALUATION_RECOVERY_BATCH_SIZE
        if batch_size is None
        else int(batch_size)
    )
    if stale_after_minutes < 1:
        raise ValueError("stale_after_minutes must be at least 1")
    if batch_size < 1:
        raise ValueError("batch_size must be at least 1")

    # This needs an empty queue, so it runs before anything else is sent.
    resent = resend_lost_messages(batch_size)

    cutoff = timezone.now() - timezone.timedelta(minutes=stale_after_minutes)
    recovered = 0
    processed = 0
    queue_failures = 0
    by_model = {}

    for response_model in (UserResponse, SingleResponse):
        remaining = batch_size - processed
        if remaining <= 0:
            break

        response_ids = list(
            response_model.objects.filter(
                evaluated=False,
                evaluation_status__in=("transcribing", "evaluating"),
                last_evaluation_attempt_at__lte=cutoff,
            )
            .order_by("last_evaluation_attempt_at", "id")
            .values_list("id", flat=True)[:remaining]
        )

        model_recovered = 0
        for response_id in response_ids:
            processed += 1
            response = (
                response_model.objects.select_related("question__subsection")
                .filter(
                    id=response_id,
                    evaluated=False,
                    evaluation_status__in=("transcribing", "evaluating"),
                    last_evaluation_attempt_at__lte=cutoff,
                )
                .first()
            )
            if response is None:
                continue

            try:
                queue_response_evaluation(response)
            except Exception:
                queue_failures += 1
                continue

            recovered += 1
            model_recovered += 1

        by_model[response_model.__name__] = model_recovered

    return {
        "recovered": recovered,
        "resent": resent,
        "processed": processed,
        "queue_failures": queue_failures,
        "by_model": by_model,
        "stale_after_minutes": stale_after_minutes,
    }
    
