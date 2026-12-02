"""Smoke tests for the FastAPI app and agent graph (no network, no real keys).

These exist to catch breakage from dependency upgrades (FastAPI / Starlette sessions,
LangGraph, Deep Agents) before a deploy.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

# Fake credentials: nothing here calls OpenAI, Tavily, Spotify or Supabase.
os.environ.setdefault("SESSION_SECRET", "test-session-secret")
os.environ.setdefault("OPENAI_API_KEY", "sk-test-not-a-real-key")
os.environ.setdefault("TAVILY_API_KEY", "test-key")
os.environ.setdefault("SPOTIFY_CLIENT_ID", "test-client-id")
os.environ.setdefault("SPOTIFY_CLIENT_SECRET", "test-client-secret")
os.environ["DEEPAGENTS_MODEL"] = "openai:gpt-4o-mini"
for _k in ("CHECKPOINT_DATABASE_URL", "SUPABASE_DB_URL", "CHECKPOINT_DB", "SUPABASE_URL", "NEXT_PUBLIC_SUPABASE_URL"):
    os.environ.pop(_k, None)

from fastapi.testclient import TestClient  # noqa: E402

from src.agent import factory  # noqa: E402
from src.web.app import app  # noqa: E402


def test_health():
    with TestClient(app) as client:
        res = client.get("/health")
        assert res.status_code == 200
        assert res.json().get("ok") is True


def test_ready_reports_agent_state():
    with TestClient(app) as client:
        res = client.get("/health/ready")
        assert res.status_code == 200
        assert "agent_ready" in res.json()


def test_auth_status_is_anonymous_without_session():
    with TestClient(app) as client:
        res = client.get("/auth/status")
        assert res.status_code == 200
        assert res.json().get("authenticated") is False


def test_spotify_login_returns_authorize_url():
    with TestClient(app) as client:
        res = client.get("/auth/spotify")
        assert res.status_code == 200
        assert res.json()["auth_url"].startswith("https://accounts.spotify.com/authorize")


def test_chat_rejects_empty_message():
    with TestClient(app) as client:
        res = client.post("/chat", json={"from": "test", "body": "   "})
        assert res.json().get("error") is True


def test_agent_graph_compiles_with_bound_tools():
    agent = factory._compile_deep_agent_with_model(
        factory._deepagents_model(), spotify_token="tok", spotify_user_id="user_a"
    )
    assert hasattr(agent, "invoke") and hasattr(agent, "stream")
