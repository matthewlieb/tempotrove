"""TempoTrove MCP server: the agent's Spotify + music-search tools for any MCP client.

Local, single-user, stdio transport. It signs in to Spotify once on this machine and keeps
the refresh token in ``~/.tempotrove/`` — it never touches the hosted app's sessions.

    pip install -e ".[mcp]"
    tempotrove-mcp --login      # one-time browser sign-in
    tempotrove-mcp              # run the server (what the MCP client launches)

See docs/MCP.md for client configuration.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import sys
from pathlib import Path
from typing import Any

_REPO_ROOT = Path(__file__).resolve().parents[1]
_DEFAULT_REDIRECT = "http://127.0.0.1:8765/callback"
_LOGIN_HINT = "Not signed in to Spotify. Run `tempotrove-mcp --login` in a terminal, then retry."

SERVER_INSTRUCTIONS = (
    "TempoTrove gives you the signed-in user's Spotify account plus music web search. "
    "For recommendations: optionally call spotify_build_library_profile to learn their taste, "
    "choose candidate artists yourself (use music_web_search for new or niche scenes), then pass "
    "the names to spotify_discover_tracks, which verifies them on Spotify and returns tracks the "
    "user has not saved along with an 'All URIs:' line. To build a playlist call "
    "spotify_create_playlist, then spotify_add_to_playlist once with every URI. "
    "Spotify does not provide recommendations, related artists, audio features or popularity "
    "to this app. Only create or change playlists and Liked Songs when the user asks."
)

_LOG = logging.getLogger("tempotrove.mcp")
_user_id_by_refresh_token: dict[str, str] = {}


def _load_env() -> None:
    from dotenv import load_dotenv

    load_dotenv(_REPO_ROOT / ".env")
    load_dotenv()  # allow overrides from the working directory


def _token_cache_path() -> Path:
    raw = (os.environ.get("TEMPOTROVE_MCP_TOKEN_CACHE") or "").strip()
    path = Path(raw).expanduser() if raw else Path.home() / ".tempotrove" / "mcp-spotify-token.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        path.parent.chmod(0o700)
    except OSError:
        pass
    return path


def _oauth():
    from spotipy.cache_handler import CacheFileHandler
    from spotipy.oauth2 import SpotifyOAuth

    from src.auth.spotify_auth import _scope

    client_id = os.environ.get("SPOTIFY_CLIENT_ID")
    client_secret = os.environ.get("SPOTIFY_CLIENT_SECRET")
    if not client_id or not client_secret:
        raise RuntimeError("SPOTIFY_CLIENT_ID and SPOTIFY_CLIENT_SECRET must be set (repo .env or environment).")
    return SpotifyOAuth(
        client_id=client_id,
        client_secret=client_secret,
        # Separate from the web app's /auth/callback so both can be registered side by side.
        redirect_uri=(os.environ.get("SPOTIFY_MCP_REDIRECT_URI") or _DEFAULT_REDIRECT).strip(),
        scope=_scope(),
        cache_handler=CacheFileHandler(cache_path=str(_token_cache_path())),
        open_browser=True,
    )


def _credentials() -> tuple[str | None, str | None, str | None]:
    """(access_token, spotify_user_id, error) for the locally signed-in user; refreshes when expired."""
    import spotipy

    try:
        oauth = _oauth()
        cached = oauth.cache_handler.get_cached_token()
        token_info = oauth.validate_token(cached) if cached else None
    except Exception as e:  # noqa: BLE001
        return None, None, f"Spotify sign-in is not usable ({e}). Run `tempotrove-mcp --login`."
    if not token_info or not token_info.get("access_token"):
        return None, None, _LOGIN_HINT
    token = token_info["access_token"]
    key = token_info.get("refresh_token") or token
    user_id = _user_id_by_refresh_token.get(key)
    if not user_id:
        try:
            user_id = spotipy.Spotify(auth=token).me()["id"]
        except Exception as e:  # noqa: BLE001
            return None, None, f"Could not read the Spotify profile ({e}). Run `tempotrove-mcp --login`."
        _user_id_by_refresh_token[key] = user_id
    return token, user_id, None


def _login() -> int:
    import spotipy

    oauth = _oauth()
    print(f"Opening Spotify sign-in. Redirect URI (must be registered on the app): {oauth.redirect_uri}")
    token = oauth.get_access_token(as_dict=False)
    me = spotipy.Spotify(auth=token).me()
    print(f"Signed in as {me.get('display_name') or me.get('id')} ({me.get('id')}).")
    print(f"Token stored at {_token_cache_path()}")
    return 0


def _title(name: str) -> str:
    return name.removeprefix("spotify_").replace("_", " ").capitalize()


def _tool_table() -> dict[str, tuple[Any, bool]]:
    """name -> (LangChain tool, needs Spotify credentials)."""
    from src.tools.spotify_tools import SPOTIFY_TOOLS

    table: dict[str, tuple[Any, bool]] = {t.name: (t, True) for t in SPOTIFY_TOOLS}
    if os.environ.get("TAVILY_API_KEY"):
        try:
            from src.tools.tavily_tools import music_web_search_tool

            web = music_web_search_tool()
            table[web.name] = (web, False)
        except Exception:  # noqa: BLE001
            _LOG.warning("music_web_search unavailable", exc_info=True)
    return table


def _run_tool(tool_obj: Any, needs_spotify: bool, arguments: dict[str, Any]) -> str:
    payload = dict(arguments or {})
    if needs_spotify:
        token, user_id, err = _credentials()
        if err:
            return err
        payload["access_token"] = token
        payload["spotify_bound_user_id"] = user_id
    out = tool_obj.invoke(payload)
    return out if isinstance(out, str) else json.dumps(out, default=str)


def build_server():
    import mcp.types as types
    from mcp.server import Server

    from src.tools.spotify_tools import SPOTIFY_WRITE_TOOL_NAMES

    server = Server("tempotrove", instructions=SERVER_INSTRUCTIONS)
    table = _tool_table()

    @server.list_tools()
    async def list_tools() -> list[types.Tool]:
        tools = []
        for name, (tool_obj, needs_spotify) in table.items():
            write = name in SPOTIFY_WRITE_TOOL_NAMES
            tools.append(
                types.Tool(
                    name=name,
                    description=tool_obj.description,
                    inputSchema=tool_obj.tool_call_schema.model_json_schema(),
                    annotations=types.ToolAnnotations(
                        title=_title(name),
                        readOnlyHint=not write,
                        # Writes only add (playlists, liked songs, memory); nothing is deleted.
                        destructiveHint=False,
                        idempotentHint=not write,
                        openWorldHint=True,
                    ),
                )
            )
        return tools

    @server.call_tool()
    async def call_tool(name: str, arguments: dict[str, Any]) -> list[types.TextContent]:
        entry = table.get(name)
        if entry is None:
            raise ValueError(f"Unknown tool: {name}")
        tool_obj, needs_spotify = entry
        text = await asyncio.to_thread(_run_tool, tool_obj, needs_spotify, arguments)
        return [types.TextContent(type="text", text=text)]

    return server


async def _serve() -> None:
    from mcp.server.stdio import stdio_server

    server = build_server()
    async with stdio_server() as (read, write):
        await server.run(read, write, server.create_initialization_options())


def main() -> int:
    parser = argparse.ArgumentParser(prog="tempotrove-mcp", description=__doc__.split("\n\n")[0])
    parser.add_argument("--login", action="store_true", help="sign in to Spotify in the browser, then exit")
    parser.add_argument("--list-tools", action="store_true", help="print the tool names, then exit")
    args = parser.parse_args()

    # stdout is the MCP channel: all logging goes to stderr.
    logging.basicConfig(stream=sys.stderr, level=os.environ.get("TEMPOTROVE_MCP_LOG_LEVEL", "WARNING"))
    _load_env()
    if args.login:
        return _login()
    if args.list_tools:
        for name in _tool_table():
            print(name)
        return 0
    try:
        import mcp  # noqa: F401
    except ImportError:
        print('The MCP SDK is not installed. Run: pip install -e ".[mcp]"', file=sys.stderr)
        return 1
    asyncio.run(_serve())
    return 0


if __name__ == "__main__":
    sys.exit(main())
