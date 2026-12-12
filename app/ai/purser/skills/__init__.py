"""Built-in Purser skills (#130): procedures EximFlow ships in code, beside the workspace's own
versioned skills (`skills` table, ADR 0062).

A built-in skill is not stored per workspace and needs no activation: its prompt and tool
allow-list are fixed here and reviewed like code, and its eval cases run in CI
(`evals/suites/injection/owner_channel_cases.py`). Each one names the channel or entry point that
uses it; the web chat never runs one.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class BuiltinSkill:
    name: str
    description: str
    # Added to the planner prompt's `{{skill}}` slot.
    prompt: str
    # Tools the planner may offer (then narrowed by the member's permissions).
    tool_allowlist: tuple[str, ...]

    @property
    def prompt_text(self) -> str:
        return f"Skill: {self.name}\n{self.prompt}"


def _catalogue() -> dict[str, BuiltinSkill]:
    from app.ai.purser.skills.owner_whatsapp import OWNER_WHATSAPP_SKILL

    return {s.name: s for s in (OWNER_WHATSAPP_SKILL,)}


def builtin_skill(name: str) -> BuiltinSkill | None:
    return _catalogue().get(name)


def builtin_skill_names() -> frozenset[str]:
    return frozenset(_catalogue())


__all__ = ["BuiltinSkill", "builtin_skill", "builtin_skill_names"]
