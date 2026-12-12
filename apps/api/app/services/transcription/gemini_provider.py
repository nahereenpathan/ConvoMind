"""Google Gemini speech-to-text provider returning timestamped transcript segments."""

import base64
import json
import logging
import os
from typing import Any, Dict, List, Optional

from app.core.config import settings
from app.services import gemini_client
from app.services.gemini_client import GeminiPermanentError, GeminiTransientError
from app.services.transcription.base import (
    TranscriptionPermanentError,
    TranscriptionProvider,
    TranscriptionResult,
    TranscriptionTransientError,
    TranscriptSegmentData,
)

logger = logging.getLogger(__name__)

# generateContent requests are capped at 20 MB; larger audio goes through the Files API
_INLINE_LIMIT_BYTES = 14 * 1024 * 1024

_MIME_TYPES = {
    ".wav": "audio/wav",
    ".mp3": "audio/mp3",
    ".m4a": "audio/aac",
    ".aac": "audio/aac",
    ".ogg": "audio/ogg",
    ".flac": "audio/flac",
}

_PROMPT = (
    "Transcribe this meeting recording verbatim. Split it into segments at natural pauses or "
    "sentence boundaries (roughly 5-30 seconds each). Respond ONLY with JSON of the form "
    '{"language": "<ISO 639-1 code>", "duration": <total seconds>, "segments": '
    '[{"start": <seconds>, "end": <seconds>, "text": "<spoken words>"}]}. '
    "Use numbers in seconds for start, end and duration. Do not summarize or translate."
)


class GeminiTranscriptionProvider(TranscriptionProvider):
    """Transcribes audio with a Gemini multimodal model."""

    def __init__(self, model: Optional[str] = None):
        self.model = model or settings.GEMINI_TRANSCRIPTION_MODEL or settings.GEMINI_MODEL

    async def transcribe(
        self,
        audio_path: str,
        options: Optional[Dict[str, Any]] = None,
    ) -> TranscriptionResult:
        if not (settings.GEMINI_API_KEY or "").strip():
            raise TranscriptionPermanentError("GEMINI_API_KEY is not configured.", provider="gemini")
        if not os.path.exists(audio_path):
            raise TranscriptionPermanentError(f"Audio file not found: {audio_path}", provider="gemini")

        language = (options or {}).get("language")
        mime_type = _MIME_TYPES.get(os.path.splitext(audio_path)[1].lower(), "audio/wav")
        prompt = _PROMPT + (f" The spoken language is '{language}'." if language else "")

        uploaded_name: Optional[str] = None
        try:
            if os.path.getsize(audio_path) <= _INLINE_LIMIT_BYTES:
                with open(audio_path, "rb") as f:
                    audio_part = {
                        "inline_data": {"mime_type": mime_type, "data": base64.b64encode(f.read()).decode()}
                    }
            else:
                file_info = await gemini_client.upload_file(audio_path, mime_type)
                uploaded_name = file_info.get("name")
                audio_part = {"file_data": {"mime_type": mime_type, "file_uri": file_info["uri"]}}

            result = await gemini_client.generate_content(
                contents=[{"role": "user", "parts": [{"text": prompt}, audio_part]}],
                model=self.model,
                temperature=0.0,
                json_output=True,
                timeout=600.0,
            )
            data = gemini_client.parse_json_text(result["text"])
        except GeminiTransientError as exc:
            raise TranscriptionTransientError(str(exc), provider="gemini") from exc
        except GeminiPermanentError as exc:
            raise TranscriptionPermanentError(str(exc), provider="gemini") from exc
        except (json.JSONDecodeError, ValueError) as exc:
            raise TranscriptionPermanentError(
                f"Gemini returned a transcript that is not valid JSON: {exc}", provider="gemini"
            ) from exc
        finally:
            if uploaded_name:
                await gemini_client.delete_file(uploaded_name)

        segments: List[TranscriptSegmentData] = []
        for seg in data.get("segments") or []:
            text = str(seg.get("text", "")).strip()
            if not text:
                continue
            start = float(seg.get("start") or 0.0)
            end = max(float(seg.get("end") or start), start)
            segments.append(
                TranscriptSegmentData(
                    sequence_order=len(segments),
                    start_time=round(start, 2),
                    end_time=round(end, 2),
                    text=text,
                )
            )

        full_text = " ".join(s.text for s in segments)
        duration = data.get("duration") or (segments[-1].end_time if segments else None)
        return TranscriptionResult(
            full_text=full_text,
            segments=segments,
            language=data.get("language") or language or "en",
            duration=round(float(duration), 2) if duration else None,
            provider="gemini",
            metadata={
                "provider": "gemini",
                "model": result["model"],
                "segments_count": len(segments),
                "token_usage": result["token_usage"],
            },
        )
