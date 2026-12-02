"""Spotify tools: catalog search, discovery, library reads, playlist writes, taste memory."""

import logging
import os
import re
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from typing import Annotated, Optional

from langchain_core.tools import BaseTool, InjectedToolArg, StructuredTool, tool
from src.auth.spotify_auth import get_oauth, get_user_token, save_user_token
from src.tools.spotify_context import (
    get_spotify_anonymous_allowed,
    get_spotify_user_context,
    set_spotify_user_context,
)
from src.tools.taste_memory import MemoryDoc, ingest_memory_docs, retrieve_memory_docs

_LOG = logging.getLogger(__name__)

# Injected by get_spotify_tools() on each invoke — not visible to the LLM. ContextVar alone
# is unreliable when the runtime executes tools on worker threads (no inherited context).
SpotifyBoundUserId = Annotated[Optional[str], InjectedToolArg]

# Shown when Spotify returns 403 for a user who completed OAuth but is not allowlisted
# (development mode). See https://developer.spotify.com/documentation/web-api/concepts/quota-modes
SPOTIFY_DEV_MODE_403_MESSAGE = (
    "Spotify API returned 403 Forbidden for this account. In Development mode, each user "
    "must be added under Developer Dashboard → your app → Settings → Users Management "
    "(name + Spotify email, up to 5 users). Login can succeed without allowlisting, but "
    "API calls fail until the user is added. "
    "https://developer.spotify.com/documentation/web-api/concepts/quota-modes"
)


class SpotifyAppAccessError(Exception):
    """Spotify rejected API access for this user (e.g. development mode allowlist)."""


class SpotifyClient:
    def __init__(self, access_token: str | None = None, user_id: str | None = None):
        import spotipy
        self._sp = None
        self._auth_user_id = user_id

        # Priority 1: Use the explicit access token passed from the session/factory
        if access_token:
            self._sp = spotipy.Spotify(auth=access_token)
            try:
                # Validate token immediately
                profile = self._sp.current_user()
                if user_id and profile.get("id") != user_id:
                    # Never execute writes with a token from another account.
                    self._refresh_and_reinit(user_id)
            except spotipy.exceptions.SpotifyException as e:
                if e.http_status == 403:
                    raise SpotifyAppAccessError(SPOTIFY_DEV_MODE_403_MESSAGE) from e
                if e.http_status == 401:
                    # Token expired; attempt refresh if user_id is known
                    if user_id:
                        self._refresh_and_reinit(user_id)
                        return  # refresh succeeded — don't re-raise
                    else:
                        raise ValueError("Spotify session expired. Please re-authenticate.")
                raise

        # Priority 2: Fallback to database lookup if only user_id is provided
        elif user_id:
            self._refresh_and_reinit(user_id)

        # Final Fallback: CLI / Anonymous mode (Only if allowed)
        if self._sp is None and get_spotify_anonymous_allowed():
            client_id = os.environ.get("SPOTIFY_CLIENT_ID")
            client_secret = os.environ.get("SPOTIFY_CLIENT_SECRET")
            if not client_id or not client_secret:
                raise ValueError("SPOTIFY_CLIENT_ID and SPOTIFY_CLIENT_SECRET required for fallback.")
            self._sp = spotipy.Spotify(auth_manager=get_oauth())

        if self._sp is None:
            raise ValueError("No valid Spotify session found for this user. Please connect Spotify.")

    def _refresh_and_reinit(self, user_id: str):
        """Load a valid token for the user, refreshing only when needed."""
        import spotipy
        token_info = get_user_token(user_id)
        if not token_info:
            raise ValueError(f"No stored Spotify token for user {user_id}.")

        cached_access = token_info.get("access_token")
        if isinstance(cached_access, str) and cached_access.strip():
            try:
                temp_sp = spotipy.Spotify(auth=cached_access.strip())
                user_data = temp_sp.current_user()
                if user_data.get("id") == user_id:
                    self._sp = temp_sp
                    return
            except spotipy.exceptions.SpotifyException as e:
                if e.http_status == 403:
                    raise SpotifyAppAccessError(SPOTIFY_DEV_MODE_403_MESSAGE) from e
                pass

        refresh_token = token_info.get("refresh_token")
        if not refresh_token:
            raise ValueError(f"No stored Spotify refresh token for user {user_id}.")
        oauth = get_oauth()
        new_info = oauth.refresh_access_token(refresh_token)

        # Initialize with refreshed token and verify the owner matches.
        temp_sp = spotipy.Spotify(auth=new_info["access_token"])
        try:
            user_data = temp_sp.current_user()
        except spotipy.exceptions.SpotifyException as e:
            if e.http_status == 403:
                raise SpotifyAppAccessError(SPOTIFY_DEV_MODE_403_MESSAGE) from e
            raise
        if user_data.get("id") != user_id:
            raise ValueError("Spotify token owner mismatch. Please reconnect Spotify.")

        # Persist updated token back to database.
        save_user_token(user_data, new_info)
        self._sp = temp_sp

        # Invalidate the compiled agent cache so the next request gets a fresh
        # access_token baked into the tool closures instead of the expired one.
        try:
            from src.agent.factory import invalidate_user_agent_cache
            invalidate_user_agent_cache(user_id)
        except Exception:
            pass

    # --- Web API wrappers -------------------------------------------------
    # Endpoint shapes follow Spotify's February 2026 Development Mode migration:
    # https://developer.spotify.com/documentation/web-api/tutorials/february-2026-migration-guide
    # (search capped at 10 per request, /playlists/{id}/items, POST /me/playlists,
    # PUT /me/library; artist top-tracks, related artists and recommendations are gone).
    # Each write falls back to the legacy route so Extended Quota apps keep working.

    def search(self, q: str, kind: str = "track", limit: int = 10, offset: int = 0) -> list[dict]:
        """Search one item type, paging in blocks of 10 until ``limit`` (max 30) is met."""
        want = max(1, min(int(limit), SEARCH_MAX_RESULTS))
        off = max(0, int(offset))
        out: list[dict] = []
        while len(out) < want:
            page = min(SEARCH_PAGE_MAX, want - len(out))
            res = self._sp.search(q=q, type=kind, limit=page, offset=off) or {}
            items = [i for i in ((res.get(f"{kind}s") or {}).get("items") or []) if i]
            out.extend(items)
            if len(items) < page:
                break
            off += page
        return out[:want]

    def search_tracks(self, q: str, limit: int = 10, offset: int = 0) -> list[dict]:
        return self.search(q, "track", limit, offset)

    def search_artists(self, q: str, limit: int = 5) -> list[dict]:
        return self.search(q, "artist", limit)

    def resolve_artist(self, name_or_id: str) -> dict | None:
        """Artist object for a name, ID, URI or open.spotify.com URL (exact-name match preferred)."""
        raw = (name_or_id or "").strip()
        if not raw:
            return None
        artist_id = _id_from_ref(raw, "artist")
        if artist_id:
            try:
                return self._sp.artist(artist_id)
            except Exception:
                return None
        items = self.search_artists(_quote_free(raw), limit=5)
        want = _norm(raw)
        for a in items:
            if _norm(a.get("name", "")) == want:
                return a
        return items[0] if items else None

    def artist_tracks(self, artist: dict, limit: int = 5) -> list[dict]:
        """Representative tracks for an artist (replacement for the removed top-tracks endpoint).

        Spotify search ranks ``artist:"Name"`` results by relevance, which tracks popularity
        closely. Falls back to walking the newest releases when search has nothing.
        """
        artist_id = artist.get("id", "")
        name = artist.get("name", "")
        limit = max(1, min(int(limit), 10))
        found = self.search_tracks(f'artist:"{_quote_free(name)}"', limit=10 if limit <= 5 else 20)
        own = [t for t in found if any(a.get("id") == artist_id for a in t.get("artists") or [])]
        # Tracks where they are the lead artist first, features after.
        own.sort(key=lambda t: 0 if ((t.get("artists") or [{}])[0].get("id") == artist_id) else 1)
        picked = _dedupe_tracks(own)
        if len(picked) < limit:
            picked = _dedupe_tracks(picked + self._tracks_from_releases(artist_id, limit))
        return picked[:limit]

    def _tracks_from_releases(self, artist_id: str, limit: int) -> list[dict]:
        out: list[dict] = []
        try:
            for album in self.artist_releases(artist_id, limit=3):
                res = self._sp.album_tracks(album.get("id"), limit=min(10, limit + 2)) or {}
                for t in res.get("items") or []:
                    if t:
                        out.append({**t, "album": album})
                if len(out) >= limit * 2:
                    break
        except Exception:
            _LOG.debug("artist release fallback failed", exc_info=True)
        return out

    def artist_releases(self, artist_id: str, limit: int = 10) -> list[dict]:
        res = self._sp.artist_albums(artist_id, include_groups="album,single", limit=max(1, min(limit, 20))) or {}
        items = [a for a in res.get("items") or [] if a]
        items.sort(key=lambda a: a.get("release_date") or "", reverse=True)
        return items

    def top_items(self, item_type: str, time_range: str, limit: int) -> list[dict]:
        limit = max(1, min(int(limit), 50))
        if item_type == "tracks":
            res = self._sp.current_user_top_tracks(limit=limit, time_range=time_range)
        else:
            res = self._sp.current_user_top_artists(limit=limit, time_range=time_range)
        return [i for i in (res or {}).get("items") or [] if i]

    def recently_played(self, limit: int = 20) -> list[dict]:
        res = self._sp.current_user_recently_played(limit=max(1, min(int(limit), 50))) or {}
        return [r.get("track") for r in res.get("items") or [] if r and r.get("track")]

    def saved_tracks(self, limit: int = 20, offset: int = 0) -> list[dict]:
        res = self._sp.current_user_saved_tracks(limit=max(1, min(int(limit), 50)), offset=max(0, int(offset))) or {}
        return [r.get("track") for r in res.get("items") or [] if r and r.get("track")]

    def list_playlists(self, limit: int = 20) -> list[dict]:
        res = self._sp.current_user_playlists(limit=max(1, min(int(limit), 50))) or {}
        return [p for p in res.get("items") or [] if p]

    def playlist_tracks(self, playlist_id: str, limit: int = 50, offset: int = 0) -> list[dict]:
        import spotipy

        limit = max(1, min(int(limit), 50))
        offset = max(0, int(offset))
        try:
            res = self._sp._get(f"playlists/{playlist_id}/items", limit=limit, offset=offset)
        except spotipy.exceptions.SpotifyException as e:
            if e.http_status not in _LEGACY_RETRY_STATUSES:
                raise
            res = self._sp.playlist_items(playlist_id, limit=limit, offset=offset)
        rows = (res or {}).get("items") or []
        # Feb 2026 renamed each row's `track` to `item`.
        return [t for t in ((r or {}).get("item") or (r or {}).get("track") for r in rows) if t]

    def library_contains(self, uris: list[str]) -> dict[str, bool]:
        """Map URI -> saved? Unknown (API failure) is reported as not saved."""
        out: dict[str, bool] = {}
        for i in range(0, len(uris), LIBRARY_BATCH):
            chunk = uris[i : i + LIBRARY_BATCH]
            flags: list | None = None
            try:
                flags = self._sp._get("me/library/contains", uris=",".join(chunk))
            except Exception:
                try:
                    flags = self._sp.current_user_saved_tracks_contains(chunk)
                except Exception:
                    _LOG.debug("library contains check failed", exc_info=True)
            for uri, flag in zip(chunk, flags if isinstance(flags, list) else []):
                out[uri] = bool(flag)
        return out

    def create_playlist(self, name: str, description: str = "", public: bool = False) -> dict:
        import spotipy

        payload = {"name": name, "public": bool(public), "description": description or ""}
        try:
            return self._sp._post("me/playlists", payload=payload) or {}
        except spotipy.exceptions.SpotifyException as e:
            if e.http_status not in _LEGACY_RETRY_STATUSES:
                raise
        user_id = self._sp.me()["id"]
        return self._sp.user_playlist_create(user_id, name, public=bool(public), description=description) or {}

    def add_to_playlist(self, playlist_id: str, track_uris: list[str]) -> None:
        import spotipy

        for i in range(0, len(track_uris), PLAYLIST_BATCH):
            chunk = track_uris[i : i + PLAYLIST_BATCH]
            try:
                self._sp._post(f"playlists/{playlist_id}/items", payload={"uris": chunk})
            except spotipy.exceptions.SpotifyException as e:
                if e.http_status not in _LEGACY_RETRY_STATUSES:
                    raise
                self._sp.playlist_add_items(playlist_id, chunk)

    def save_tracks(self, track_uris: list[str]) -> None:
        import spotipy

        for i in range(0, len(track_uris), LIBRARY_BATCH):
            chunk = track_uris[i : i + LIBRARY_BATCH]
            try:
                self._sp._put("me/library", uris=",".join(chunk))
            except spotipy.exceptions.SpotifyException as e:
                if e.http_status not in _LEGACY_RETRY_STATUSES:
                    raise
                self._sp.current_user_saved_tracks_add(chunk)

    def current_user_id(self) -> str:
        import spotipy

        try:
            return self._sp.me().get("id", "unknown")
        except spotipy.exceptions.SpotifyException as e:
            if e.http_status == 403:
                raise SpotifyAppAccessError(SPOTIFY_DEV_MODE_403_MESSAGE) from e
            raise


# --- Limits ---------------------------------------------------------------
SEARCH_PAGE_MAX = 10  # Spotify's per-request cap for Development Mode apps
SEARCH_MAX_RESULTS = 30
PLAYLIST_BATCH = 100
LIBRARY_BATCH = 40
DISCOVER_MAX_ARTISTS = 15
# A removed/renamed route answers 403/404/405 depending on quota mode; retry the legacy one.
_LEGACY_RETRY_STATUSES = (403, 404, 405)


def _get_client(
    access_token: str | None = None,
    user_id: str | None = None,
) -> tuple[Optional[SpotifyClient], Optional[str]]:
    """Return (client, None) or (None, user-facing error message)."""
    ctx_user_id = get_spotify_user_context()
    current_user_id = (
        user_id.strip()
        if isinstance(user_id, str) and user_id.strip()
        else (ctx_user_id.strip() if isinstance(ctx_user_id, str) and ctx_user_id.strip() else None)
    )
    try:
        return SpotifyClient(access_token=access_token, user_id=current_user_id), None
    except SpotifyAppAccessError as e:
        return None, str(e)
    except ValueError as e:
        msg = str(e)
        if "No stored Spotify token" in msg or "No stored Spotify refresh token" in msg:
            return (
                None,
                "Spotify authorization was found, but no usable token is stored for this account. "
                "Please click Connect Spotify again to refresh your token.",
            )
        if "No valid Spotify session found" in msg:
            return None, "No valid Spotify session found. Please connect Spotify again."
        if "Spotify session expired" in msg or "re-authenticate" in msg.lower():
            return None, f"{msg} Try Connect Spotify again."
        return None, msg
    except Exception as e:
        _LOG.warning("Spotify _get_client failed: %s", e, exc_info=True)
        return (
            None,
            f"Could not open a Spotify API client ({e!s}). Try reconnecting Spotify or retry shortly.",
        )


def _spotify_tool_error_detail(e: BaseException) -> str:
    import spotipy

    if isinstance(e, spotipy.exceptions.SpotifyException) and e.http_status == 403:
        return SPOTIFY_DEV_MODE_403_MESSAGE
    return str(e)


def _session_user_id() -> str | None:
    uid = get_spotify_user_context()
    if isinstance(uid, str) and uid.strip():
        return uid.strip()
    return None


def _require_session_user_match(
    client: SpotifyClient,
    spotify_bound_user_id: str | None = None,
) -> str | None:
    """Return an error string when session user and token owner differ."""
    expected_user_id = (
        spotify_bound_user_id.strip()
        if isinstance(spotify_bound_user_id, str) and spotify_bound_user_id.strip()
        else _session_user_id()
    )
    if not expected_user_id:
        return "Spotify session missing. Please connect Spotify for this user first."
    try:
        actual_user_id = client.current_user_id()
    except SpotifyAppAccessError as e:
        return str(e)
    except Exception:
        return "Could not verify Spotify account for this session. Please reconnect Spotify."
    if actual_user_id != expected_user_id:
        return (
            "Spotify account mismatch detected. "
            "Please reconnect Spotify, then try again."
        )
    return None


def _open(
    access_token: str | None,
    spotify_bound_user_id: str | None,
    *,
    write: bool = False,
) -> tuple[Optional[SpotifyClient], Optional[str]]:
    """Client for a tool call. Writes additionally require token owner == session user."""
    client, err = _get_client(access_token, spotify_bound_user_id)
    if err:
        return None, err
    if not client:
        return None, "Spotify session missing. Please connect Spotify."
    if write:
        mismatch = _require_session_user_match(client, spotify_bound_user_id)
        if mismatch:
            return None, mismatch
    return client, None


# --- Formatting / parsing helpers ------------------------------------------
_ID_RE = re.compile(r"^[A-Za-z0-9]{22}$")
_VERSION_SUFFIX_RE = re.compile(r"\s*(?:[\(\[]| - ).*$")


def _norm(s: str) -> str:
    return re.sub(r"\s+", " ", (s or "").strip().casefold())


def _quote_free(s: str) -> str:
    return (s or "").replace('"', " ").strip()


def _id_from_ref(ref: str, kind: str) -> str | None:
    """Spotify ID from ``spotify:<kind>:ID``, an open.spotify.com URL, or a bare 22-char ID."""
    ref = (ref or "").strip()
    if ref.startswith(f"spotify:{kind}:"):
        return ref.rsplit(":", 1)[-1] or None
    marker = f"/{kind}/"
    if marker in ref:
        return ref.rsplit(marker, 1)[-1].split("?")[0].strip("/") or None
    return ref if _ID_RE.match(ref) else None


def _track_uris(raw: str) -> tuple[list[str], list[str]]:
    """Parse comma/newline separated track URIs, URLs or IDs -> (unique URIs, rejected inputs)."""
    uris: list[str] = []
    bad: list[str] = []
    for part in re.split(r"[,\n]+", raw or ""):
        part = part.strip()
        if not part:
            continue
        tid = _id_from_ref(part, "track")
        if not tid or not _ID_RE.match(tid):
            bad.append(part)
            continue
        uri = f"spotify:track:{tid}"
        if uri not in uris:
            uris.append(uri)
    return uris, bad


def _track_key(t: dict) -> str:
    name = t.get("name", "") or ""
    base = _VERSION_SUFFIX_RE.sub("", name).strip() or name
    return _norm(base)


def _dedupe_tracks(tracks: list[dict]) -> list[dict]:
    """Drop repeats and alternate versions (remasters, live cuts) of the same song."""
    seen: set[str] = set()
    out: list[dict] = []
    for t in tracks:
        key = _track_key(t)
        if not t.get("uri") or key in seen:
            continue
        seen.add(key)
        out.append(t)
    return out


def _fmt_track(t: dict) -> str:
    name = t.get("name", "?")
    artists = ", ".join(a.get("name", "") for a in t.get("artists") or [])
    album = t.get("album") or {}
    year = (album.get("release_date") or "")[:4]
    where = album.get("name", "")
    if where and year:
        where = f"{where} ({year})"
    parts = [f"{name} — {artists}"]
    if where:
        parts.append(where)
    parts.append(f"URI: {t.get('uri', '')}")
    return " | ".join(parts)


def _fmt_artist(a: dict) -> str:
    genres = ", ".join((a.get("genres") or [])[:4])
    line = f"{a.get('name', '?')} | ID: {a.get('id', '')}"
    return f"{line} | Genres: {genres}" if genres else line


def _fmt_tracks(tracks: list[dict], empty: str) -> str:
    return "\n".join(_fmt_track(t) for t in tracks) if tracks else empty


# Hidden from the model; filled in by get_spotify_tools() (web) or the MCP server.
_Token = Annotated[Optional[str], InjectedToolArg]

_TIME_RANGES = {"short_term", "medium_term", "long_term"}


# --- Read tools ------------------------------------------------------------

@tool
def spotify_search_tracks(
    query: str,
    limit: int = 10,
    offset: int = 0,
    access_token: _Token = None,
    spotify_bound_user_id: SpotifyBoundUserId = None,
) -> str:
    """Search Spotify's catalog for tracks. Returns name, artists, album (year) and URI per line.

    `query` accepts plain text plus field filters: artist:"Name", track:"Title", album:"Title",
    genre:"shoegaze", year:2026 or year:2020-2026, tag:new (released in the last two weeks),
    tag:hipster (the least-played 10% of albums — good for deep cuts). Combine them, e.g.
    `genre:"bedroom pop" year:2025-2026`. `limit` max 30; use `offset` to page further.
    """
    client, err = _open(access_token, spotify_bound_user_id)
    if err:
        return err
    try:
        return _fmt_tracks(client.search_tracks(query, limit=limit, offset=offset), "No tracks found.")
    except Exception as e:
        return f"Spotify search failed: {_spotify_tool_error_detail(e)}"


@tool
def spotify_search_artists(
    query: str,
    limit: int = 5,
    access_token: _Token = None,
    spotify_bound_user_id: SpotifyBoundUserId = None,
) -> str:
    """Search Spotify artists by name (or with a genre:"..." filter). Returns name, ID and genres.

    Use it to confirm an artist exists on Spotify or to disambiguate similar names.
    """
    client, err = _open(access_token, spotify_bound_user_id)
    if err:
        return err
    try:
        items = client.search_artists(query, limit=max(1, min(limit, 10)))
        return "\n".join(_fmt_artist(a) for a in items) if items else "No artists found."
    except Exception as e:
        return f"Spotify artist search failed: {_spotify_tool_error_detail(e)}"


@tool
def spotify_get_artist_tracks(
    artist: str,
    limit: int = 5,
    access_token: _Token = None,
    spotify_bound_user_id: SpotifyBoundUserId = None,
) -> str:
    """Get an artist's best-known tracks. `artist` is a name, Spotify artist ID, URI or URL.

    For several artists at once, prefer spotify_discover_tracks (one call instead of many).
    """
    client, err = _open(access_token, spotify_bound_user_id)
    if err:
        return err
    try:
        found = client.resolve_artist(artist)
        if not found:
            return f"No Spotify artist found for '{artist}'."
        tracks = client.artist_tracks(found, limit=limit)
        if not tracks:
            return f"No tracks found for {found.get('name', artist)}."
        return f"{_fmt_artist(found)}\n" + _fmt_tracks(tracks, "")
    except Exception as e:
        return f"Failed to fetch artist tracks: {_spotify_tool_error_detail(e)}"


@tool
def spotify_get_artist_releases(
    artist: str,
    limit: int = 8,
    access_token: _Token = None,
    spotify_bound_user_id: SpotifyBoundUserId = None,
) -> str:
    """List an artist's albums and singles, newest first, with release dates.

    `artist` is a name, Spotify artist ID, URI or URL. Use it to check how recent or active
    an artist is, or to find their latest release.
    """
    client, err = _open(access_token, spotify_bound_user_id)
    if err:
        return err
    try:
        found = client.resolve_artist(artist)
        if not found:
            return f"No Spotify artist found for '{artist}'."
        albums = client.artist_releases(found.get("id", ""), limit=max(1, min(limit, 20)))
        if not albums:
            return f"No releases found for {found.get('name', artist)}."
        lines = [_fmt_artist(found)]
        for a in albums[:limit]:
            lines.append(
                f"{a.get('release_date', '?')} | {a.get('album_type', 'album')} | "
                f"{a.get('name', '?')} | URI: {a.get('uri', '')}"
            )
        return "\n".join(lines)
    except Exception as e:
        return f"Failed to fetch artist releases: {_spotify_tool_error_detail(e)}"


@tool
def spotify_discover_tracks(
    artists: str,
    tracks_per_artist: int = 2,
    exclude_saved: bool = True,
    exclude_familiar_artists: bool = False,
    access_token: _Token = None,
    spotify_bound_user_id: SpotifyBoundUserId = None,
) -> str:
    """Turn a list of artist names into playlist-ready tracks in ONE call.

    `artists` is a comma-separated list of up to 15 names (from web research, the user, or
    earlier in the thread). For each one this verifies the artist on Spotify, picks their
    best-known tracks, and — when `exclude_saved` is true — drops tracks already in the user's
    Liked Songs so the result is new to them. Set `exclude_familiar_artists` to also skip
    artists already in the user's top artists (use for "something I haven't heard").
    Returns tracks grouped by artist, names that were not found, and a final `All URIs:` line
    ready to pass to spotify_add_to_playlist.
    """
    client, err = _open(access_token, spotify_bound_user_id)
    if err:
        return err
    names: list[str] = []
    for part in re.split(r"[,\n;]+", artists or ""):
        part = part.strip()
        if part and _norm(part) not in {_norm(n) for n in names}:
            names.append(part)
    if not names:
        return "No artist names provided."
    dropped = names[DISCOVER_MAX_ARTISTS:]
    names = names[:DISCOVER_MAX_ARTISTS]
    per = max(1, min(int(tracks_per_artist), 5))

    try:
        familiar: set[str] = set()
        if exclude_familiar_artists:
            try:
                for rng in ("short_term", "medium_term"):
                    familiar |= {_norm(a.get("name", "")) for a in client.top_items("artists", rng, 50)}
            except Exception:
                _LOG.debug("top artists lookup failed", exc_info=True)

        def _one(name: str) -> tuple[str, dict | None, list[dict], str | None]:
            try:
                found = client.resolve_artist(name)
                if not found:
                    return name, None, [], None
                if _norm(found.get("name", "")) in familiar:
                    return name, found, [], "familiar"
                # Over-fetch so saved-track filtering still leaves enough.
                return name, found, client.artist_tracks(found, limit=min(10, per + 4)), None
            except Exception as e:  # one bad artist must not sink the batch
                return name, None, [], _spotify_tool_error_detail(e)

        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(_one, names))

        saved: dict[str, bool] = {}
        if exclude_saved:
            all_uris = [t["uri"] for _, _, tracks, _ in results for t in tracks]
            saved = client.library_contains(all_uris) if all_uris else {}

        lines: list[str] = []
        picked_uris: list[str] = []
        missing: list[str] = []
        skipped: list[str] = []
        all_saved: list[str] = []
        failed: list[str] = []
        for name, found, tracks, note in results:
            if note == "familiar":
                skipped.append(found.get("name", name) if found else name)
                continue
            if note:
                failed.append(f"{name} ({note})")
                continue
            if not found or not tracks:
                missing.append(name)
                continue
            fresh = [t for t in tracks if not saved.get(t["uri"])][:per]
            if not fresh:
                all_saved.append(found.get("name", name))
                continue
            lines.append(_fmt_artist(found))
            for t in fresh:
                if t["uri"] not in picked_uris:
                    picked_uris.append(t["uri"])
                    lines.append(f"  - {_fmt_track(t)}")

        if missing:
            lines.append(f"Not found on Spotify: {', '.join(missing)}")
        if skipped:
            lines.append(f"Skipped (already in the user's top artists): {', '.join(skipped)}")
        if all_saved:
            lines.append(f"Skipped (user already saved their main tracks): {', '.join(all_saved)}")
        if failed:
            lines.append(f"Lookup failed: {'; '.join(failed)}")
        if dropped:
            lines.append(f"Not processed (limit {DISCOVER_MAX_ARTISTS} per call): {', '.join(dropped)}")
        if picked_uris:
            lines.append(f"All URIs: {','.join(picked_uris)}")
        return "\n".join(lines) if lines else "No tracks found."
    except Exception as e:
        return f"Discovery lookup failed: {_spotify_tool_error_detail(e)}"


@tool
def spotify_get_top_items(
    item_type: str = "artists",
    time_range: str = "medium_term",
    limit: int = 20,
    access_token: _Token = None,
    spotify_bound_user_id: SpotifyBoundUserId = None,
) -> str:
    """Get the user's top artists or tracks.

    `item_type`: "artists" or "tracks". `time_range`: "short_term" (~4 weeks),
    "medium_term" (~6 months) or "long_term" (~1 year). `limit` max 50.
    """
    client, err = _open(access_token, spotify_bound_user_id)
    if err:
        return err
    kind = "tracks" if _norm(item_type).startswith("track") else "artists"
    rng = time_range if time_range in _TIME_RANGES else "medium_term"
    try:
        items = client.top_items(kind, rng, limit)
        if not items:
            return f"No top {kind} found for {rng}."
        if kind == "tracks":
            return _fmt_tracks(items, "")
        return "\n".join(f"{i}. {_fmt_artist(a)}" for i, a in enumerate(items, 1))
    except Exception as e:
        return f"Failed to fetch top {kind}: {_spotify_tool_error_detail(e)}"


@tool
def spotify_get_recently_played(
    limit: int = 20,
    access_token: _Token = None,
    spotify_bound_user_id: SpotifyBoundUserId = None,
) -> str:
    """Get the user's recently played tracks (most recent first). Useful for current taste signals."""
    client, err = _open(access_token, spotify_bound_user_id)
    if err:
        return err
    try:
        return _fmt_tracks(client.recently_played(limit), "No recently played tracks found.")
    except Exception as e:
        return f"Failed to fetch recently played: {_spotify_tool_error_detail(e)}"


@tool
def spotify_get_saved_tracks(
    limit: int = 20,
    offset: int = 0,
    access_token: _Token = None,
    spotify_bound_user_id: SpotifyBoundUserId = None,
) -> str:
    """Get the user's Liked Songs, most recently saved first. `limit` max 50; page with `offset`."""
    client, err = _open(access_token, spotify_bound_user_id)
    if err:
        return err
    try:
        return _fmt_tracks(client.saved_tracks(limit, offset), "No saved tracks found.")
    except Exception as e:
        return f"Failed to fetch saved tracks: {_spotify_tool_error_detail(e)}"


@tool
def spotify_list_playlists(
    limit: int = 20,
    access_token: _Token = None,
    spotify_bound_user_id: SpotifyBoundUserId = None,
) -> str:
    """List the user's Spotify playlists with ID and track count. Use before adding to an existing playlist."""
    client, err = _open(access_token, spotify_bound_user_id)
    if err:
        return err
    try:
        items = client.list_playlists(limit=limit)
        if not items:
            return "No playlists found in your account."
        lines = []
        for p in items:
            count = ((p.get("items") or p.get("tracks") or {}) or {}).get("total")
            line = f"{p.get('name', '?')} | ID: {p.get('id', '')}"
            lines.append(f"{line} | {count} tracks" if count is not None else line)
        return "\n".join(lines)
    except Exception as e:
        return f"Failed to list playlists: {_spotify_tool_error_detail(e)}"


@tool
def spotify_get_playlist_tracks(
    playlist_id: str,
    limit: int = 50,
    offset: int = 0,
    access_token: _Token = None,
    spotify_bound_user_id: SpotifyBoundUserId = None,
) -> str:
    """List the tracks in one of the user's playlists (ID, URI or URL). `limit` max 50; page with `offset`.

    Spotify only returns contents for playlists the user owns or collaborates on. Use it to
    avoid adding duplicates or to base recommendations on a playlist.
    """
    client, err = _open(access_token, spotify_bound_user_id)
    if err:
        return err
    pid = _id_from_ref(playlist_id, "playlist") or playlist_id.strip()
    try:
        return _fmt_tracks(client.playlist_tracks(pid, limit, offset), "No tracks found in that playlist.")
    except Exception as e:
        return f"Failed to read playlist: {_spotify_tool_error_detail(e)}"


@tool
def spotify_build_library_profile(
    access_token: _Token = None,
    spotify_bound_user_id: SpotifyBoundUserId = None,
) -> str:
    """One-call snapshot of the user's taste: current and long-term top artists, dominant genres,
    top tracks and recent listening. Start here when recommendations should be personalised."""
    client, err = _open(access_token, spotify_bound_user_id)
    if err:
        return err
    try:
        sections: list[str] = []
        genres: Counter[str] = Counter()

        def _section(title: str, fetch, fmt) -> list[dict]:
            try:
                items = fetch()
            except Exception as e:
                sections.append(f"{title}: unavailable ({_spotify_tool_error_detail(e)})")
                return []
            if items:
                sections.append(f"{title}:\n" + "\n".join(f"- {fmt(i)}" for i in items))
            return items

        def _artist_line(a: dict) -> str:
            g = ", ".join((a.get("genres") or [])[:3])
            return f"{a.get('name', '?')} ({g})" if g else a.get("name", "?")

        def _track_line(t: dict) -> str:
            return f"{t.get('name', '?')} — {', '.join(a.get('name', '') for a in t.get('artists') or [])}"

        recent_artists = _section(
            "Top artists, last 4 weeks", lambda: client.top_items("artists", "short_term", 10), _artist_line
        )
        long_artists = _section(
            "Top artists, last year", lambda: client.top_items("artists", "long_term", 10), _artist_line
        )
        for a in recent_artists + long_artists:
            genres.update(a.get("genres") or [])
        _section("Top tracks, last 6 months", lambda: client.top_items("tracks", "medium_term", 10), _track_line)
        _section("Recently played", lambda: _dedupe_tracks(client.recently_played(30))[:10], _track_line)
        if genres:
            sections.insert(0, "Dominant genres: " + ", ".join(g for g, _ in genres.most_common(8)))
        return "\n\n".join(sections) if sections else "No listening data available for this account yet."
    except Exception as e:
        return f"Failed to build profile: {_spotify_tool_error_detail(e)}"


@tool
def spotify_retrieve_taste_memory(
    query: str,
    k: int = 5,
    access_token: _Token = None,
    spotify_bound_user_id: SpotifyBoundUserId = None,
) -> str:
    """Search the user's stored long-term taste memory (optional feature) for snippets matching `query`.

    Returns nothing useful until spotify_ingest_taste_memory has been run; fall back to
    spotify_build_library_profile when it is empty or not configured.
    """
    client, err = _open(access_token, spotify_bound_user_id)
    if err:
        return err
    try:
        docs = retrieve_memory_docs(client.current_user_id(), query, k=max(1, min(k, 20)))
        if not docs:
            return "No taste memory stored yet."
        return "\n".join(f"- {d['text']} [{d['source']}]" for d in docs)
    except Exception as e:
        return f"Taste memory unavailable: {e}"


# --- Write tools -----------------------------------------------------------

@tool
def spotify_create_playlist(
    name: str,
    description: str = "",
    public: bool = False,
    access_token: _Token = None,
    spotify_bound_user_id: SpotifyBoundUserId = None,
) -> str:
    """Create a new playlist in the user's account (private unless `public` is true).

    Returns the playlist ID (for spotify_add_to_playlist) and its URL to share with the user.
    """
    client, err = _open(access_token, spotify_bound_user_id, write=True)
    if err:
        return err
    name = (name or "").strip()
    if not name:
        return "Playlist name is required."
    try:
        pl = client.create_playlist(name=name[:100], description=(description or "")[:300], public=public)
        pid = pl.get("id", "")
        url = (pl.get("external_urls") or {}).get("spotify") or (f"https://open.spotify.com/playlist/{pid}" if pid else "")
        return f"Created playlist '{name}'. ID: {pid} | URL: {url}"
    except Exception as e:
        return f"Failed to create playlist: {_spotify_tool_error_detail(e)}"


@tool
def spotify_add_to_playlist(
    playlist_id: str,
    track_uris: str,
    access_token: _Token = None,
    spotify_bound_user_id: SpotifyBoundUserId = None,
) -> str:
    """Add tracks to a playlist the user owns. Send every track in ONE call.

    `track_uris` is a comma-separated list of spotify:track:... URIs (track URLs also work).
    Duplicates within the list are removed.
    """
    client, err = _open(access_token, spotify_bound_user_id, write=True)
    if err:
        return err
    uris, bad = _track_uris(track_uris)
    if not uris:
        return "No valid track URIs provided. Expected spotify:track:<id> values."
    pid = _id_from_ref(playlist_id, "playlist") or playlist_id.strip()
    try:
        client.add_to_playlist(pid, uris)
        msg = f"Added {len(uris)} track(s) to the playlist. URL: https://open.spotify.com/playlist/{pid}"
        return f"{msg} Ignored {len(bad)} invalid value(s): {', '.join(bad[:5])}" if bad else msg
    except Exception as e:
        return f"Failed to add to playlist: {_spotify_tool_error_detail(e)}"


@tool
def spotify_save_tracks(
    track_uris: str,
    access_token: _Token = None,
    spotify_bound_user_id: SpotifyBoundUserId = None,
) -> str:
    """Save tracks to the user's Liked Songs. `track_uris` is a comma-separated list of track URIs; send all in ONE call."""
    client, err = _open(access_token, spotify_bound_user_id, write=True)
    if err:
        return err
    uris, bad = _track_uris(track_uris)
    if not uris:
        return "No valid track URIs provided. Expected spotify:track:<id> values."
    try:
        client.save_tracks(uris)
        msg = f"Saved {len(uris)} track(s) to Liked Songs."
        return f"{msg} Ignored {len(bad)} invalid value(s): {', '.join(bad[:5])}" if bad else msg
    except Exception as e:
        return f"Failed to save tracks to library: {_spotify_tool_error_detail(e)}"


@tool
def spotify_ingest_taste_memory(
    access_token: _Token = None,
    spotify_bound_user_id: SpotifyBoundUserId = None,
) -> str:
    """Store a snapshot of the user's top artists and tracks in long-term taste memory (optional feature)."""
    client, err = _open(access_token, spotify_bound_user_id, write=True)
    if err:
        return err
    try:
        docs: list[MemoryDoc] = []
        for a in client.top_items("artists", "medium_term", 20):
            genres = ", ".join((a.get("genres") or [])[:4])
            text = f"Top artist: {a.get('name', '?')}" + (f" (genres: {genres})" if genres else "")
            docs.append(MemoryDoc(source="top_artists", text=text, metadata={"uri": a.get("uri", "")}))
        for t in client.top_items("tracks", "medium_term", 20):
            artists = ", ".join(x.get("name", "") for x in t.get("artists") or [])
            docs.append(
                MemoryDoc(
                    source="top_tracks",
                    text=f"Top track: {t.get('name', '?')} by {artists}",
                    metadata={"uri": t.get("uri", "")},
                )
            )
        if not docs:
            return "No Spotify data found to ingest."
        # Always the token owner's own memory: never a caller-supplied user id.
        added = ingest_memory_docs(client.current_user_id(), docs)
        return f"Stored {added} taste-memory snippets."
    except Exception as e:
        return f"Failed to ingest taste memory: {_spotify_tool_error_detail(e)}"


# --- Registry --------------------------------------------------------------

SPOTIFY_TOOLS: list[BaseTool] = [
    spotify_search_tracks,
    spotify_search_artists,
    spotify_get_artist_tracks,
    spotify_get_artist_releases,
    spotify_discover_tracks,
    spotify_get_top_items,
    spotify_get_recently_played,
    spotify_get_saved_tracks,
    spotify_list_playlists,
    spotify_get_playlist_tracks,
    spotify_build_library_profile,
    spotify_retrieve_taste_memory,
    spotify_create_playlist,
    spotify_add_to_playlist,
    spotify_save_tracks,
    spotify_ingest_taste_memory,
]

# Tools that change the user's Spotify account or stored memory (HITL + MCP annotations).
SPOTIFY_WRITE_TOOL_NAMES = frozenset(
    {
        "spotify_create_playlist",
        "spotify_add_to_playlist",
        "spotify_save_tracks",
        "spotify_ingest_taste_memory",
    }
)


def _bind_tool(tool_obj: BaseTool, bound_token: str | None, bound_user_id: str | None) -> BaseTool:
    """Same name / description / model-facing schema, with the session's credentials injected."""

    def _run(**kwargs) -> str:
        payload = dict(kwargs)
        prev_user = get_spotify_user_context()
        if bound_user_id:
            set_spotify_user_context(bound_user_id)
            payload["spotify_bound_user_id"] = bound_user_id
        if bound_token:
            payload["access_token"] = bound_token
        try:
            out = tool_obj.invoke(payload)
            return out if isinstance(out, str) else str(out)
        finally:
            if bound_user_id:
                set_spotify_user_context(prev_user)

    return StructuredTool.from_function(
        func=_run,
        name=tool_obj.name,
        description=tool_obj.description,
        args_schema=tool_obj.tool_call_schema,
    )


def get_spotify_tools(access_token: str | None = None, user_id: str | None = None) -> list[BaseTool]:
    """Spotify tools for one agent.

    With a token and/or user id (web sessions), each tool is bound to that Spotify account so
    a call can never run against another user. Without either (CLI), the unbound tools are
    returned and rely on the request context / local OAuth fallback.
    """
    bound_token = access_token.strip() if isinstance(access_token, str) and access_token.strip() else None
    bound_user_id = user_id.strip() if isinstance(user_id, str) and user_id.strip() else None
    if not bound_token and not bound_user_id:
        return list(SPOTIFY_TOOLS)
    return [_bind_tool(t, bound_token, bound_user_id) for t in SPOTIFY_TOOLS]
