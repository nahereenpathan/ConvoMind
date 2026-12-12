"""Google Gemini LLM provider for meeting intelligence, RAG chat and structured JSON output."""

import json
import logging
from typing import Any, Dict, List, Optional

from pydantic import ValidationError

from app.core.config import settings
from app.services import gemini_client
from app.services.gemini_client import GeminiPermanentError, GeminiTransientError
from app.services.intelligence.base import LLMPermanentError, LLMProvider, LLMTransientError
from app.services.intelligence.prompts import SYSTEM_PROMPT, build_transcript_prompt
from app.services.intelligence.schemas import MeetingIntelligenceOutput

logger = logging.getLogger(__name__)

# Bookkeeping fields the application fills in itself, not the model
_METADATA_FIELDS = {"token_usage", "model_used", "provider"}


def _schema_instructions(response_schema: Any) -> str:
    schema = response_schema.model_json_schema()
    for name in _METADATA_FIELDS:
        schema.get("properties", {}).pop(name, None)
    return (
        "Respond ONLY with one JSON object that conforms to this JSON Schema "
        "(no markdown, no commentary):\n" + json.dumps(schema)
    )


class GeminiProvider(LLMProvider):
    """LLM provider backed by the Gemini generateContent API."""

    def __init__(self, model: Optional[str] = None):
        self.default_model = model or settings.GEMINI_MODEL

    async def _generate(self, **kwargs: Any) -> Dict[str, Any]:
        try:
            return await gemini_client.generate_content(**kwargs)
        except GeminiTransientError as exc:
            raise LLMTransientError(str(exc)) from exc
        except GeminiPermanentError as exc:
            raise LLMPermanentError(str(exc)) from exc

    async def _generate_validated(
        self,
        prompt: str,
        response_schema: Any,
        system_prompt: str,
        model_name: Optional[str],
        temperature: Optional[float],
    ) -> Dict[str, Any]:
        result = await self._generate(
            contents=[{"role": "user", "parts": [{"text": f"{prompt}\n\n{_schema_instructions(response_schema)}"}]}],
            system_prompt=system_prompt,
            model=model_name or self.default_model,
            temperature=temperature,
            max_output_tokens=settings.LLM_MAX_TOKENS,
            json_output=True,
        )
        try:
            result["parsed"] = response_schema.model_validate(gemini_client.parse_json_text(result["text"]))
        except (json.JSONDecodeError, ValidationError, ValueError) as exc:
            raise LLMPermanentError(f"Failed to parse and validate Gemini structured output: {exc}") from exc
        return result

    async def generate_meeting_intelligence(
        self,
        transcript_text: str,
        segments: List[Dict[str, Any]],
        system_prompt: Optional[str] = None,
        model_name: Optional[str] = None,
        temperature: Optional[float] = None,
    ) -> MeetingIntelligenceOutput:
        result = await self._generate_validated(
            prompt=build_transcript_prompt(transcript_text, segments),
            response_schema=MeetingIntelligenceOutput,
            system_prompt=system_prompt or SYSTEM_PROMPT,
            model_name=model_name,
            temperature=temperature,
        )
        output: MeetingIntelligenceOutput = result["parsed"]
        output.token_usage = result["token_usage"]
        output.model_used = result["model"]
        output.provider = "gemini"
        return output

    async def generate_chat_response(
        self,
        messages: List[Dict[str, str]],
        system_prompt: Optional[str] = None,
        model_name: Optional[str] = None,
        temperature: Optional[float] = None,
        max_tokens: Optional[int] = None,
    ) -> Dict[str, Any]:
        # Gemini has no system role in contents and calls the assistant "model"
        system_parts = [m["content"] for m in messages if m.get("role") == "system"]
        if system_prompt:
            system_parts.insert(0, system_prompt)
        contents = [
            {
                "role": "model" if m.get("role") == "assistant" else "user",
                "parts": [{"text": m.get("content", "")}],
            }
            for m in messages
            if m.get("role") != "system"
        ]
        result = await self._generate(
            contents=contents,
            system_prompt="\n\n".join(system_parts) or None,
            model=model_name or self.default_model,
            temperature=temperature,
            max_output_tokens=max_tokens,
        )
        return {
            "answer": result["text"],
            "token_usage": result["token_usage"],
            "model_used": result["model"],
            "provider": "gemini",
        }

    async def generate_structured_json(
        self,
        prompt: str,
        response_schema: Any,
        system_prompt: Optional[str] = None,
        model_name: Optional[str] = None,
        temperature: Optional[float] = None,
    ) -> Any:
        result = await self._generate_validated(
            prompt=prompt,
            response_schema=response_schema,
            system_prompt=system_prompt
            or "You are an AI assistant that outputs structured JSON conforming to the requested schema.",
            model_name=model_name,
            temperature=temperature,
        )
        return result["parsed"]
