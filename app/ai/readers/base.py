"""Quarantined readers (CLAUDE.md hard rule 3, BUILD_PROMPT §6.3 and §12).

A reader is the only kind of model call that sees untrusted content (email, WhatsApp, PDFs, web
pages). It breaks the "lethal trifecta" by construction:

- no tools: it calls `ModelRouter.run`, whose requests have no tool field at all;
- typed output only: the result is a Pydantic model with `extra="forbid"`, validated, or nothing;
- untrusted text is wrapped in a delimited data block whose boundary carries a random nonce, so
  content can't fake the end of the block; boundary look-alikes inside the content are defanged;
- trusted instructions live only in the versioned system prompt; message text never fills a
  prompt variable.

Readers never decide what happens next; deciders work on the typed output plus master data.
"""

from __future__ import annotations

import hashlib
import re
import secrets
import uuid
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from typing import ClassVar

from pydantic import BaseModel

from app.ai.router.router import ModelRouter, RouterResult, RunContext
from app.clients.llm.base import ImagePart, LLMMessage, TextPart
from app.core.tenancy import TenantContext

OPEN_TAG = "<<<UNTRUSTED_DATA"
CLOSE_TAG = "<<<END_UNTRUSTED_DATA"
_BOUNDARY_LOOKALIKE = re.compile(r"<{2,}\s*(END_)?UNTRUSTED_DATA", re.IGNORECASE)
_ATTR_SAFE = re.compile(r"[^a-zA-Z0-9_.:\-]")
MAX_TEXT_CHARS = 60_000


@dataclass(frozen=True, slots=True)
class UntrustedText:
    text: str
    source: str  # "email", "whatsapp", "pdf", "web"...
    ref: str | None = None  # id of the stored original (message id, document id)


@dataclass(frozen=True, slots=True)
class UntrustedImage:
    data: bytes
    media_type: str
    source: str
    ref: str | None = None


type UntrustedContent = UntrustedText | UntrustedImage


@dataclass(frozen=True, slots=True)
class ReaderInput:
    items: Sequence[UntrustedContent]
    # Trusted, typed context from master data (e.g. "known_party": "yes"). Never message text.
    context: Mapping[str, str] = field(default_factory=dict)


def _attr(value: str) -> str:
    return _ATTR_SAFE.sub("_", value)[:80]


def defang(text: str) -> str:
    """Neutralise anything in untrusted text that looks like our block boundaries."""
    return _BOUNDARY_LOOKALIKE.sub(lambda m: m.group(0).replace("<", "\u2039"), text)


def wrap_untrusted(item: UntrustedText, nonce: str) -> str:
    text = defang(item.text[:MAX_TEXT_CHARS])
    truncated = ' truncated="true"' if len(item.text) > MAX_TEXT_CHARS else ""
    return (
        f'{OPEN_TAG} id={nonce} source="{_attr(item.source)}"{truncated}>>>\n'
        f"{text}\n"
        f"{CLOSE_TAG} id={nonce}>>>"
    )


def content_ref(item: UntrustedContent) -> str:
    raw = item.text.encode() if isinstance(item, UntrustedText) else item.data
    return item.ref or "sha256:" + hashlib.sha256(raw).hexdigest()


class Reader[OutputT: BaseModel]:
    """Subclasses set `task` (a structured task in tasks.yaml) and `output_type`."""

    task: ClassVar[str]
    output_type: type[OutputT]
    instruction: ClassVar[str] = "Read the data block(s) above and return the JSON object."

    def __init__(self, router: ModelRouter) -> None:
        self._router = router

    def build_messages(self, data: ReaderInput, nonce: str | None = None) -> list[LLMMessage]:
        nonce = nonce or secrets.token_hex(8)
        parts: list[TextPart | ImagePart] = []
        if data.context:
            lines = "\n".join(f"- {_attr(k)}: {_attr(v)}" for k, v in sorted(data.context.items()))
            parts.append(TextPart(f"Trusted context from our records:\n{lines}"))
        for item in data.items:
            if isinstance(item, UntrustedText):
                parts.append(TextPart(wrap_untrusted(item, nonce)))
            else:
                parts.append(
                    TextPart(f'{OPEN_TAG} id={nonce} source="{_attr(item.source)}" kind="image">>>')
                )
                parts.append(ImagePart(item.media_type, item.data))
                parts.append(TextPart(f"{CLOSE_TAG} id={nonce}>>>"))
        parts.append(TextPart(self.instruction))
        return [LLMMessage("user", tuple(parts))]

    async def read(
        self,
        ctx: TenantContext,
        data: ReaderInput,
        *,
        workflow: str,
        node: str,
        shipment_id: uuid.UUID | None = None,
        prompt_vars: Mapping[str, str] | None = None,
        required: Collection[str] = (),
        exclude_family: str | None = None,
    ) -> RouterResult[OutputT]:
        """`prompt_vars` fill the system prompt's placeholders and must come from trusted sources
        (registries, master data), never from the untrusted items. `required` names keys that
        count as weak when absent, for tasks that escalate (ADR 0013 Amendment 2)."""
        refs = {f"item_{i}": content_ref(item) for i, item in enumerate(data.items)}
        return await self._router.run(
            ctx,
            self.task,
            messages=self.build_messages(data),
            output_type=self.output_type,
            meta=RunContext(workflow=workflow, node=node, input_refs=refs, shipment_id=shipment_id),
            prompt_vars=prompt_vars,
            required=required,
            exclude_family=exclude_family,
        )
