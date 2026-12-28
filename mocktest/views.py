import os
import uuid
import tempfile
import logging
import json
from io import BytesIO
from urllib.parse import urlencode
from django.db import DatabaseError, IntegrityError, transaction
from rest_framework.views import APIView
from rest_framework.response import Response
from rest_framework.pagination import PageNumberPagination
from rest_framework import status
from rest_framework.permissions import IsAdminUser
from rest_framework.throttling import ScopedRateThrottle
from django.conf import settings
from .models import EvaluationOutbox, Question, MockTest, MockTestSection, UserResponse, UserMockTestSession, SubQuestion,Section,SubSection,SingleResponse
from .serializers import (
    AnswerIntegrityTestSerializer,
    MockTestListSerializer,
    QuestionSerializer,
    SessionQuestionSerializer,
    SingleQuestionSerializer,
    SingleResponseSerializer,
    UserMockTestSession,
    UserResponseSerializer,
)
from .services.transcription import transcribe_and_analyse
from django.shortcuts import get_object_or_404
from rest_framework.exceptions import NotFound
from .services.pdf_service import generate_session_pdf
from .services.evaluation_status import (
    build_session_evaluation_status,
    can_download_session_pdf,
)
from .services.evaluation_input import (
    question_requires_audio,
    response_input_issue,
)
from .services.evaluation_queue import (
    EvaluationQueueUnavailable,
    dispatch_prepared_evaluation,
    prepare_response_evaluation,
)
from .services.session_finalization import (
    complete_session_submission,
    create_session_manifest,
    mark_section_timed_out,
    mark_session_question_answered,
    mark_session_question_skipped,
    next_pending_session_question,
    resolve_section_timer_expiry,
    session_question_ids,
)
from .services.evaluation_jobs import newest_job
from .services.single_practice import build_single_practice_status
from .services.answer_integrity import inspect_answer_integrity
from .services.answer_integrity import SUPPORTED_ANSWER_TYPES
from django.http import FileResponse


logger = logging.getLogger(__name__)


class AnswerIntegrityTestAPIView(APIView):
    permission_classes = [IsAdminUser]

    def get(self, request):
        return Response(
            {
                "supported_answer_types": SUPPORTED_ANSWER_TYPES,
                "request": {
                    "method": "POST",
                    "content_type": "application/json",
                    "required_fields": ["answer_type", "text"],
                },
                "scope_note": (
                    "This diagnostic runs deterministic text-integrity gates "
                    "without calling AI or saving a response."
                ),
            }
        )

    def post(self, request):
        serializer = AnswerIntegrityTestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        result = inspect_answer_integrity(
            serializer.validated_data["text"],
            serializer.validated_data["answer_type"],
        )
        return Response(result, status=status.HTTP_200_OK)


def required_audio_error(question, audio_file, request):
    if not question_requires_audio(question):
        return None
    if audio_file and audio_file.size > 0:
        return None

    logger.warning(
        "Rejected audio response without a usable upload: question_id=%s "
        "subsection=%s content_type=%s file_fields=%s audio_size=%s",
        question.id,
        question.subsection.name,
        request.content_type,
        sorted(request.FILES.keys()),
        getattr(audio_file, "size", None),
    )
    return "A non-empty answer_audio file is required for this audio question."


# Browsers label MediaRecorder output as audio/* or, on some platforms,
# video/webm or video/mp4; FormData sends untyped blobs as octet-stream.
ALLOWED_AUDIO_CONTENT_TYPES = frozenset({
    "video/webm",
    "video/mp4",
    "video/ogg",
    "application/octet-stream",
})

# Why the exam client could not produce a recording; logged with the skip.
SKIP_REASONS = frozenset({"no_recording", "empty_recording", "recording_timeout"})


def audio_upload_error(audio_file):
    if not audio_file:
        return None
    content_type = (audio_file.content_type or "").lower()
    if not (
        content_type.startswith("audio/")
        or content_type in ALLOWED_AUDIO_CONTENT_TYPES
    ):
        return Response(
            {
                "error": f"answer_audio must be an audio recording, not {content_type or 'an untyped file'}.",
                "code": "audio_upload_invalid_type",
                "retryable": False,
            },
            status=status.HTTP_400_BAD_REQUEST,
        )
    maximum = settings.AUDIO_UPLOAD_MAX_BYTES
    if audio_file.size > maximum:
        return Response(
            {
                "error": f"answer_audio is larger than the {maximum // (1024 * 1024)} MB limit.",
                "code": "audio_upload_too_large",
                "retryable": False,
            },
            status=status.HTTP_400_BAD_REQUEST,
        )
    return None


def normalize_answer_data(answer):
    if not isinstance(answer, str):
        return answer

    try:
        return json.loads(answer)
    except (TypeError, ValueError):
        return answer


def normalize_question_lookup(question_id=None, question_name=None):
    if question_id:
        try:
            return int(question_id), None, None
        except (TypeError, ValueError):
            return None, None, "invalid_id"

    if question_name:
        return None, question_name, None

    return None, None, "missing"


def get_session_question(session, question_id=None, question_name=None):
    question_id, question_name, lookup_error = normalize_question_lookup(
        question_id=question_id,
        question_name=question_name,
    )
    if lookup_error:
        return None, lookup_error

    questions = Question.objects.filter(mock_test_section__mock_test=session.mock_test)
    if session.manifest_version:
        questions = questions.filter(
            id__in=session.question_manifest.values("question_id_snapshot")
        )

    if question_id:
        questions = questions.filter(id=question_id)
    else:
        questions = questions.filter(name=question_name)

    count = questions.count()

    if count == 0:
        return None, "not_found"
    if count > 1:
        return None, "duplicate"

    return questions.select_related("subsection").first(), None


def get_single_question(question_id=None, question_name=None):
    question_id, question_name, lookup_error = normalize_question_lookup(
        question_id=question_id,
        question_name=question_name,
    )
    if lookup_error:
        return None, lookup_error

    if question_id:
        questions = Question.objects.filter(id=question_id)
    else:
        questions = Question.objects.filter(name=question_name)

    count = questions.count()

    if count == 0:
        return None, "not_found"
    if count > 1:
        return None, "duplicate"

    return questions.select_related("subsection").first(), None


def is_final_mock_test_question(question, mock_test):
    final_question_id = (
        Question.objects
        .filter(mock_test_section__mock_test=mock_test)
        .order_by(
            "-mock_test_section__order",
            "-subsection__order",
            "-id",
        )
        .values_list("id", flat=True)
        .first()
    )
    return final_question_id == question.id


class SessionPDFView(APIView):
    # The report includes the answer key, so only staff (logged in through
    # Django admin) may download it; students only ever hold the session id.
    permission_classes = [IsAdminUser]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "session_pdf"

    def get(self, request, session_id):
        session = get_object_or_404(UserMockTestSession, session_id=session_id)

        if not can_download_session_pdf(session):
            return Response(
                {
                    "error": "The final PDF is unavailable until all submitted responses are evaluated.",
                    "code": "evaluation_incomplete",
                },
                status=status.HTTP_409_CONFLICT,
            )

        return FileResponse(
            BytesIO(generate_session_pdf(session)),
            as_attachment=True,
            filename=f"session_{session.id}.pdf"
        )


class SessionEvaluationStatusAPIView(APIView):
    def get(self, request):
        session_id = request.query_params.get("session_id")
        include_responses = (
            request.query_params.get("include_responses", "false").lower() == "true"
        )

        if not session_id:
            return Response(
                {"error": "session_id is required"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            session = UserMockTestSession.objects.select_related("mock_test").get(
                session_id=session_id,
            )
        except UserMockTestSession.DoesNotExist:
            return Response(
                {"error": "Invalid session_id"},
                status=status.HTTP_404_NOT_FOUND,
            )

        return Response(
            build_session_evaluation_status(
                session,
                include_responses=include_responses,
            ),
            status=status.HTTP_200_OK,
        )


class CompleteMockTestSessionAPIView(APIView):
    def post(self, request):
        session_id = request.data.get("session_id")
        if not session_id:
            return Response(
                {"error": "session_id is required"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            with transaction.atomic():
                session = UserMockTestSession.objects.select_for_update().get(
                    session_id=session_id,
                )
                changed = session.mark_completed()
        except UserMockTestSession.DoesNotExist:
            return Response(
                {"error": "Invalid session_id"},
                status=status.HTTP_404_NOT_FOUND,
            )

        return Response(
            {
                "session_id": session.session_id,
                "is_completed": session.is_completed,
                "completed_at": session.completed_at,
                "already_completed": not changed,
            },
            status=status.HTTP_200_OK,
        )


class SubSectionQuestionListAPIView(APIView):
    def get(self, request, subsection_name):
        subsection_name = self.kwargs.get("subsection_name")

        if not SubSection.objects.filter(name=subsection_name).exists():
            raise NotFound("Invalid subsection name")

        questions = list(
            Question.objects
            .filter(
                subsection__name=subsection_name,
                mock_test_section__mock_test__is_active=True,
            )
            .select_related(
                'mock_test_section',
                'mock_test_section__section',
                'mock_test_section__mock_test',
                'subsection'
            )
            .prefetch_related(
                'options',
                'sub_questions__options'
            )
            .order_by(
                'mock_test_section__mock_test__title',
                'mock_test_section__mock_test_id',
                'mock_test_section__order',
                'subsection__order',
                'id'
            )
        )
        serialized = SingleQuestionSerializer(
            questions,
            many=True,
            context={"request": request},
        ).data

        grouped = {}
        for question, payload in zip(questions, serialized):
            mock_test = question.mock_test_section.mock_test
            key = str(mock_test.pk)
            if key not in grouped:
                grouped[key] = {
                    "id": key,
                    "title": mock_test.title,
                    "question_count": 0,
                    "questions": [],
                }
            grouped[key]["questions"].append(payload)
            grouped[key]["question_count"] += 1

        return Response(
            {
                "subsection": subsection_name,
                "mock_test_count": len(grouped),
                "question_count": len(questions),
                "mock_tests": list(grouped.values()),
            }
        )

class SingleAPIView(APIView):
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "single_practice"

    def post(self, request):
        question_id = request.data.get('question_id')
        question_name = request.data.get('question_name')
        name = request.data.get('name')
        answer = normalize_answer_data(request.data.get('answer'))
        audio_file = request.FILES.get('answer_audio')

        question, question_error = get_single_question(
            question_id=question_id,
            question_name=question_name,
        )

        if question_error == "not_found":
            return Response({"error": "Invalid question"}, status=status.HTTP_404_NOT_FOUND)
        if question_error == "invalid_id":
            return Response({"error": "question_id must be a valid integer"}, status=status.HTTP_400_BAD_REQUEST)
        if question_error == "missing":
            return Response({"error": "question_id or question_name is required"}, status=status.HTTP_400_BAD_REQUEST)
        if question_error == "duplicate":
            return Response(
                {"error": "Duplicate question_name. Use question_id."},
                status=status.HTTP_409_CONFLICT,
            )

        invalid_audio = audio_upload_error(audio_file)
        if invalid_audio:
            return invalid_audio

        audio_error = required_audio_error(question, audio_file, request)
        if audio_error:
            return Response(
                {
                    "error": audio_error,
                    "code": "audio_upload_required",
                    "retryable": True,
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

                    
        with transaction.atomic():
            user_answer = SingleResponse.objects.create(
                name=name,
                question=question,
                scoring_mode=question.mock_test_section.mock_test.scoring_mode,
                answer_data=answer,
                answer_audio=audio_file,
                transcribed_audio_data=None,
            )
            evaluation_job, outbox_event = prepare_response_evaluation(user_answer)
        
        queue_failed = False
        try:
            dispatch_prepared_evaluation(
                user_answer,
                evaluation_job,
                outbox_event,
            )
        except EvaluationQueueUnavailable:
            queue_failed = True

        serializer = SingleResponseSerializer(user_answer)
        data = serializer.data
        data["evaluation"] = {
            "queued": not queue_failed,
            "status": user_answer.evaluation_status,
            "stage": user_answer.evaluation_stage or "queued",
            "tracking_id": str(outbox_event.event_id),
            "message": (
                "Answer saved. Evaluation dispatch is delayed and will retry automatically."
                if queue_failed
                else "Evaluation queued. Poll evaluation status for results."
            ),
            "retryable": queue_failed,
        }
        return Response(data, status=status.HTTP_201_CREATED)


class SingleResponseStatusAPIView(APIView):
    def get(self, request, tracking_id):
        try:
            event = EvaluationOutbox.objects.select_related("job").get(
                event_id=tracking_id,
                job__response_type="single",
            )
            # Sending a recording again after transcription starts a new job.
            # Read the job first: marking saves the answer before it closes the job,
            # so "completed" always comes with the score.
            job = newest_job("single", event.job.response_id)
            response = SingleResponse.objects.select_related(
                "question__subsection",
                "question__mock_test_section__mock_test",
            ).get(pk=event.job.response_id)
        except (EvaluationOutbox.DoesNotExist, SingleResponse.DoesNotExist):
            raise NotFound("Single-question evaluation not found")

        return Response(build_single_practice_status(response, job))

###starts here

class MockTestListAPIView(APIView):

    def get(self, request):
        try:
            # Fetch active mock tests
            mocktests = MockTest.objects.filter(is_active=True).order_by('-created_at')

            # Handle empty list
            if not mocktests.exists():
                return Response(
                    {
                        "message": "No mock tests found",
                        "data": []
                    },
                    status=status.HTTP_200_OK
                )

            serializer = MockTestListSerializer(mocktests, many=True)

            return Response(
                {
                    "message": "Mock tests fetched successfully",
                    "data": serializer.data
                },
                status=status.HTTP_200_OK
            )

        except DatabaseError:
            return Response(
                {
                    "error": "Database error occurred while fetching mock tests"
                },
                status=status.HTTP_500_INTERNAL_SERVER_ERROR
            )

        except Exception as e:
            return Response(
                {
                    "error": f"Unexpected error: {str(e)}"
                },
                status=status.HTTP_500_INTERNAL_SERVER_ERROR
            )


class StartMockTestAPIView(APIView):
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "session_start"

    def post(self, request):
        name = request.data.get("name")
        mocktest_id = request.data.get("mocktest_id")

        if not name or not mocktest_id:
            return Response({"error": "Name and mocktest_id are required."}, status=status.HTTP_400_BAD_REQUEST)

        try:
            mocktest = MockTest.objects.get(pk=mocktest_id, is_active=True)
        except MockTest.DoesNotExist:
            return Response(
                {"error": "Active mock test not found."},
                status=status.HTTP_404_NOT_FOUND,
            )

        try:
            with transaction.atomic():
                session = UserMockTestSession.objects.create(
                    name=name,
                    session_id=str(uuid.uuid4()),
                    mock_test=mocktest,
                    scoring_mode=mocktest.scoring_mode,
                )
                total_questions = create_session_manifest(session.pk)
        except ValueError as exc:
            return Response(
                {"error": str(exc), "code": "empty_mock_test"},
                status=status.HTTP_409_CONFLICT,
            )

        return Response({
            "session_id": session.session_id,
            "mocktest_title": mocktest.title,
            "total_questions": total_questions,
        }, status=status.HTTP_201_CREATED)


class SingleQuestionPagination(PageNumberPagination):
    page_size = 1
    page_query_param = 'page'


class GetQuestionAPIView(APIView):
    def get(self, request):
        session_id = request.query_params.get('session_id')
        if not session_id:
            return Response(
                {"error": "session_id is required"},
                status=status.HTTP_400_BAD_REQUEST
            )

        try:
            session = UserMockTestSession.objects.select_related('mock_test').get(
                session_id=session_id
            )
        except UserMockTestSession.DoesNotExist:
            return Response(
                {"error": "Invalid session_id"},
                status=status.HTTP_404_NOT_FOUND
            )

        if session.manifest_version:
            questions = session.question_manifest.order_by("order")
            serializer_class = SessionQuestionSerializer
        else:
            question_ids = session_question_ids(session)
            questions = (
                Question.objects.filter(
                    mock_test_section__mock_test=session.mock_test,
                    id__in=question_ids,
                )
                .select_related(
                    'mock_test_section',
                    'mock_test_section__section',
                    'subsection'
                )
                .prefetch_related(
                    'options',
                    'sub_questions__options'
                )
                .order_by(
                    'mock_test_section__order',
                    'subsection__order',
                    'id'
                )
            )
            serializer_class = SingleQuestionSerializer

        paginator = SingleQuestionPagination()
        paginated_qs = paginator.paginate_queryset(questions, request)

        serializer = serializer_class(
            paginated_qs,
            many=True,
            context={
                'request': request,
                'session': session
            }
        )

        return paginator.get_paginated_response(serializer.data)


class UserResponseAPIView(APIView):
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "answer_submit"

    def post(self, request):
        session_id = request.data.get('session_id')
        question_id = request.data.get('question_id')
        question_name = request.data.get('question_name')
        answer = normalize_answer_data(request.data.get('answer'))
        audio_file = request.FILES.get('answer_audio')

        if not session_id:
            return Response({"error": "session_id is required"}, status=status.HTTP_400_BAD_REQUEST)

        try:
            session = UserMockTestSession.objects.get(session_id=session_id)
            mock_test = session.mock_test

        except UserMockTestSession.DoesNotExist:
            return Response({"error": "Invalid session_id"}, status=status.HTTP_404_NOT_FOUND)

        question, question_error = get_session_question(
            session,
            question_id=question_id,
            question_name=question_name,
        )

        if question_error == "not_found":
            return Response({"error": "Invalid question"}, status=status.HTTP_404_NOT_FOUND)
        if question_error == "invalid_id":
            return Response({"error": "question_id must be a valid integer"}, status=status.HTTP_400_BAD_REQUEST)
        if question_error == "missing":
            return Response({"error": "question_id or question_name is required"}, status=status.HTTP_400_BAD_REQUEST)
        if question_error == "duplicate":
            return Response(
                {"error": "Duplicate question_name in this mock test. Use unique question names."},
                status=status.HTTP_409_CONFLICT,
            )

        invalid_audio = audio_upload_error(audio_file)
        if invalid_audio:
            return invalid_audio

        # A finished speaking question cannot record again, so the exam client
        # resolves one that ended without a recording as skipped (0 marks).
        if str(request.data.get('skipped', 'false')).lower() == 'true' and not audio_file:
            return self._skip_unrecorded_question(
                session,
                question,
                mock_test,
                request.data.get('skip_reason'),
            )

        audio_error = required_audio_error(question, audio_file, request)
        if audio_error:
            return Response(
                {
                    "error": audio_error,
                    "code": "audio_upload_required",
                    "retryable": True,
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        recovered_submission = False
        try:
            with transaction.atomic():
                session = UserMockTestSession.objects.select_for_update().get(
                    pk=session.pk,
                )
                existing_response = (
                    UserResponse.objects
                    .select_related("question__subsection")
                    .filter(
                        user_session=session,
                        question=question,
                    )
                    .first()
                )
                if existing_response:
                    input_issue = response_input_issue(existing_response)
                    if input_issue and audio_file:
                        user_answer = self._restore_missing_audio_response(
                            existing_response,
                            answer,
                            audio_file,
                        )
                        recovered_submission = True
                    else:
                        return self._duplicate_response(existing_response)
                else:
                    user_answer = UserResponse.objects.create(
                        user_session=session,
                        question=question,
                        mock_test=mock_test,
                        answer_data=answer,
                        answer_audio=audio_file,
                        transcribed_audio_data=None,
                    )
                if session.manifest_version:
                    mark_session_question_answered(
                        session.pk,
                        question.pk,
                        user_answer.pk,
                    )
                elif is_final_mock_test_question(question, mock_test):
                    session.mark_completed()
                evaluation_job, outbox_event = prepare_response_evaluation(user_answer)
        except IntegrityError:
            existing_response = UserResponse.objects.filter(
                user_session=session,
                question=question,
            ).first()
            if existing_response:
                return self._duplicate_response(existing_response)
            raise
        
        queue_failed = False
        try:
            dispatch_prepared_evaluation(
                user_answer,
                evaluation_job,
                outbox_event,
            )
        except EvaluationQueueUnavailable:
            queue_failed = True

        serializer = UserResponseSerializer(user_answer)
        data = serializer.data
        data["evaluation"] = {
            "queued": not queue_failed,
            "status": user_answer.evaluation_status,
            "stage": user_answer.evaluation_stage or "queued",
            "message": (
                "Answer saved. Evaluation dispatch is delayed and will retry automatically."
                if queue_failed
                else (
                    "Replacement audio saved and evaluation queued."
                    if recovered_submission
                    else "Evaluation queued. Poll session evaluation status for results."
                )
            ),
            "retryable": queue_failed,
        }
        data["recovered_submission"] = recovered_submission
        data["session"] = {
            "is_completed": session.is_completed,
            "completed_at": session.completed_at,
        }
        response_status = (
            status.HTTP_200_OK
            if recovered_submission
            else status.HTTP_201_CREATED
        )
        return Response(data, status=response_status)

    def _skip_unrecorded_question(self, session, question, mock_test, reason):
        if not question_requires_audio(question):
            return Response(
                {
                    "error": "Only speaking questions can be skipped without a recording.",
                    "code": "skip_not_supported",
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        with transaction.atomic():
            session = UserMockTestSession.objects.select_for_update().get(
                pk=session.pk,
            )
            existing_response = UserResponse.objects.filter(
                user_session=session,
                question=question,
            ).first()
            if existing_response:
                return self._duplicate_response(existing_response)
            if session.manifest_version:
                mark_session_question_skipped(session.pk, question.pk)
            elif is_final_mock_test_question(question, mock_test):
                session.mark_completed()

        session.refresh_from_db()
        logger.warning(
            "Skipped audio question without a recording: session_id=%s "
            "question_id=%s subsection=%s reason=%s",
            session.session_id,
            question.id,
            question.subsection.name,
            reason if isinstance(reason, str) and reason in SKIP_REASONS else "unspecified",
        )
        return Response(
            {
                "skipped": True,
                "question_id": question.id,
                "session": {
                    "is_completed": session.is_completed,
                    "completed_at": session.completed_at,
                },
            },
            status=status.HTTP_200_OK,
        )

    @staticmethod
    def _restore_missing_audio_response(response, answer, audio_file):
        response.answer_data = answer
        response.answer_audio = audio_file
        response.transcribed_audio_data = None
        response.speaking_score_awarded = 0
        response.writing_score_awarded = 0
        response.reading_score_awarded = 0
        response.listening_score_awarded = 0
        response.evaluated = False
        response.evaluation_result = {}
        response.evaluation_status = "pending"
        response.evaluation_stage = ""
        response.evaluation_error = ""
        response.save(
            update_fields=[
                "answer_data",
                "answer_audio",
                "transcribed_audio_data",
                "speaking_score_awarded",
                "writing_score_awarded",
                "reading_score_awarded",
                "listening_score_awarded",
                "evaluated",
                "evaluation_result",
                "evaluation_status",
                "evaluation_stage",
                "evaluation_error",
            ]
        )
        return response

    @staticmethod
    def _duplicate_response(existing_response):
        return Response(
            {
                "error": "Response already submitted for this session and question.",
                "response_id": existing_response.id,
                "evaluation_status": existing_response.evaluation_status,
            },
            status=status.HTTP_409_CONFLICT,
        )
    
class APIListingQuestions(APIView):
    """
    Fetch questions one by one with pagination,
    supports:
    - normal flow across sections
    - timer-based section skipping
    - empty section handling
    """

    def get(self, request):

        session_id = request.query_params.get('session_id')
        skip_section = request.headers.get('timer-exceeded', 'false').lower() == 'true'

        if not session_id:
            return Response({"error": "session_id is required"}, status=400)

        try:
            session = UserMockTestSession.objects.select_related(
                'mock_test', 'current_mocktest_section'
            ).get(session_id=session_id)
        except UserMockTestSession.DoesNotExist:
            return Response({"error": "Invalid session_id"}, status=404)

        sections = MockTestSection.objects.filter(
            mock_test=session.mock_test
        ).order_by('order')

        current_section = session.current_mocktest_section

        # ✅ INITIAL SETUP
        if not current_section:
            current_section = sections.first()
            session.current_mocktest_section = current_section
            session.save(update_fields=['current_mocktest_section'])

        # Manifest sessions: position comes from the manifest, so a timer expiry always
        # moves forward and never serves an answered question again.
        if session.manifest_version and (skip_section or 'page' not in request.GET):
            return self._manifest_start_position(request, session, skip_section)

        # ✅ TIMER SKIP (STRICT — overrides page) — legacy sessions without a manifest
        if skip_section:
            request._request.GET = request.GET.copy()
            request._request.GET.pop('page', None)

            if current_section:
                mark_section_timed_out(session.pk, current_section.pk)

            next_section = sections.filter(order__gt=current_section.order).first()

            if not next_section:
                complete_session_submission(session.pk)
                session.refresh_from_db()
                return Response(
                    {
                        "message": "All sections submitted; evaluation is in progress",
                        "is_completed": session.is_completed,
                        "completed_at": session.completed_at,
                    },
                    status=200,
                )

            current_section = next_section
            session.current_mocktest_section = current_section
            session.save(update_fields=['current_mocktest_section'])

        # ✅ GLOBAL QUERYSET (continuous flow)
        if session.manifest_version:
            questions = session.question_manifest.order_by("order")
            serializer_class = SessionQuestionSerializer
        else:
            question_ids = session_question_ids(session)
            questions = Question.objects.filter(
                mock_test_section__mock_test=session.mock_test,
                id__in=question_ids,
            ).select_related(
                'subsection',
                'subsection__section',
                'mock_test_section'
            ).prefetch_related(
                'options',
                'sub_questions__options'
            ).order_by(
                'mock_test_section__order',
                'subsection__order',
                'id'
            )
            serializer_class = SingleQuestionSerializer

        paginator = SingleQuestionPagination()

        # ✅ FORCE START POSITION (skip OR first load)
        if skip_section or 'page' not in request.GET:

            if session.manifest_version:
                first_q = questions.filter(
                    mock_test_section_id_snapshot=current_section.pk,
                ).first()
            else:
                first_q = Question.objects.filter(
                    mock_test_section=current_section
                ).order_by('subsection__order', 'id').first()

            # 🔥 HANDLE EMPTY SECTIONS
            while not first_q:
                next_section = sections.filter(order__gt=current_section.order).first()

                if not next_section:
                    complete_session_submission(session.pk)
                    session.refresh_from_db()
                    return Response(
                        {
                            "message": "All sections submitted; evaluation is in progress",
                            "is_completed": session.is_completed,
                            "completed_at": session.completed_at,
                        },
                        status=200,
                    )

                current_section = next_section
                session.current_mocktest_section = current_section
                session.save(update_fields=['current_mocktest_section'])

                if session.manifest_version:
                    first_q = questions.filter(
                        mock_test_section_id_snapshot=current_section.pk,
                    ).first()
                else:
                    first_q = Question.objects.filter(
                        mock_test_section=current_section
                    ).order_by('subsection__order', 'id').first()

            # ✅ FIND PAGE INDEX
            id_field = (
                "question_id_snapshot" if session.manifest_version else "id"
            )
            all_ids = list(questions.values_list(id_field, flat=True))
            first_question_id = (
                first_q.question_id_snapshot
                if session.manifest_version
                else first_q.id
            )

            if first_question_id in all_ids:
                start_index = all_ids.index(first_question_id)

                page_size = paginator.page_size or 1
                page_number = (start_index // page_size) + 1

                request._request.GET = request.GET.copy()
                request._request.GET['page'] = str(page_number)

        # ✅ PAGINATE
        paginated_qs = paginator.paginate_queryset(questions, request)

        if not paginated_qs:
            complete_session_submission(session.pk)
            session.refresh_from_db()
            return Response(
                {
                    "message": "All sections submitted; evaluation is in progress",
                    "is_completed": session.is_completed,
                    "completed_at": session.completed_at,
                },
                status=200,
            )

        serializer = serializer_class(
            paginated_qs,
            many=True,
            context={'request': request, 'session': session},
        )

        response = paginator.get_paginated_response(serializer.data)

        # ✅ SYNC SECTION DURING NORMAL FLOW
        current_question = paginated_qs[0] if paginated_qs else None

        if current_question:
            question_section = (
                MockTestSection.objects.filter(
                    pk=current_question.mock_test_section_id_snapshot,
                ).first()
                if session.manifest_version
                else current_question.mock_test_section
            )

            if question_section and session.current_mocktest_section_id != question_section.id:
                session.current_mocktest_section = question_section
                session.save(update_fields=['current_mocktest_section'])

        return response

    @staticmethod
    def _submission_completed_response(session):
        complete_session_submission(session.pk)
        session.refresh_from_db()
        return Response(
            {
                "message": "All sections submitted; evaluation is in progress",
                "is_completed": session.is_completed,
                "completed_at": session.completed_at,
            },
            status=200,
        )

    def _manifest_start_position(self, request, session, skip_section):
        if skip_section:
            target = resolve_section_timer_expiry(session.pk)
            session.refresh_from_db()
        else:
            target = next_pending_session_question(session)

        if target is None:
            return self._submission_completed_response(session)

        questions = session.question_manifest.order_by("order")
        page_number = questions.filter(order__lt=target.order).count() + 1
        request._request.GET = request.GET.copy()
        request._request.GET['page'] = str(page_number)

        paginator = SingleQuestionPagination()
        paginated_qs = paginator.paginate_queryset(questions, request)
        serializer = SessionQuestionSerializer(
            paginated_qs,
            many=True,
            context={'request': request, 'session': session},
        )
        response = paginator.get_paginated_response(serializer.data)

        target_section = MockTestSection.objects.filter(
            pk=target.mock_test_section_id_snapshot,
        ).first()
        if target_section and session.current_mocktest_section_id != target_section.id:
            session.current_mocktest_section = target_section
            session.save(update_fields=['current_mocktest_section'])
        return response
