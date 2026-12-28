# examinor/services/evaluator.py

import json
import re
from django.conf import settings
from openai import OpenAI
from .openai_errors import (
    SERVICE_UNAVAILABLE_CODE,
    format_openai_error,
    is_credits_exhausted,
    service_unavailable_reason,
)


def get_openai_client():
    if not settings.OPENAI_API_KEY:
        return None

    return OpenAI(
        api_key=settings.OPENAI_API_KEY,
        timeout=settings.OPENAI_TIMEOUT_SECONDS,
        max_retries=settings.OPENAI_MAX_RETRIES,
    )


def extract_json(text: str):
    """
    Extract FIRST JSON object from the model output.
    Fallback for provider output containing surrounding text.
    """
    try:
        match = re.search(r"\{.*\}", text, re.DOTALL)
        if match:
            return json.loads(match.group(0))
    except:
        pass
    return None


def evaluate_with_openai(prompt, phash, *, image_data_url=None):
    """
    Original working version, with safety upgrades.
    NO response_format, NO chat API.
    Uses Responses API exactly like before.
    """

    if not settings.OPENAI_API_KEY:
        return {
            "success": False,
            "error": "OPENAI_API_KEY is missing",
            "details": "Set OPENAI_API_KEY in the Django and Celery worker environment.",
            "raw": None,
            "prompt_hash": phash,
        }

    try:
        client = get_openai_client()

        provider_input = prompt
        if image_data_url:
            provider_input = [{
                "role": "user",
                "content": [
                    {"type": "input_text", "text": prompt},
                    {"type": "input_image", "image_url": image_data_url, "detail": "high"},
                ],
            }]
        completion = client.responses.create(
            model=settings.OPENAI_EVALUATION_MODEL,
            input=provider_input,
        )

        # Same as old version: responses.create() → output_text
        raw_output = (completion.output_text or "").strip()

        # Try direct JSON parse (old behavior)
        try:
            parsed = json.loads(raw_output)
        except:
            # Fallback: regex extraction
            parsed = extract_json(raw_output)

        if parsed is None:
            return {
                "success": False,
                "error": "Failed to parse JSON.",
                # A malformed completion is transient; a new request usually succeeds.
                "retryable": True,
                "raw": raw_output,
                "prompt_hash": phash
            }

        return {
            "success": True,
            "data": parsed,
            "raw": raw_output,
            "prompt_hash": phash
        }

    except Exception as e:
        reason = service_unavailable_reason(e)
        outage = {"code": SERVICE_UNAVAILABLE_CODE, "service_reason": reason} if reason else {}
        return {
            "success": False,
            "error": format_openai_error(e),
            **outage,
            # Retrying cannot help until credits are added; staff retry afterwards.
            "retryable": False if is_credits_exhausted(e) else None,
            "details": str(e),
            "raw": None,
            "prompt_hash": phash
        }
