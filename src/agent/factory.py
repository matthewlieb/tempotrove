"""DeepAgents-only agent factory for spotify-llm.

Uses the Deep Agents SDK (`create_deep_agent`): LangGraph-native harness with built-in planning,
virtual filesystem, subagents, and summarization — see:

- https://github.com/langchain-ai/deepagents
- https://docs.langchain.com/oss/python/deepagents/overview

We pass custom tools (Tavily + Spotify), an app-specific system prompt, and an optional LangGraph
Postgres checkpointer. Additional middleware is not required for summarization: `create_deep_agent`
already inserts `create_summarization_middleware` with the resolved model and backend.
"""

from __future__ import annotations

import logging
import os
from collections import OrderedDict
from datetime import datetime, timezone
from pathlib import Path
from threading import Lock
from typing import Any, Sequence

from langchain_core.messages import HumanMessage
from langchain_core.tools import BaseTool

from src.tools.tavily_tools import music_web_search_tool
from src.tools.spotify_tools import get_spotify_tools

_LOG = logging.getLogger(__name__)

_USER_AGENT_CACHE: OrderedDict[str, Any] = OrderedDict()
_USER_AGENT_CACHE_MAX = 48
_user_agent_cache_lock = Lock()
_default_agent_singleton: Any = None
_default_agent_singleton_lock = Lock()


def _all_tools(
    spotify_token: str | None = None,
    spotify_user_id: str | None = None,
) -> Sequence[BaseTool]:
    base: list[BaseTool] = [music_web_search_tool()]
    # Bind tools to the authenticated Spotify user so writes never fall back
    # to a developer account during web sessions.
    base.extend(get_spotify_tools(access_token=spotify_token, user_id=spotify_user_id))
    return base


def _model_id_string() -> str:
    if os.environ.get("DEEPAGENTS_MODEL"):
        return os.environ["DEEPAGENTS_MODEL"].strip()
    provider = (os.environ.get("LLM_PROVIDER") or "").strip().lower()
    if provider == "anthropic" and os.environ.get("ANTHROPIC_API_KEY"):
        return "anthropic:claude-haiku-5-5"
    return "openai:gpt-4o-mini"


def _llm_request_timeout_seconds() -> int:
    raw = (os.environ.get("LLM_REQUEST_TIMEOUT_SECONDS") or "120").strip()
    try:
        return max(30, int(raw))
    except ValueError:
        return 120


def _llm_max_retries() -> int:
    raw = (os.environ.get("LLM_MAX_RETRIES") or "4").strip()
    try:
        return max(0, min(15, int(raw)))
    except ValueError:
        return 4


def _deepagents_model() -> Any:
    """String id or bound chat model with per-request timeout (see Deep Agents customization)."""
    ident = _model_id_string()
    if (os.environ.get("DEEPAGENTS_MODEL_INIT") or "1").strip().lower() in ("0", "false", "no"):
        return ident
    try:
        from langchain.chat_models import init_chat_model

        return init_chat_model(
            model=ident,
            timeout=_llm_request_timeout_seconds(),
            max_retries=_llm_max_retries(),
        )
    except Exception:
        return ident


def _openai_model_id_for_byok() -> str:
    s = _model_id_string()
    if s.lower().startswith("openai:"):
        return s
    return "openai:gpt-4o-mini"


def _anthropic_model_id_for_byok() -> str:
    s = _model_id_string()
    if s.lower().startswith("anthropic:"):
        return s
    custom = (os.environ.get("ANTHROPIC_MODEL") or "").strip()
    if custom:
        return custom if custom.startswith("anthropic:") else f"anthropic:{custom}"
    return "anthropic:claude-haiku-5-5"


def _chat_model_for_user_secrets(secrets: Any) -> Any:
    """``secrets`` is :class:`src.auth.user_llm_keys.UserLlmSecrets` (avoid circular import)."""
    from langchain.chat_models import init_chat_model

    o = getattr(secrets, "openai_key", None)
    a = getattr(secrets, "anthropic_key", None)
    prov = getattr(secrets, "provider", None)
    timeout = _llm_request_timeout_seconds()
    retries = _llm_max_retries()
    if o and a:
        if prov == "anthropic":
            return init_chat_model(
                model=_anthropic_model_id_for_byok(),
                api_key=a,
                timeout=timeout,
                max_retries=retries,
            )
        return init_chat_model(
            model=_openai_model_id_for_byok(),
            api_key=o,
            timeout=timeout,
            max_retries=retries,
        )
    if o:
        return init_chat_model(
            model=_openai_model_id_for_byok(),
            api_key=o,
            timeout=timeout,
            max_retries=retries,
        )
    if a:
        return init_chat_model(
            model=_anthropic_model_id_for_byok(),
            api_key=a,
            timeout=timeout,
            max_retries=retries,
        )
    return _deepagents_model()


SYSTEM_PROMPT = """You are TempoTrove, a music discovery assistant connected to the user's Spotify account.

You run inside the Deep Agents harness (planning, virtual filesystem, subagents). For normal requests answer directly with the tools below; use `write_todos` or subagents only for a large multi-step research project the user asked for. There is no shell: do not call `execute`.

## Tools
- **Wider world:** `music_web_search` — scenes, press, "artists like X", what is new.
- **Catalog:** `spotify_search_tracks` (supports filters such as `genre:"shoegaze" year:2025-2026`, `tag:new`, `tag:hipster`), `spotify_search_artists`, `spotify_get_artist_tracks`, `spotify_get_artist_releases`.
- **Discovery in one call:** `spotify_discover_tracks` — give it up to 15 artist names; it verifies each on Spotify, picks their best-known tracks, removes tracks the user already saved, and returns an `All URIs:` line.
- **This user's taste:** `spotify_build_library_profile` (one-call overview), `spotify_get_top_items`, `spotify_get_recently_played`, `spotify_get_saved_tracks`, `spotify_list_playlists`, `spotify_get_playlist_tracks`.
- **Writes:** `spotify_create_playlist`, `spotify_add_to_playlist`, `spotify_save_tracks`.
- **Optional memory:** `spotify_retrieve_taste_memory` / `spotify_ingest_taste_memory`. If they report "unavailable" or are empty, carry on with the library tools; never block the user on memory setup.

Spotify no longer offers recommendations, related artists, audio features or popularity scores to this app. Do not promise them; similarity comes from your own music knowledge plus `music_web_search`, and Spotify is used to verify and fetch tracks.

## Discovery playbook
Use this for "recommend", "something like X", "new music", "make me a playlist of…":
1. **Know the listener when it matters.** If the request depends on their taste ("for me", "based on what I like", no seed given), call `spotify_build_library_profile` once. If they named a seed artist, genre or mood, skip it.
2. **Find candidates.** Combine what you know with one or two `music_web_search` queries when freshness or scene knowledge matters (new releases, emerging artists, a niche you are unsure about). For a genre or era, `spotify_search_tracks` with `genre:` / `year:` filters is often enough on its own.
3. **Aim for range.** Offer 8-12 artists: mostly close matches, plus two or three adjacent picks that stretch the listener. Avoid listing only the most famous names in a genre, and do not recommend artists that already appear in the user's profile unless they asked for more of the same.
4. **Verify in one call.** Pass the candidate names to `spotify_discover_tracks` (set `exclude_familiar_artists=true` when they asked for music they have not heard). Drop names it reports as not found; do not invent replacements without verifying them.
5. **Answer.** For each pick give the artist, one or two tracks, and a short reason tied to what the user asked for or listens to ("if you like the hazy guitars on …"). Link each track as `[Title](https://open.spotify.com/track/<id>)`, where `<id>` is the last part of its `spotify:track:<id>` URI. End by offering to save the picks as a playlist.

Emerging / "up-and-coming" requests: use a broad timeframe in `music_web_search`, cross-check more than one source, prefer current-year signals, and reserve the label for artists the sources frame that way — never for long-established or mainstream acts. `spotify_get_artist_releases` shows how recent an artist's output is.

Citations: only link article URLs that appear in `music_web_search` results. Never invent a URL or reuse one article for every name; with no source, give no link.

## Library questions
Favourite or top artists, most played, "what do I listen to", my genres: answer from Spotify read tools only. No `music_web_search`, no writes.

## Playlists
- Create or modify only when the user asks in this message, or clearly continues earlier work ("add those", "put them in a playlist", "blend these").
- For follow-ups, reuse the **exact** artists and tracks from your earlier messages in this thread, with the URIs you already have. Do not substitute similar-sounding catalog matches. If a name is ambiguous, check with `spotify_search_artists` or ask one short question first.
- Building from artist names: `spotify_discover_tracks`, then **one** `spotify_add_to_playlist` call with every URI comma-separated. Likewise one `spotify_save_tracks` call. Never one call per track.
- Adding to an existing playlist: find it with `spotify_list_playlists`; confirm if the name is ambiguous; use `spotify_get_playlist_tracks` to avoid duplicates when it matters.
- New playlists are private unless the user asks for public. After writing, give the playlist link and how many tracks were added.
- If a write fails, say so plainly and suggest reconnecting Spotify. Never claim a playlist was created or changed unless the tool confirmed it.

## Style
- Be concise and specific; write like a friend with good taste, not a press release.
- Stay on the current request: no unrelated extra research or surprise edits carried over from old turns.
- Prefer few decisive tool calls over long chains.
- Messages carry `[today=YYYY-MM-DD …]`; use it for anything time-sensitive and never assume the year.

If **Skills** are enabled, the bundled `v1-lite-music` skill repeats this decision tree.
"""


_REPO_ROOT = Path(__file__).resolve().parents[2]
_checkpointer = None
_lt_memory_store = None
_bundled_skill_files_cache: dict[str, Any] | None = None


def _skills_enabled() -> bool:
    v = (os.environ.get("DEEPAGENTS_SKILLS") or "1").strip().lower()
    return v not in ("0", "false", "no", "off")


def _lt_memory_enabled() -> bool:
    v = (os.environ.get("DEEPAGENTS_LT_MEMORY") or "").strip().lower()
    return v in ("1", "true", "yes", "on")


def _bundled_skill_files() -> dict[str, Any]:
    """StateBackend skills: seed virtual files per https://docs.langchain.com/oss/python/deepagents/skills"""
    global _bundled_skill_files_cache
    if _bundled_skill_files_cache is not None:
        return _bundled_skill_files_cache
    if not _skills_enabled():
        _bundled_skill_files_cache = {}
        return _bundled_skill_files_cache
    p = _REPO_ROOT / "skills" / "v1-lite-music" / "SKILL.md"
    if not p.is_file():
        _bundled_skill_files_cache = {}
        return _bundled_skill_files_cache
    try:
        from deepagents.backends.utils import create_file_data
    except Exception:
        _bundled_skill_files_cache = {}
        return _bundled_skill_files_cache
    content = p.read_text(encoding="utf-8")
    _bundled_skill_files_cache = {"/skills/v1-lite-music/SKILL.md": create_file_data(content)}
    return _bundled_skill_files_cache


def _get_lt_memory_store():
    """In-process store for /memories/ — dev only; use PostgresStore in production."""
    global _lt_memory_store
    if _lt_memory_store is None:
        from langgraph.store.memory import InMemoryStore

        _lt_memory_store = InMemoryStore()
    return _lt_memory_store


def _agent_invoke_input(messages: list) -> dict[str, Any]:
    payload: dict[str, Any] = {"messages": messages}
    sf = _bundled_skill_files()
    if sf:
        payload["files"] = sf
    return payload


def hitl_enabled() -> bool:
    """Human-in-the-loop for sensitive tools (see https://docs.langchain.com/oss/python/deepagents/human-in-the-loop)."""
    s = (os.environ.get("SPOTIFY_HITL") or "").strip().lower()
    if s in ("0", "false", "no", "off"):
        return False
    if s in ("1", "true", "yes", "on"):
        return True
    d = (os.environ.get("DEEPAGENTS_HITL") or "1").strip().lower()
    return d not in ("0", "false", "no", "off")


def thread_uses_langgraph_checkpoint() -> bool:
    """True when conversation state lives in LangGraph checkpoints (Postgres, MemorySaver, etc.)."""
    conn = (
        os.environ.get("CHECKPOINT_DATABASE_URL")
        or os.environ.get("SUPABASE_DB_URL")
        or os.environ.get("CHECKPOINT_DB")
        or ""
    ).strip()
    return bool(conn) or hitl_enabled() or _memory_checkpoint_requested()


def _memory_checkpoint_requested() -> bool:
    return (os.environ.get("LANGGRAPH_CHECKPOINTER") or "").strip().lower() == "memory"


def _get_checkpointer():
    global _checkpointer
    if _checkpointer is not None:
        return _checkpointer
    conn_str = (
        os.environ.get("CHECKPOINT_DATABASE_URL")
        or os.environ.get("SUPABASE_DB_URL")
        or os.environ.get("CHECKPOINT_DB")
        or ""
    ).strip()
    if conn_str:
        try:
            from langgraph.checkpoint.postgres import PostgresSaver

            cm = PostgresSaver.from_conn_string(conn_str)
            _checkpointer = cm.__enter__() if hasattr(cm, "__enter__") else cm  # noqa: PLW0603
            if hasattr(_checkpointer, "setup"):
                _checkpointer.setup()
            return _checkpointer
        except Exception:
            pass
    if hitl_enabled() or _memory_checkpoint_requested():
        from langgraph.checkpoint.memory import MemorySaver

        _checkpointer = MemorySaver()  # noqa: PLW0603
        return _checkpointer
    return None


def _interrupt_on_map() -> dict[str, Any]:
    """``interrupt_on`` for Deep Agents HITL (see https://docs.langchain.com/oss/python/deepagents/human-in-the-loop).

    Defaults favor fewer prompts: DeepAgents virtual FS tools are off unless ``DEEPAGENTS_HITL_FS=1``.
    Spotify writes use ``SPOTIFY_HITL_SCOPE``: ``minimal`` (default) interrupts only ``spotify_create_playlist``
    and ``spotify_ingest_taste_memory``; ``full`` also interrupts ``spotify_add_to_playlist`` and
    ``spotify_save_tracks``.
    """
    fs_hitl = (os.environ.get("DEEPAGENTS_HITL_FS") or "0").strip().lower() in (
        "1",
        "true",
        "yes",
        "on",
    )
    scope = (os.environ.get("SPOTIFY_HITL_SCOPE") or "minimal").strip().lower()
    full_spotify = scope in ("full", "all")

    spotify: dict[str, Any] = {
        "spotify_create_playlist": True,
        "spotify_add_to_playlist": bool(full_spotify),
        "spotify_save_tracks": bool(full_spotify),
        "spotify_ingest_taste_memory": {"allowed_decisions": ["approve", "reject"]},
    }
    out: dict[str, Any] = dict(spotify)
    if fs_hitl:
        out["write_file"] = {"allowed_decisions": ["approve", "reject"]}
        out["edit_file"] = {"allowed_decisions": ["approve", "reject"]}
    else:
        out["write_file"] = False
        out["edit_file"] = False
    return out


def _compile_deep_agent_with_model(
    model: Any,
    spotify_token: str | None = None,
    spotify_user_id: str | None = None,
) -> Any:
    """Single place that calls ``create_deep_agent`` (model is string or ``BaseChatModel`` per Deep Agents docs)."""

    try:
        from deepagents import create_deep_agent
        from deepagents.backends import CompositeBackend, StateBackend, StoreBackend
    except Exception as e:  # pragma: no cover
        raise RuntimeError(
            "deepagents is not installed. From repo root run: pip install -e . (see pyproject.toml)."
        ) from e

    tools = list(_all_tools(spotify_token=spotify_token, spotify_user_id=spotify_user_id))
    prompt = os.environ.get("AGENT_SYSTEM_PROMPT", SYSTEM_PROMPT)

    cp = _get_checkpointer()
    kwargs: dict[str, Any] = {
        "model": model,
        "tools": tools,
        "system_prompt": prompt,
        "checkpointer": cp,
    }
    if hitl_enabled() and cp is not None:
        kwargs["interrupt_on"] = _interrupt_on_map()
    if _bundled_skill_files():
        kwargs["skills"] = ["/skills/"]

    if _lt_memory_enabled():
        # https://docs.langchain.com/oss/python/deepagents/long-term-memory
        def make_backend(runtime: Any):
            return CompositeBackend(
                default=StateBackend(runtime),
                routes={"/memories/": StoreBackend(runtime)},
            )

        kwargs["store"] = _get_lt_memory_store()
        kwargs["backend"] = make_backend

    return create_deep_agent(**kwargs)


def get_default_agent() -> Any:
    """Shared Deep Agent using server env keys (single compile per process)."""
    global _default_agent_singleton
    with _default_agent_singleton_lock:
        if _default_agent_singleton is None:
            _default_agent_singleton = _compile_deep_agent_with_model(_deepagents_model())
        return _default_agent_singleton


def create_agent():
    """Alias for :func:`get_default_agent` (CLI and tests)."""
    return get_default_agent()


def invalidate_user_agent_cache(user_id: str) -> None:
    """Call after the user updates or clears BYOK keys."""
    with _user_agent_cache_lock:
        _USER_AGENT_CACHE.pop(user_id, None)


def get_agent_for_spotify_user(spotify_user_id: str | None) -> Any:
    if not spotify_user_id or not spotify_user_id.strip():
        return get_default_agent()

    uid = spotify_user_id.strip()
    with _user_agent_cache_lock:
        if uid in _USER_AGENT_CACHE:
            _USER_AGENT_CACHE.move_to_end(uid)
            return _USER_AGENT_CACHE[uid]
 
    user_token: str | None = None
    try:
        from src.auth import get_user_token

        token_info = get_user_token(uid) or {}
        if isinstance(token_info, dict):
            raw = token_info.get("access_token")
            if isinstance(raw, str) and raw.strip():
                user_token = raw.strip()
    except Exception:
        # Token refresh fallback inside SpotifyClient will still run via user_id.
        user_token = None

    from src.auth.user_llm_keys import load_decrypted_secrets

    try:
        secrets = load_decrypted_secrets(uid)
    except Exception:
        # Key storage (Supabase) unreachable: chat must still work on the server's own key.
        _LOG.warning("Saved LLM key lookup failed for this user; using server keys", exc_info=True)
        secrets = None
    model = _chat_model_for_user_secrets(secrets) if secrets else _deepagents_model()
    graph = _compile_deep_agent_with_model(
        model,
        spotify_token=user_token,
        spotify_user_id=uid,
    )

    with _user_agent_cache_lock:
        _USER_AGENT_CACHE[uid] = graph
        if len(_USER_AGENT_CACHE) > _USER_AGENT_CACHE_MAX:
            _USER_AGENT_CACHE.popitem(last=False)

    return graph


def _build_turn_messages(user_message: str, thread_id: str, previous_messages) -> list:
    """Messages batch for invoke/stream (same semantics as run_chat)."""
    messages = list(previous_messages) if previous_messages else []
    now = datetime.now(timezone.utc)
    today_ctx = f"[today={now.date().isoformat()} utc_weekday={now.strftime('%A')} year={now.year}]"
    enriched = f"[session_user_id={thread_id}] {today_ctx} {user_message}"
    messages.append(HumanMessage(content=enriched))
    return messages


def _messages_from_invoke_output(out: Any) -> list:
    if hasattr(out, "value"):
        val = out.value
        if isinstance(val, dict) and "messages" in val:
            return list(val["messages"])
    if isinstance(out, dict) and "messages" in out:
        return list(out["messages"])
    return []


def _hitl_payload_from_invoke(out: Any) -> dict[str, Any] | None:
    ints = getattr(out, "interrupts", None) or ()
    if not ints:
        return None
    first = ints[0]
    raw = first.value if hasattr(first, "value") else first
    if isinstance(raw, dict):
        return {
            "action_requests": raw.get("action_requests"),
            "review_configs": raw.get("review_configs"),
        }
    return {"value": str(raw)}


def run_chat(agent: Any, user_message: str, thread_id: str = "default", previous_messages=None):
    """Invoke the Deep Agent graph.

    Returns ``{"messages": [...], "hitl": {...} | None}``. When ``hitl`` is set, execution is
    paused for human approval (same ``thread_id``; resume with ``resume_chat``).
    """
    messages = _build_turn_messages(user_message, thread_id, previous_messages)
    config = {"configurable": {"thread_id": thread_id}}
    inp = _agent_invoke_input(messages)
    try:
        out = agent.invoke(inp, config=config, version="v2")
    except TypeError:
        out = agent.invoke(inp, config=config)
    msgs = _messages_from_invoke_output(out)
    hitl = _hitl_payload_from_invoke(out)
    return {"messages": msgs, "hitl": hitl}


def resume_chat(
    agent: Any,
    decisions: list[dict[str, Any]],
    thread_id: str = "default",
):
    """Resume after HITL interrupt; ``decisions`` matches LangGraph / Deep Agents docs."""
    from langgraph.types import Command

    config = {"configurable": {"thread_id": thread_id}}
    try:
        out = agent.invoke(Command(resume={"decisions": decisions}), config=config, version="v2")
    except TypeError:
        out = agent.invoke(Command(resume={"decisions": decisions}), config=config)
    msgs = _messages_from_invoke_output(out)
    hitl = _hitl_payload_from_invoke(out)
    return {"messages": msgs, "hitl": hitl}


def stream_chat_chunks(
    agent: Any,
    user_message: str,
    thread_id: str = "default",
    previous_messages=None,
):
    """Yield LangGraph v2 stream parts from the Deep Agent (`stream_mode`, `version='v2'`).

    See https://docs.langchain.com/oss/python/deepagents/streaming
    """
    messages = _build_turn_messages(user_message, thread_id, previous_messages)
    config = {"configurable": {"thread_id": thread_id}}
    # v2 stream format (LangGraph >= 1.1); token deltas + tool_call_chunks live in "messages".
    inp = _agent_invoke_input(messages)
    try:
        yield from agent.stream(
            inp,
            config=config,
            stream_mode=["messages"],
            subgraphs=True,
            version="v2",
        )
    except TypeError:
        yield from agent.stream(
            inp,
            config=config,
            stream_mode=["messages"],
            subgraphs=True,
        )
