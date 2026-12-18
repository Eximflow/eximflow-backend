"""Anthropic Claude adapter (official `anthropic` SDK, pinned in uv.lock).

Verified against anthropic 2.15.0 (API version 2026-10-21):
- Structured output: `messages.create(..., output_config={"format": {"type": "json_schema",
  "schema": ...}})`; `anthropic.transform_schema` adapts a Pydantic schema to what the API accepts.
- Sampling parameters (`temperature`, `top_p`, `top_k`) are rejected on API version 2026-10-21, so
  this adapter never sends them; depth is controlled with `output_config.effort`.
- Prompt caching: `cache_control: {"type": "ephemeral"}` on the system block (stable prefix).
- Usage: `input_tokens` excludes cache reads/writes, reported separately.
- `stop_reason == "refusal"` is a safety decline.
- Tool turns (Purser, ADR 0058): `messages.stream(..., tools=[{name, description, input_schema}],
  tool_choice={"type": "auto" | "none"})`; text via `text_stream`, then `get_final_message()` and
  its `tool_use` blocks (`id`, `name`, `input`). Forced tool choice (`any`/`tool`) is rejected by
  Claude Opus 5.5, so only `auto`/`none` are used. Thinking is always on for Opus 5.5: the final
  message's content blocks are echoed back unchanged (`ProviderBlocksPart`) within the turn.
  TODO(verify): replaying earlier turns as plain text (no thinking blocks) against the
  preserved-thinking history check for accounts created after 2026-08-31.
- Batch mode (AG1.5), verified 2026-12-02 against anthropic 2.15.0 (`resources/messages/
  batches.py`) and https://platform.claude.com/docs/en/build-with-claude/batch-processing:
  `messages.batches.create(requests=[{custom_id, params}])` with the same params as a structured
  call (no `timeout`: that is a client option); `custom_id` must match `^[a-zA-Z0-9_-]{1,64}$`.
  `messages.batches.retrieve(id).processing_status` is `in_progress | canceling | ended`; once
  `ended`, `messages.batches.results(id)` streams one `{custom_id, result}` line per request in any
  order, `result.type` in `succeeded | errored | canceled | expired` (only `succeeded` is billed).
  At most 100,000 requests or 256 MB per batch; results expire 29 days after creation. Batches are
  not covered by zero data retention (29-day retention), so batch tasks are opt-in per task.
"""

from __future__ import annotations

import base64
import time
from collections.abc import AsyncIterator, Sequence
from dataclasses import replace
from typing import Any, cast

import anthropic
from anthropic import AsyncAnthropic
from anthropic.types import Message, MessageParam
from anthropic.types.messages import MessageBatchIndividualResponse
from pydantic import BaseModel

from app.clients.llm import rfq_wire
from app.clients.llm.base import (
    BatchItem,
    BatchItemOutcome,
    BatchItemResult,
    BatchPoll,
    BatchState,
    BatchSubmission,
    BatchSubmissionUnknownError,
    ContentPart,
    ImagePart,
    LLMMessage,
    LLMProviderError,
    LLMRequest,
    LLMUsage,
    ProviderBlocksPart,
    ProviderName,
    ProviderRefusalError,
    ProviderRejectedError,
    ProviderUnavailableError,
    StreamEnd,
    StreamEvent,
    StructuredResponse,
    TextDelta,
    TextPart,
    ToolCallPart,
    ToolResultPart,
    ToolSpec,
    TurnEnd,
    TurnEvent,
    parse_output,
)

# Batch create/retrieve/results are plain HTTP calls; the batch itself runs for up to 24 h.
BATCH_HTTP_TIMEOUT_S = 120.0
# Error types that mean "try again later" rather than "this request is wrong".
_TRANSIENT_ERRORS = frozenset(
    {"api_error", "overloaded_error", "rate_limit_error", "timeout_error"}
)


class AnthropicProvider:
    def __init__(self, client: AsyncAnthropic) -> None:
        self._client = client

    @classmethod
    def from_api_key(cls, api_key: str, *, max_retries: int = 1) -> AnthropicProvider:
        return cls(AsyncAnthropic(api_key=api_key, max_retries=max_retries))

    @property
    def name(self) -> str:
        return ProviderName.ANTHROPIC.value

    def _body(self, request: LLMRequest) -> dict[str, Any]:
        return {
            "model": request.model,
            "max_tokens": request.max_tokens,
            "system": [
                {"type": "text", "text": request.system, "cache_control": {"type": "ephemeral"}}
            ],
            "messages": [_message(m) for m in request.messages],
        }

    def _params(self, request: LLMRequest) -> dict[str, Any]:
        return {**self._body(request), "timeout": request.timeout_s}

    async def complete_structured[T: BaseModel](
        self, request: LLMRequest, output_type: type[T]
    ) -> StructuredResponse[T]:
        compact = request.task == "requirement_extract"
        if compact:
            request = replace(request, system=request.system + rfq_wire.INSTRUCTION)
        wire_type = rfq_wire.CompactRFQ if compact else output_type
        output_config = _output_config(request, anthropic.transform_schema(wire_type))
        started = time.perf_counter()
        try:
            message = await self._client.messages.create(
                **self._params(request), output_config=cast(Any, output_config)
            )
        except anthropic.APIError as exc:
            raise _map_error(exc, request.model) from exc
        latency_ms = _ms(started)
        usage = _usage(message)
        if message.stop_reason == "refusal":
            raise ProviderRefusalError(
                self.name, request.model, "model declined (refusal)", usage, message._request_id
            )
        raw = "".join(b.text for b in message.content if b.type == "text")
        if compact:
            try:
                raw = rfq_wire.expand(raw)
            except ValueError:
                # Invalid wire data must enter the normal validation failure path.
                raw = "{}"
        parsed, error = parse_output(raw, output_type)
        return StructuredResponse(
            model=request.model,
            provider=self.name,
            raw_text=raw,
            parsed=parsed,
            validation_error=error,
            usage=usage,
            latency_ms=latency_ms,
            request_id=message._request_id,
            stop_reason=message.stop_reason,
        )

    async def stream_text(self, request: LLMRequest) -> AsyncIterator[StreamEvent]:
        started = time.perf_counter()
        try:
            async with self._client.messages.stream(**self._params(request)) as stream:
                async for text in stream.text_stream:
                    yield TextDelta(text)
                final = await stream.get_final_message()
                request_id = stream.request_id
        except anthropic.APIError as exc:
            raise _map_error(exc, request.model) from exc
        yield StreamEnd(
            model=request.model,
            provider=self.name,
            usage=_usage(final),
            latency_ms=_ms(started),
            request_id=request_id,
            stop_reason=final.stop_reason,
        )

    async def stream_turn(
        self, request: LLMRequest, tools: Sequence[ToolSpec], *, tools_enabled: bool
    ) -> AsyncIterator[TurnEvent]:
        params = self._params(request)
        params["tools"] = [
            {"name": t.name, "description": t.description, "input_schema": t.input_schema}
            for t in tools
        ]
        params["tool_choice"] = {"type": "auto" if tools_enabled else "none"}
        if request.effort:
            params["output_config"] = {"effort": request.effort}
        started = time.perf_counter()
        try:
            async with self._client.messages.stream(**params) as stream:
                async for text in stream.text_stream:
                    yield TextDelta(text)
                final = await stream.get_final_message()
                request_id = stream.request_id
        except anthropic.APIError as exc:
            raise _map_error(exc, request.model) from exc
        usage = _usage(final)
        if final.stop_reason == "refusal":
            raise ProviderRefusalError(
                self.name, request.model, "model declined (refusal)", usage, request_id
            )
        calls: list[ToolCallPart] = []
        parts: list[ContentPart] = [
            ProviderBlocksPart(
                self.name,
                tuple(
                    cast(dict[str, object], b.model_dump(mode="json", exclude_none=True))
                    for b in final.content
                ),
            )
        ]
        for block in final.content:
            if block.type == "text":
                parts.append(TextPart(block.text))
            elif block.type == "tool_use":
                args = block.input if isinstance(block.input, dict) else {}
                call = ToolCallPart(block.id, block.name, dict(args))
                calls.append(call)
                parts.append(call)
        yield TurnEnd(
            model=request.model,
            provider=self.name,
            usage=usage,
            latency_ms=_ms(started),
            tool_calls=tuple(calls),
            assistant=LLMMessage("assistant", tuple(parts)),
            request_id=request_id,
            stop_reason=final.stop_reason,
        )

    async def submit_batch(
        self, items: Sequence[BatchItem], output_type: type[BaseModel]
    ) -> BatchSubmission:
        if not items:
            raise ValueError("a batch needs at least one request")
        model = items[0].request.model
        schema = anthropic.transform_schema(output_type)
        requests = [
            {
                "custom_id": item.custom_id,
                "params": {
                    **self._body(item.request),
                    "output_config": _output_config(item.request, schema),
                },
            }
            for item in items
        ]
        try:
            batch = await self._client.with_options(max_retries=0).messages.batches.create(
                requests=cast(Any, requests), timeout=BATCH_HTTP_TIMEOUT_S
            )
        except anthropic.APIStatusError as exc:
            # A gateway failure can follow acceptance. Only fall back on explicit rejection.
            if 400 <= exc.status_code < 500 and exc.status_code not in (408, 409):
                raise _map_error(exc, model) from exc
            raise BatchSubmissionUnknownError(
                self.name, model, f"HTTP {exc.status_code}", request_id=exc.request_id
            ) from exc
        except Exception as exc:
            # Includes connection loss and unreadable responses to the creation POST.
            raise BatchSubmissionUnknownError(self.name, model, type(exc).__name__) from exc
        batch_id = getattr(batch, "id", None)
        if not isinstance(batch_id, str) or not batch_id.strip():
            raise BatchSubmissionUnknownError(self.name, model, "missing batch id")
        return BatchSubmission(self.name, model, batch_id, getattr(batch, "_request_id", None))

    async def collect_batch[T: BaseModel](
        self, batch_id: str, model: str, output_type: type[T]
    ) -> BatchPoll[T]:
        try:
            batch = await self._client.messages.batches.retrieve(
                batch_id, timeout=BATCH_HTTP_TIMEOUT_S
            )
            if batch.processing_status != "ended":
                return BatchPoll(BatchState.IN_PROGRESS)
            lines = await self._client.messages.batches.results(
                batch_id, timeout=BATCH_HTTP_TIMEOUT_S
            )
            results = [_batch_result(self.name, model, line, output_type) async for line in lines]
        except anthropic.APIError as exc:
            raise _map_error(exc, model) from exc
        return BatchPoll(BatchState.ENDED, tuple(results))

    async def close(self) -> None:
        await self._client.close()


def _require_wire_keys(node: Any) -> None:
    # Reduce optional branches in the provider grammar. Missing values remain nullable.
    if isinstance(node, dict):
        if node.get("type") == "object" and isinstance(node.get("properties"), dict):
            node["required"] = list(node["properties"])
        for child in node.values():
            _require_wire_keys(child)
    elif isinstance(node, list):
        for item in node:
            _require_wire_keys(item)


def _output_config(request: LLMRequest, schema: dict[str, Any]) -> dict[str, Any]:
    if request.task in {"buyer_po_extraction", "meeting_notes"}:
        _require_wire_keys(schema)
    config: dict[str, Any] = {"format": {"type": "json_schema", "schema": schema}}
    if request.effort:
        config["effort"] = request.effort
    return config


def _batch_result[T: BaseModel](
    provider: str, model: str, line: MessageBatchIndividualResponse, output_type: type[T]
) -> BatchItemResult[T]:
    result = line.result
    if result.type == "succeeded":
        message = result.message
        usage = _usage(message)
        if message.stop_reason == "refusal":
            refusal = ProviderRefusalError(
                provider, model, "model declined (refusal)", usage, message.id
            )
            return BatchItemResult(line.custom_id, BatchItemOutcome.FAILED, error=refusal)
        raw = "".join(b.text for b in message.content if b.type == "text")
        parsed, error = parse_output(raw, output_type)
        response = StructuredResponse(
            model=model,
            provider=provider,
            raw_text=raw,
            parsed=parsed,
            validation_error=error,
            usage=usage,
            latency_ms=0,
            request_id=message.id,
            stop_reason=message.stop_reason,
        )
        return BatchItemResult(line.custom_id, BatchItemOutcome.SUCCEEDED, response=response)
    if result.type == "errored":
        kind = result.error.error.type
        error_type = (
            ProviderUnavailableError if kind in _TRANSIENT_ERRORS else ProviderRejectedError
        )
        failure = error_type(provider, model, kind, request_id=result.error.request_id)
        return BatchItemResult(line.custom_id, BatchItemOutcome.FAILED, error=failure)
    outcome = BatchItemOutcome.CANCELED if result.type == "canceled" else BatchItemOutcome.EXPIRED
    return BatchItemResult(line.custom_id, outcome)


def _message(message: LLMMessage) -> MessageParam:
    own = [
        p for p in message.parts if isinstance(p, ProviderBlocksPart) and p.provider == "anthropic"
    ]
    if own:
        # Our own blocks from this turn, passed back exactly as they came.
        return cast(
            MessageParam, {"role": message.role, "content": [dict(b) for b in own[0].blocks]}
        )
    content: list[dict[str, Any]] = []
    for part in message.parts:
        if isinstance(part, ProviderBlocksPart):
            continue
        if isinstance(part, ToolCallPart):
            content.append(
                {"type": "tool_use", "id": part.id, "name": part.name, "input": part.arguments}
            )
        elif isinstance(part, ToolResultPart):
            content.append(
                {
                    "type": "tool_result",
                    "tool_use_id": part.call_id,
                    "content": part.content,
                    "is_error": part.is_error,
                }
            )
        elif isinstance(part, ImagePart):
            content.append(
                {
                    "type": "image",
                    "source": {
                        "type": "base64",
                        "media_type": part.media_type,
                        "data": base64.b64encode(part.data).decode("ascii"),
                    },
                }
            )
        else:
            content.append({"type": "text", "text": part.text})
    return cast(MessageParam, {"role": message.role, "content": content})


def _usage(message: Message) -> LLMUsage:
    u = message.usage
    return LLMUsage(
        input_tokens=u.input_tokens,
        cached_input_tokens=u.cache_read_input_tokens or 0,
        cache_write_tokens=u.cache_creation_input_tokens or 0,
        output_tokens=u.output_tokens,
    )


def _map_error(exc: anthropic.APIError, model: str) -> LLMProviderError:
    provider = ProviderName.ANTHROPIC.value
    request_id = getattr(exc, "request_id", None)
    if isinstance(exc, anthropic.APIConnectionError | anthropic.RateLimitError):
        return ProviderUnavailableError(provider, model, type(exc).__name__, request_id=request_id)
    if isinstance(exc, anthropic.APIStatusError):
        message = f"{exc.status_code} {type(exc).__name__}"
        if exc.status_code >= 500 or exc.status_code in (408, 409):
            return ProviderUnavailableError(provider, model, message, request_id=request_id)
        return ProviderRejectedError(provider, model, message, request_id=request_id)
    return ProviderUnavailableError(provider, model, type(exc).__name__)


def _ms(started: float) -> int:
    return int((time.perf_counter() - started) * 1000)
