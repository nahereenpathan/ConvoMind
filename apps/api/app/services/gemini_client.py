"""Minimal async client for the Google Gemini REST API (generateContent, embeddings, Files API)."""

import asyncio
import json
import logging
import os
import re
from typing import Any, Dict, List, Optional

import httpx

from app.core.config import settings

logger = logging.getLogger(__name__)

API_ROOT = "https://generativelanguage.googleapis.com"
TRANSIENT_STATUS = {408, 429, 500, 502, 503, 504}


class GeminiError(Exception):
    """Base error raised by the Gemini client."""


class GeminiTransientError(GeminiError):
    """Rate limit, timeout or server error: safe to retry."""


class GeminiPermanentError(GeminiError):
    """Bad request, auth failure or unusable response: do not retry."""


def _api_key() -> str:
    key = (settings.GEMINI_API_KEY or "").strip()
    if not key:
        raise GeminiPermanentError("GEMINI_API_KEY is not configured in environment.")
    return key


def _raise_for_status(resp: httpx.Response) -> None:
    if resp.status_code < 300:
        return
    message = f"Gemini API error ({resp.status_code}): {resp.text[:300]}"
    if resp.status_code in TRANSIENT_STATUS:
        raise GeminiTransientError(message)
    raise GeminiPermanentError(message)


async def _post(url: str, payload: Dict[str, Any], timeout: float) -> Dict[str, Any]:
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            resp = await client.post(url, json=payload, headers={"x-goog-api-key": _api_key()})
    except (httpx.TimeoutException, httpx.NetworkError) as exc:
        raise GeminiTransientError(f"Gemini API network error: {exc}") from exc
    _raise_for_status(resp)
    return resp.json()


def _response_text(data: Dict[str, Any]) -> str:
    candidates = data.get("candidates") or []
    if not candidates:
        reason = (data.get("promptFeedback") or {}).get("blockReason", "no candidates")
        raise GeminiPermanentError(f"Gemini returned no answer ({reason}).")
    parts = (candidates[0].get("content") or {}).get("parts") or []
    text = "".join(p.get("text", "") for p in parts if not p.get("thought"))
    if not text.strip():
        raise GeminiPermanentError(
            f"Gemini returned an empty answer (finishReason={candidates[0].get('finishReason')})."
        )
    return text


def _usage(data: Dict[str, Any]) -> Dict[str, int]:
    meta = data.get("usageMetadata") or {}
    return {
        "prompt_tokens": int(meta.get("promptTokenCount", 0)),
        "completion_tokens": int(meta.get("candidatesTokenCount", 0)),
        "total_tokens": int(meta.get("totalTokenCount", 0)),
    }


def parse_json_text(text: str) -> Any:
    """Parse model output as JSON, tolerating a surrounding markdown code fence."""
    cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", text.strip())
    return json.loads(cleaned)


async def generate_content(
    contents: List[Dict[str, Any]],
    system_prompt: Optional[str] = None,
    model: Optional[str] = None,
    temperature: Optional[float] = None,
    max_output_tokens: Optional[int] = None,
    json_output: bool = False,
    timeout: Optional[float] = None,
) -> Dict[str, Any]:
    """Call models/{model}:generateContent. Returns {'text', 'token_usage', 'model'}."""
    model_id = model or settings.GEMINI_MODEL
    generation_config: Dict[str, Any] = {
        "temperature": settings.LLM_TEMPERATURE if temperature is None else temperature,
    }
    if max_output_tokens:
        generation_config["maxOutputTokens"] = max_output_tokens
    if json_output:
        generation_config["responseMimeType"] = "application/json"

    payload: Dict[str, Any] = {"contents": contents, "generationConfig": generation_config}
    if system_prompt:
        payload["systemInstruction"] = {"parts": [{"text": system_prompt}]}

    data = await _post(
        f"{API_ROOT}/v1beta/models/{model_id}:generateContent",
        payload,
        timeout or float(settings.LLM_TIMEOUT_SECONDS),
    )
    return {"text": _response_text(data), "token_usage": _usage(data), "model": model_id}


async def embed_texts(
    texts: List[str],
    task_type: str,
    model: Optional[str] = None,
    dimension: Optional[int] = None,
    timeout: float = 60.0,
) -> List[List[float]]:
    """Embed texts with models/{model}:batchEmbedContents."""
    model_id = model or settings.GEMINI_EMBEDDING_MODEL
    requests = []
    for text in texts:
        request: Dict[str, Any] = {
            "model": f"models/{model_id}",
            "content": {"parts": [{"text": text}]},
            "taskType": task_type,
        }
        if dimension:
            request["outputDimensionality"] = dimension
        requests.append(request)

    data = await _post(
        f"{API_ROOT}/v1beta/models/{model_id}:batchEmbedContents",
        {"requests": requests},
        timeout,
    )
    return [item.get("values", []) for item in data.get("embeddings", [])]


async def upload_file(path: str, mime_type: str, timeout: float = 300.0) -> Dict[str, Any]:
    """Upload a file through the Files API and wait until it is ACTIVE. Returns the file resource."""
    size = os.path.getsize(path)
    headers = {"x-goog-api-key": _api_key()}
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            start = await client.post(
                f"{API_ROOT}/upload/v1beta/files",
                headers={
                    **headers,
                    "X-Goog-Upload-Protocol": "resumable",
                    "X-Goog-Upload-Command": "start",
                    "X-Goog-Upload-Header-Content-Length": str(size),
                    "X-Goog-Upload-Header-Content-Type": mime_type,
                },
                json={"file": {"display_name": os.path.basename(path)}},
            )
            _raise_for_status(start)
            upload_url = start.headers.get("x-goog-upload-url")
            if not upload_url:
                raise GeminiPermanentError("Gemini Files API did not return an upload URL.")

            with open(path, "rb") as f:
                body = f.read()
            done = await client.post(
                upload_url,
                headers={
                    "X-Goog-Upload-Offset": "0",
                    "X-Goog-Upload-Command": "upload, finalize",
                },
                content=body,
            )
            _raise_for_status(done)
            file_info = done.json().get("file", {})

            # Audio is processed asynchronously; poll until it can be referenced
            for _ in range(60):
                if file_info.get("state", "ACTIVE") == "ACTIVE":
                    return file_info
                if file_info.get("state") == "FAILED":
                    raise GeminiPermanentError("Gemini could not process the uploaded audio file.")
                await asyncio.sleep(2)
                poll = await client.get(f"{API_ROOT}/v1beta/{file_info['name']}", headers=headers)
                _raise_for_status(poll)
                file_info = poll.json()
    except (httpx.TimeoutException, httpx.NetworkError) as exc:
        raise GeminiTransientError(f"Gemini file upload network error: {exc}") from exc
    raise GeminiTransientError("Timed out waiting for Gemini to process the uploaded audio file.")


async def delete_file(name: str) -> None:
    """Best-effort delete of an uploaded file (they also expire after 48 hours)."""
    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            await client.delete(f"{API_ROOT}/v1beta/{name}", headers={"x-goog-api-key": _api_key()})
    except Exception as exc:  # noqa: BLE001 - cleanup must never fail the task
        logger.warning(f"Could not delete Gemini file {name}: {exc}")
