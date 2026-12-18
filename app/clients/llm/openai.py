"""OpenAI adapter (official `openai` SDK, pinned in uv.lock), Responses API.

Verified against openai 3.61.0 and https://developers.openai.com/api/docs/guides/structured-outputs:
- Structured output: `responses.create(..., text={"format": {"type": "json_schema", "name": ...,
  "schema": ..., "strict": True}})`; the text is in `response.output_text`.
- Usage: `usage.input_tokens` INCLUDES `usage.input_tokens_details.cached_tokens`; we subtract.
  `output_tokens` includes reasoning tokens (billed as output).
- GPT-6.2 reasoning models: the docs say to omit `temperature`; the router only passes a
  temperature for models whose config says `supports_temperature: true`.
- Refusals arrive as an output content item of type `refusal`.
- Batch mode (AG1.5), verified 2026-12-02 against openai 3.61.0 (`resources/batches.py`,
  `resources/files.py`) and https://developers.openai.com/api/docs/guides/batch: a JSONL file of
  `{custom_id, method: "POST", url: "/v1/responses", body}` lines (one model per file) uploaded
  with `files.create(purpose="batch", expires_after=...)`, then `batches.create(input_file_id,
  endpoint="/v1/responses", completion_window="24h", output_expires_after=...)`. Status
  `validating | in_progress | finalizing | cancelling` is still running; `completed | expired |
  cancelled | failed` has ended. Output lines `{id, custom_id, response: {status_code,
  request_id, body}, error}` come from `output_file_id`, failures from `error_file_id`, in any
  order; requests cut by the 24 h window carry the error code `batch_expired`. At most 50,000
  requests or 200 MB per batch. Batch prices are half the standard ones (pricing page).
  TODO(verify): that `store: false` is accepted inside batch bodies, and the error code used for
  requests of a cancelled batch (`batch_cancelled` is assumed).
"""

from __future__ import annotations

import base64
import json
import time
from collections.abc import AsyncIterator, Sequence
from typing import Any, Literal, cast

import openai
from openai import AsyncOpenAI
from openai.types.responses import Response, ResponseUsage
from pydantic import BaseModel

from app.clients.llm.base import (
    BatchItem,
    BatchItemOutcome,
    BatchItemResult,
    BatchPoll,
    BatchState,
    BatchSubmission,
    BatchSubmissionUnknownError,
    ImagePart,
    LLMMessage,
    LLMProviderError,
    LLMRequest,
    LLMUsage,
    ProviderName,
    ProviderRefusalError,
    ProviderRejectedError,
    ProviderUnavailableError,
    StreamEnd,
    StreamEvent,
    StructuredResponse,
    TextDelta,
    TextPart,
    ToolResultPart,
    ToolSpec,
    TurnEvent,
    parse_output,
    unsupported_turn,
)
from app.clients.llm.schema import strict_json_schema

BATCH_ENDPOINT: Literal["/v1/responses"] = "/v1/responses"
BATCH_HTTP_TIMEOUT_S = 120.0
# The input file must outlive the 24 h completion window; results are kept a week for the
# collector, then the provider deletes them (data minimisation; files default to 30 days).
BATCH_INPUT_TTL_S = 2 * 86_400
BATCH_OUTPUT_TTL_S = 7 * 86_400
_BATCH_RUNNING = frozenset({"validating", "in_progress", "finalizing", "cancelling"})
_TRANSIENT_STATUS = frozenset({408, 409, 429})


class OpenAIProvider:
    def __init__(self, client: AsyncOpenAI) -> None:
        self._client = client

    @classmethod
    def from_api_key(cls, api_key: str, *, max_retries: int = 1) -> OpenAIProvider:
        return cls(AsyncOpenAI(api_key=api_key, max_retries=max_retries))

    @property
    def name(self) -> str:
        return ProviderName.OPENAI.value

    def _body(self, request: LLMRequest) -> dict[str, Any]:
        body: dict[str, Any] = {
            "model": request.model,
            "instructions": request.system,
            "input": [_message(m) for m in request.messages],
            "max_output_tokens": request.max_tokens,
            # Routes requests with the same prefix to the same cache (prompt caching is automatic).
            "prompt_cache_key": request.task,
            "store": False,
        }
        if request.temperature is not None:
            body["temperature"] = request.temperature
        if request.effort:
            body["reasoning"] = {"effort": request.effort}
        return body

    def _params(self, request: LLMRequest) -> dict[str, Any]:
        return {**self._body(request), "timeout": request.timeout_s}

    async def complete_structured[T: BaseModel](
        self, request: LLMRequest, output_type: type[T]
    ) -> StructuredResponse[T]:
        text_format = _text_format(request, strict_json_schema(output_type))
        started = time.perf_counter()
        try:
            response = await self._client.responses.create(
                **self._params(request), text=cast(Any, text_format)
            )
        except openai.APIError as exc:
            raise _map_error(exc, request.model) from exc
        latency_ms = _ms(started)
        usage = _usage(response.usage)
        if _refused(response):
            raise ProviderRefusalError(
                self.name, request.model, "model declined (refusal)", usage, response._request_id
            )
        raw = response.output_text
        parsed, error = parse_output(raw, output_type)
        return StructuredResponse(
            model=request.model,
            provider=self.name,
            raw_text=raw,
            parsed=parsed,
            validation_error=error,
            usage=usage,
            latency_ms=latency_ms,
            request_id=response._request_id,
            stop_reason=response.status,
        )

    async def stream_text(self, request: LLMRequest) -> AsyncIterator[StreamEvent]:
        started = time.perf_counter()
        final: Response | None = None
        request_id: str | None = None
        try:
            stream = await self._client.responses.create(**self._params(request), stream=True)
            request_id = stream.response.headers.get("x-request-id")
            async for event in stream:
                if event.type == "response.output_text.delta":
                    yield TextDelta(event.delta)
                elif event.type == "response.completed":
                    final = event.response
        except openai.APIError as exc:
            raise _map_error(exc, request.model) from exc
        yield StreamEnd(
            model=request.model,
            provider=self.name,
            usage=_usage(final.usage if final else None),
            latency_ms=_ms(started),
            request_id=request_id,
            stop_reason=final.status if final else None,
        )

    def stream_turn(
        self, request: LLMRequest, tools: Sequence[ToolSpec], *, tools_enabled: bool
    ) -> AsyncIterator[TurnEvent]:
        # TODO(verify): tool use on this provider for Purser (ADR 0058); Claude only for now.
        return unsupported_turn(self.name, request.model)

    async def submit_batch(
        self, items: Sequence[BatchItem], output_type: type[BaseModel]
    ) -> BatchSubmission:
        if not items:
            raise ValueError("a batch needs at least one request")
        model = items[0].request.model
        schema = strict_json_schema(output_type)
        lines = [
            json.dumps(
                {
                    "custom_id": item.custom_id,
                    "method": "POST",
                    "url": BATCH_ENDPOINT,
                    "body": {
                        **self._body(item.request),
                        "text": _text_format(item.request, schema),
                    },
                },
                separators=(",", ":"),
            )
            for item in items
        ]
        content = ("\n".join(lines) + "\n").encode("utf-8")
        try:
            uploaded = await self._client.files.create(
                file=("batch.jsonl", content, "application/jsonl"),
                purpose="batch",
                expires_after={"anchor": "created_at", "seconds": BATCH_INPUT_TTL_S},
                timeout=BATCH_HTTP_TIMEOUT_S,
            )
        except openai.APIError as exc:
            raise _map_error(exc, model) from exc
        try:
            batch = await self._client.with_options(max_retries=0).batches.create(
                input_file_id=uploaded.id,
                endpoint=BATCH_ENDPOINT,
                completion_window="24h",
                metadata={"task": items[0].request.task[:512]},
                output_expires_after={"anchor": "created_at", "seconds": BATCH_OUTPUT_TTL_S},
                timeout=BATCH_HTTP_TIMEOUT_S,
            )
        except openai.APIStatusError as exc:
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
            batch = await self._client.batches.retrieve(batch_id, timeout=BATCH_HTTP_TIMEOUT_S)
            if batch.status in _BATCH_RUNNING:
                return BatchPoll(BatchState.IN_PROGRESS)
            results: list[BatchItemResult[T]] = []
            for file_id in (batch.output_file_id, batch.error_file_id):
                if file_id:
                    body = await self._client.files.content(file_id, timeout=BATCH_HTTP_TIMEOUT_S)
                    results.extend(
                        _batch_result(self.name, model, line, output_type)
                        for line in body.text.splitlines()
                        if line.strip()
                    )
        except openai.APIError as exc:
            raise _map_error(exc, model) from exc
        if batch.status == "failed":
            detail = (
                "; ".join(e.code or e.message or "error" for e in (batch.errors.data or []))
                if batch.errors
                else "batch failed"
            )
            failure = ProviderRejectedError(self.name, model, f"batch failed: {detail}"[:500])
            return BatchPoll(
                BatchState.ENDED, tuple(results), BatchItemOutcome.FAILED, missing_error=failure
            )
        missing = (
            BatchItemOutcome.CANCELED if batch.status == "cancelled" else BatchItemOutcome.EXPIRED
        )
        return BatchPoll(BatchState.ENDED, tuple(results), missing)

    async def close(self) -> None:
        await self._client.close()


def _strip_ref_descriptions(node: Any) -> None:
    # OpenAI rejects description siblings on references in strict decoding.
    if isinstance(node, dict):
        if isinstance(node.get("$ref"), str):
            node.pop("description", None)
        for child in node.values():
            _strip_ref_descriptions(child)
    elif isinstance(node, list):
        for item in node:
            _strip_ref_descriptions(item)


def _text_format(request: LLMRequest, schema: dict[str, Any]) -> dict[str, Any]:
    _strip_ref_descriptions(schema)
    return {
        "format": {
            "type": "json_schema",
            "name": request.schema_name.replace(".", "_")[:64],
            "schema": schema,
            "strict": True,
        }
    }


def _batch_result[T: BaseModel](
    provider: str, model: str, line: str, output_type: type[T]
) -> BatchItemResult[T]:
    data = json.loads(line)
    custom_id = str(data["custom_id"])
    reply = data.get("response") or {}
    error = data.get("error") or {}
    request_id = reply.get("request_id")
    status = reply.get("status_code")
    if status == 200 and not error:
        # Built the way the SDK builds API responses: recursively, without strict validation.
        response = Response.model_construct(**reply["body"])
        usage = _usage(response.usage)
        if _refused(response):
            refusal = ProviderRefusalError(
                provider, model, "model declined (refusal)", usage, request_id
            )
            return BatchItemResult(custom_id, BatchItemOutcome.FAILED, error=refusal)
        raw = response.output_text
        parsed, validation_error = parse_output(raw, output_type)
        structured = StructuredResponse(
            model=model,
            provider=provider,
            raw_text=raw,
            parsed=parsed,
            validation_error=validation_error,
            usage=usage,
            latency_ms=0,
            request_id=request_id,
            stop_reason=response.status,
        )
        return BatchItemResult(custom_id, BatchItemOutcome.SUCCEEDED, response=structured)
    code = str(error.get("code") or "")
    if code == "batch_expired":
        return BatchItemResult(custom_id, BatchItemOutcome.EXPIRED)
    if code == "batch_cancelled":
        return BatchItemResult(custom_id, BatchItemOutcome.CANCELED)
    body_error = (reply.get("body") or {}).get("error") or {}
    detail = f"{status} {code or body_error.get('code') or body_error.get('type') or 'error'}"
    transient = isinstance(status, int) and (status >= 500 or status in _TRANSIENT_STATUS)
    error_type = ProviderUnavailableError if transient else ProviderRejectedError
    failure = error_type(provider, model, detail, request_id=request_id)
    return BatchItemResult(custom_id, BatchItemOutcome.FAILED, error=failure)


def _message(message: LLMMessage) -> dict[str, Any]:
    if message.role == "assistant":
        return {"role": "assistant", "content": message.text}
    content: list[dict[str, Any]] = []
    for part in message.parts:
        if isinstance(part, ImagePart):
            data = base64.b64encode(part.data).decode("ascii")
            content.append(
                {
                    "type": "input_image",
                    "image_url": f"data:{part.media_type};base64,{data}",
                    "detail": "auto",
                }
            )
        elif isinstance(part, TextPart | ToolResultPart):
            text = part.text if isinstance(part, TextPart) else part.content
            content.append({"type": "input_text", "text": text})
    return {"role": "user", "content": content}


def _refused(response: Response) -> bool:
    for item in response.output:
        if item.type == "message":
            for content in item.content:
                if content.type == "refusal":
                    return True
    return False


def _usage(usage: ResponseUsage | None) -> LLMUsage:
    if usage is None:
        return LLMUsage()
    details = usage.input_tokens_details
    cached = details.cached_tokens or 0
    # TODO(verify): `cache_write_tokens` appeared in the SDK's usage model; we assume, like
    # `cached_tokens`, it is part of `input_tokens`. Its price is "0" in tasks.yaml until verified.
    written = getattr(details, "cache_write_tokens", None) or 0
    return LLMUsage(
        input_tokens=max(usage.input_tokens - cached - written, 0),
        cached_input_tokens=cached,
        cache_write_tokens=written,
        output_tokens=usage.output_tokens,
    )


def _map_error(exc: openai.APIError, model: str) -> LLMProviderError:
    provider = ProviderName.OPENAI.value
    request_id = getattr(exc, "request_id", None)
    if isinstance(exc, openai.APIConnectionError | openai.RateLimitError):
        return ProviderUnavailableError(provider, model, type(exc).__name__, request_id=request_id)
    if isinstance(exc, openai.APIStatusError):
        message = f"{exc.status_code} {type(exc).__name__}"
        if exc.status_code >= 500 or exc.status_code in (408, 409):
            return ProviderUnavailableError(provider, model, message, request_id=request_id)
        return ProviderRejectedError(provider, model, message, request_id=request_id)
    return ProviderUnavailableError(provider, model, type(exc).__name__)


def _ms(started: float) -> int:
    return int((time.perf_counter() - started) * 1000)
