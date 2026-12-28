from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch
import json

import httpx
from billiard.exceptions import SoftTimeLimitExceeded
from django.test import SimpleTestCase, TestCase, override_settings
from openai import (
    APIConnectionError, APIStatusError, APITimeoutError, AuthenticationError, BadRequestError,
    InternalServerError, PermissionDeniedError, RateLimitError,
)

from examinor.services.openai_errors import (
    SERVICE_UNAVAILABLE_CODE, ServiceUnavailableError, service_failure_fields,
    service_unavailable_reason,
)
from examinor.services.orchestrator import run_evaluation_for_subsection
from mocktest.models import Section, SubSection
from mocktest.services.transcription import transcribe_audio


REQUEST = httpx.Request("POST", "https://api.openai.com/v1/test")


def status_error(error_class, status, body=None):
    return error_class("rejected", response=httpx.Response(status, request=REQUEST), body=body)


def no_connection():
    return APIConnectionError(request=REQUEST)


CASES = (
    (APITimeoutError(request=REQUEST), "timeout"),
    (SoftTimeLimitExceeded(), "timeout"),
    (status_error(APIStatusError, 408), "timeout"),
    (no_connection(), "connection"),
    (status_error(RateLimitError, 429, {"code": "insufficient_quota"}), "credits"),
    (status_error(RateLimitError, 429, {"code": "rate_limit_exceeded"}), "rate_limited"),
    (status_error(AuthenticationError, 401), "auth"),
    (status_error(PermissionDeniedError, 403), "auth"),
    (status_error(InternalServerError, 500), "server_error"),
    (status_error(InternalServerError, 503), "server_error"),
    (status_error(BadRequestError, 400), None),
    (ValueError("not from OpenAI"), None),
)


class ServiceUnavailableReasonTests(SimpleTestCase):
    def test_each_outage_has_a_reason(self):
        for error, reason in CASES:
            with self.subTest(error=repr(error), reason=reason):
                self.assertEqual(service_unavailable_reason(error), reason)

    def test_only_an_outage_adds_fields(self):
        self.assertEqual(service_failure_fields({"error": "x", "code": "validation"}), {})
        self.assertEqual(
            service_failure_fields({
                "error": "x", "code": SERVICE_UNAVAILABLE_CODE, "service_reason": "timeout",
            }),
            {"code": "service_unavailable", "service_reason": "timeout"},
        )


@override_settings(OPENAI_WHISPER_API_KEY="fake-test-key", OPENAI_TRANSCRIPTION_MODEL="whisper-1")
@patch("mocktest.services.transcription.OpenAI")
class TranscriptionOutageTests(SimpleTestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = str(Path(directory.name) / "recording.wav")
        Path(self.path).write_bytes(b"RIFF")

    def test_transcription_raises_the_outage(self, client):
        client.return_value.audio.transcriptions.create.side_effect = no_connection()
        with self.assertRaises(ServiceUnavailableError) as caught:
            transcribe_audio(self.path)
        self.assertEqual(caught.exception.reason, "connection")
        # The staff dashboard searches for this text.
        self.assertIn("OpenAI API connection error", str(caught.exception))

    def test_rejected_recording_is_not_an_outage(self, client):
        client.return_value.audio.transcriptions.create.side_effect = status_error(BadRequestError, 400)
        with self.assertRaises(RuntimeError) as caught:
            transcribe_audio(self.path)
        self.assertNotIsInstance(caught.exception, ServiceUnavailableError)
        self.assertIn("OpenAI API status error 400", str(caught.exception))


SOURCE = "Climate change threatens indigenous food supplies and cultural heritage."
ANSWER = "Climate change puts the food supplies and heritage of indigenous people at risk."


def reply(data):
    return SimpleNamespace(output_text=json.dumps(data))


def graded(content=3):
    return reply({
        "scores": {"form": {"score": 1, "max": 1}, "content": {"score": content, "max": 4}},
        "feedback": {"summary": "Feedback.", "errors": []},
    })


@override_settings(OPENAI_API_KEY="fake-test-key", OPENAI_EVALUATION_MODEL="test-model",
                   SOURCE_FIDELITY_ENABLED=True)
@patch("examinor.services.evaluator.OpenAI")
class EvaluationOutageTests(TestCase):
    def setUp(self):
        self.subsection = SubSection.objects.create(
            name="summarize_written_text", section=Section.objects.create(name="Writing"),
            evaluation_type="ai", rubric={"form": {"max": 1}, "content": {"max": 4}},
        )

    def test_outage_reason_reaches_the_task(self, client):
        # A score above its maximum makes the orchestrator ask for a repair.
        for call, replies in (
            ("first marking call", [no_connection()]),
            ("repair call", [graded(content=9), no_connection()]),
            ("source check", [graded(), no_connection()]),
        ):
            with self.subTest(call=call):
                create = client.return_value.responses.create
                create.reset_mock()
                create.side_effect = replies
                result = run_evaluation_for_subsection(self.subsection, SOURCE, {"answer_data": ANSWER})
                self.assertEqual(create.call_count, len(replies))
                self.assertFalse(result["ok"])
                self.assertEqual((result["code"], result["service_reason"]),
                                 ("service_unavailable", "connection"))
                self.assertIn("OpenAI API connection error", result["error"])

    def test_rejected_request_is_not_an_outage(self, client):
        client.return_value.responses.create.side_effect = status_error(BadRequestError, 400)
        result = run_evaluation_for_subsection(self.subsection, SOURCE, {"answer_data": ANSWER})
        self.assertFalse(result["ok"])
        self.assertNotIn("service_reason", result)
        self.assertNotEqual(result.get("code"), "service_unavailable")
