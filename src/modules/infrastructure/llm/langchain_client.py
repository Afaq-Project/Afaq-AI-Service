import json
import logging
import re
import time
from typing import Any

from langchain_core.messages import HumanMessage, SystemMessage
from pydantic import BaseModel

from .base import StructuredCompletion
from .errors import translate_error
from .exceptions import LLMIncompleteResponseError

logger = logging.getLogger(__name__)

_FENCE_RE = re.compile(r"```(?:json)?\s*(.*?)\s*```", re.DOTALL | re.IGNORECASE)


def _extract_text_content(raw_msg: Any) -> str:
    content = getattr(raw_msg, "content", None)
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict) and isinstance(item.get("text"), str):
                parts.append(item["text"])
        return "\n".join(parts)
    return ""


def _parse_json_output[OutputT: BaseModel](
    text: str, output_type: type[OutputT]
) -> OutputT | None:
    cleaned = (text or "").strip()
    if not cleaned:
        return None
    candidates: list[str] = [cleaned]
    fence_match = _FENCE_RE.search(cleaned)
    if fence_match:
        candidates.insert(0, fence_match.group(1).strip())
    first_brace = cleaned.find("{")
    last_brace = cleaned.rfind("}")
    if first_brace != -1 and last_brace > first_brace:
        candidates.append(cleaned[first_brace : last_brace + 1])

    for candidate in candidates:
        try:
            data = json.loads(candidate)
        except json.JSONDecodeError:
            continue
        if isinstance(data, dict):
            return output_type.model_validate(data)
    return None


class LangChainStructuredClient:
    def __init__(self, model: Any, model_name: str) -> None:
        self._model = model
        self._model_name = model_name

    async def generate[OutputT: BaseModel](
        self, *, system: str, prompt: str, output_type: type[OutputT]
    ) -> StructuredCompletion[OutputT]:
        structured = self._model.with_structured_output(output_type, include_raw=True)
        messages = [SystemMessage(content=system), HumanMessage(content=prompt)]

        started = time.perf_counter()
        try:
            result = await structured.ainvoke(messages)
        except Exception as exc:
            raise translate_error(exc) from exc

        parsed = result.get("parsed")
        raw = result.get("raw")
        parsing_error = result.get("parsing_error")

        # Fallback 1: parse JSON directly from raw text content if tool/structured parsing returned None
        if parsed is None and raw is not None:
            raw_text = _extract_text_content(raw)
            if raw_text:
                try:
                    parsed = _parse_json_output(raw_text, output_type)
                except Exception as exc:
                    parsing_error = exc

        # Fallback 2: explicit JSON-schema prompt via raw model invocation
        # (handles models/schemas with free-form dict[str, Any] fields that native tool-calling drops)
        if parsed is None:
            logger.warning(
                "Structured output returned None for %s (%s); retrying via JSON-schema fallback",
                output_type.__name__,
                parsing_error,
            )
            schema_json = json.dumps(
                output_type.model_json_schema(), ensure_ascii=False
            )
            fallback_system = (
                f"{system}\n\n"
                "CRITICAL OUTPUT FORMAT: Respond with ONLY a single valid JSON object "
                "(no markdown fences, no commentary) conforming strictly to this JSON Schema:\n"
                f"{schema_json}"
            )
            fallback_messages = [
                SystemMessage(content=fallback_system),
                HumanMessage(content=prompt),
            ]
            try:
                raw = await self._model.ainvoke(fallback_messages)
            except Exception as exc:
                raise translate_error(exc) from exc

            raw_text = _extract_text_content(raw)
            try:
                parsed = _parse_json_output(raw_text, output_type)
            except Exception as exc:
                parsing_error = exc

        latency_ms = int((time.perf_counter() - started) * 1000)

        if parsed is None:
            raise LLMIncompleteResponseError(f"no structured output ({parsing_error})")

        usage = getattr(raw, "usage_metadata", None) or {}
        return StructuredCompletion(
            output=parsed,
            model=self._model_name,
            input_tokens=int(usage.get("input_tokens", 0)),
            output_tokens=int(usage.get("output_tokens", 0)),
            latency_ms=latency_ms,
        )

    async def close(self) -> None:
        return None
