
import numpy as np
import soundfile as sf
from openai import OpenAI
from django.conf import settings

from examinor.services.openai_errors import (
    ServiceUnavailableError,
    format_openai_error,
    service_unavailable_reason,
)
from .audio_analysis import analyse_speech
from .transcription_quality import (
    TranscriptionReliabilityError,
    inspect_transcription_quality,
)




# -----------------------------------------
#  STEP 1: Transcribe audio using Whisper
# -----------------------------------------
def transcribe_audio(audio_file_path: str):
    """
    Returns:
        text (str)
        word_timestamps: [{word,start,end}, ...]
    """
    text, word_timestamps, _segments = _transcribe_audio_with_evidence(
        audio_file_path,
    )
    return text, word_timestamps


def _transcribe_audio_with_evidence(audio_file_path: str):
    if not settings.OPENAI_WHISPER_API_KEY:
        raise RuntimeError(
            "OPENAI_WHISPER_API_KEY is missing. Set it in the Django and Celery worker environment."
        )

    whisper_client = OpenAI(
        api_key=settings.OPENAI_WHISPER_API_KEY,
        timeout=settings.OPENAI_TIMEOUT_SECONDS,
        max_retries=settings.OPENAI_MAX_RETRIES,
    )
    try:
        with open(audio_file_path, "rb") as audio_file:
            response = whisper_client.audio.transcriptions.create(
                model=settings.OPENAI_TRANSCRIPTION_MODEL,
                file=audio_file,
                response_format="verbose_json",
                language="en",
                timestamp_granularities=["word", "segment"]
            )
    except Exception as e:
        message = f"{format_openai_error(e)}: {e}"
        reason = service_unavailable_reason(e)
        if reason:
            raise ServiceUnavailableError(message, reason=reason) from e
        raise RuntimeError(message) from e

    transcription_text = response.text
    word_timestamps = getattr(response, "words", None) or []
    recognition_segments = getattr(response, "segments", None) or []

    return transcription_text, word_timestamps, recognition_segments


# -----------------------------------------
#  STEP 2: FULL PIPELINE = TRANSCRIBE + ANALYSE
# -----------------------------------------
def transcribe_and_analyse(audio_file_path: str):
    """
    Complete workflow:
    - Transcribe audio via Whisper
    - Compute audio duration
    - Run your pronunciation & fluency analysis
    - Return FINAL JSON REPORT
    """

    # 1. Duration of audio-librosa package
    # audio_data, sr = librosa.load(audio_file_path)
    # duration = librosa.get_duration(y=audio_data, sr=sr)

    audio_data, samplerate = sf.read(audio_file_path)
     # If stereo → convert to mono
    if audio_data.ndim > 1:
        audio_data = audio_data.mean(axis=1)

    duration = len(audio_data) / samplerate

    if not audio_data.size or not np.isfinite(audio_data).all():
        raise RuntimeError("The recording is empty or contains invalid audio samples.")
    if float(np.max(np.abs(audio_data))) <= 1e-7:
        raise TranscriptionReliabilityError({
            "transcription_quality": inspect_transcription_quality("", [], silent_audio=True),
        })


    # 2. Transcription
    text, timestamps, recognition_segments = _transcribe_audio_with_evidence(
        audio_file_path,
    )

    # 3. Analysis (your existing function)
    report = analyse_speech(
        transcription_text=text,
        word_timestamps=[
            w if isinstance(w, dict) else {"word": w.word, "start": w.start, "end": w.end}
            for w in timestamps
        ],
        audio_duration=duration,
        recognition_segments=recognition_segments,
    )

    report["transcription_quality"] = inspect_transcription_quality(text, recognition_segments)
    if report["transcription_quality"]["requires_review"]:
        raise TranscriptionReliabilityError(report)

    return report
