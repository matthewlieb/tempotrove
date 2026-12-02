"""The agent's prompt, skill file and approval map must only name tools that exist."""

from __future__ import annotations

import os
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

os.environ.setdefault("TAVILY_API_KEY", "test-key")  # the search tool only checks presence

from src.agent import factory  # noqa: E402

_TOOL_REF = re.compile(r"\b(spotify_[a-z_]+|music_web_search)\b")


def _tool_names() -> set[str]:
    return {t.name for t in factory._all_tools(spotify_token="tok", spotify_user_id="user_a")}


def test_tool_names_are_unique():
    tools = list(factory._all_tools(spotify_token="tok", spotify_user_id="user_a"))
    assert len({t.name for t in tools}) == len(tools)


def test_prompt_only_references_real_tools():
    unknown = set(_TOOL_REF.findall(factory.SYSTEM_PROMPT)) - _tool_names()
    assert not unknown, f"system prompt names missing tools: {sorted(unknown)}"


def test_skill_only_references_real_tools():
    text = (ROOT / "skills" / "v1-lite-music" / "SKILL.md").read_text(encoding="utf-8")
    unknown = set(_TOOL_REF.findall(text)) - _tool_names()
    assert not unknown, f"skill file names missing tools: {sorted(unknown)}"


def test_approval_map_only_references_real_tools():
    gated = set(factory._interrupt_on_map()) - {"write_file", "edit_file"}
    assert gated <= _tool_names()
