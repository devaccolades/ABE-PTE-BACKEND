from billiard.exceptions import SoftTimeLimitExceeded
from openai import (
    APIConnectionError,
    APIStatusError,
    APITimeoutError,
    AuthenticationError,
    OpenAIError,
    RateLimitError,
)


CREDITS_EXHAUSTED_ERROR = "OpenAI API credits exhausted"
RATE_LIMIT_ERROR = "OpenAI API rate limit exceeded"
# OpenAI answers an empty account with HTTP 429 like a rate limit, but only more
# credits fix it, so it is reported separately and is not retried.
CREDITS_EXHAUSTED_CODES = frozenset({"insufficient_quota", "credit_balance_exhausted"})
SERVICE_UNAVAILABLE_CODE = "service_unavailable"


class ServiceUnavailableError(RuntimeError):
    """The AI service could not take the request; the answer itself may be fine."""

    def __init__(self, message, *, reason):
        super().__init__(message)
        self.reason = reason


def is_credits_exhausted(error):
    if not isinstance(error, RateLimitError):
        return False
    body = error.body if isinstance(error.body, dict) else {}
    details = body.get("error", body) if isinstance(body.get("error", body), dict) else {}
    codes = {getattr(error, "code", None), details.get("code"), details.get("type")}
    return bool(codes & CREDITS_EXHAUSTED_CODES)


def service_unavailable_reason(error):
    """Say why the service was unavailable, or None when it rejected this request."""
    # APITimeoutError is a kind of APIConnectionError, so it is checked first.
    # Celery raises SoftTimeLimitExceeded when slow replies use up a task's time.
    if isinstance(error, (APITimeoutError, SoftTimeLimitExceeded)):
        return "timeout"
    if isinstance(error, APIConnectionError):
        return "connection"
    if isinstance(error, RateLimitError):
        return "credits" if is_credits_exhausted(error) else "rate_limited"
    if isinstance(error, APIStatusError):
        if error.status_code == 408:
            return "timeout"
        if error.status_code in (401, 403):
            return "auth"
        if error.status_code >= 500:
            return "server_error"
    return None


def service_failure_fields(result):
    """Copy the outage details of a failed result, or nothing when there was no outage."""
    if result.get("code") != SERVICE_UNAVAILABLE_CODE:
        return {}
    return {"code": SERVICE_UNAVAILABLE_CODE, "service_reason": result.get("service_reason")}


def format_openai_error(error):
    if isinstance(error, APITimeoutError):
        return "OpenAI API timeout"
    if is_credits_exhausted(error):
        return CREDITS_EXHAUSTED_ERROR
    if isinstance(error, RateLimitError):
        return RATE_LIMIT_ERROR
    if isinstance(error, AuthenticationError):
        return "OpenAI API authentication failed"
    if isinstance(error, APIConnectionError):
        return "OpenAI API connection error"
    if isinstance(error, APIStatusError):
        return f"OpenAI API status error {error.status_code}"
    if isinstance(error, OpenAIError):
        return "OpenAI API error"
    return error.__class__.__name__
