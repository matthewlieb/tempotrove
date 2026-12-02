"""Offline tests for the Spotify tool layer (no network, no Spotify account).

Run: ``python -m pytest tests`` or ``python tests/test_spotify_tools.py``.
"""

from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import spotipy  # noqa: E402

from src.tools import spotify_tools as st  # noqa: E402

USER = "user_a"


def _tid(n: int) -> str:
    return f"{n:022d}"


def _track(n: int, name: str, artist: dict, year: str = "2025") -> dict:
    return {
        "name": name,
        "uri": f"spotify:track:{_tid(n)}",
        "artists": [artist],
        "album": {"name": f"{name} LP", "release_date": f"{year}-01-01"},
    }


NOVA = {"id": "A" * 22, "name": "Nova Kid", "genres": ["dream pop"]}
ECHO = {"id": "B" * 22, "name": "Echo Vale", "genres": []}


class FakeSp:
    """Stands in for ``spotipy.Spotify``; records every call."""

    def __init__(self, me: str = USER, new_endpoints: bool = True):
        self.me_id = me
        self.new_endpoints = new_endpoints
        self.calls: list[tuple] = []
        self.saved = {f"spotify:track:{_tid(1)}"}
        self.catalog = {
            "nova kid": (NOVA, [_track(1, "Glow", NOVA), _track(2, "Glow - Remastered", NOVA), _track(3, "Tide", NOVA)]),
            "echo vale": (ECHO, [_track(4, "Harbor", ECHO), _track(5, "Lanterns", ECHO)]),
        }

    def me(self):
        return {"id": self.me_id}

    current_user = me

    def search(self, q, limit=10, offset=0, type="track", market=None):
        self.calls.append(("search", q, type, limit, offset))
        assert limit <= 10, "Spotify rejects search limit > 10 for Development Mode apps"
        if q == "many":
            items = [_track(100 + i, f"Song {i}", NOVA) for i in range(offset, min(offset + limit, 23))]
            return {"tracks": {"items": items}}
        key = q.replace("artist:", "").replace('"', "").strip().lower()
        artist, tracks = self.catalog.get(key, (None, []))
        if type == "artist":
            return {"artists": {"items": [artist] if artist else []}}
        return {"tracks": {"items": tracks[offset : offset + limit]}}

    def artist_albums(self, artist_id, include_groups=None, limit=20):
        return {"items": []}

    def current_user_top_artists(self, limit=20, time_range="medium_term"):
        return {"items": [ECHO]}

    def _unsupported(self):
        raise spotipy.exceptions.SpotifyException(404, -1, "not found")

    def _get(self, url, args=None, payload=None, **kwargs):
        self.calls.append(("GET", url, kwargs))
        if url == "me/library/contains":
            return [u in self.saved for u in kwargs["uris"].split(",")]
        raise AssertionError(url)

    def _post(self, url, args=None, payload=None, **kwargs):
        self.calls.append(("POST", url, payload))
        if not self.new_endpoints:
            self._unsupported()
        return {"id": "P" * 22, "external_urls": {"spotify": "https://open.spotify.com/playlist/" + "P" * 22}}

    def _put(self, url, args=None, payload=None, **kwargs):
        self.calls.append(("PUT", url, kwargs))
        if not self.new_endpoints:
            self._unsupported()

    def user_playlist_create(self, user, name, public=True, description=""):
        self.calls.append(("legacy_create", user, name, public))
        return {"id": "L" * 22}

    def playlist_add_items(self, playlist_id, items):
        self.calls.append(("legacy_add", playlist_id, list(items)))

    def current_user_saved_tracks_add(self, tracks):
        self.calls.append(("legacy_save", list(tracks)))


def _install(sp: FakeSp):
    client = st.SpotifyClient.__new__(st.SpotifyClient)
    client._sp = sp
    client._auth_user_id = USER
    st._get_client = lambda access_token=None, user_id=None: (client, None)
    return client


def test_model_schema_hides_credentials():
    for t in st.SPOTIFY_TOOLS:
        props = t.tool_call_schema.model_json_schema().get("properties", {})
        assert "access_token" not in props, t.name
        assert "spotify_bound_user_id" not in props, t.name
        assert t.description.strip(), t.name


def test_write_tool_names_exist():
    names = {t.name for t in st.SPOTIFY_TOOLS}
    assert st.SPOTIFY_WRITE_TOOL_NAMES <= names
    assert len(names) == len(st.SPOTIFY_TOOLS)


def test_bound_tools_keep_schema_and_inject_user():
    sp = FakeSp()
    _install(sp)
    bound = st.get_spotify_tools(access_token="tok", user_id=USER)
    assert [t.name for t in bound] == [t.name for t in st.SPOTIFY_TOOLS]
    by_name = {t.name: t for t in bound}
    props = by_name["spotify_search_tracks"].tool_call_schema.model_json_schema()["properties"]
    assert set(props) == {"query", "limit", "offset"}
    out = by_name["spotify_search_tracks"].invoke({"query": "Nova Kid"})
    assert "Glow — Nova Kid | Glow LP (2025) | URI: spotify:track:" in out


def test_search_pages_in_blocks_of_ten():
    sp = FakeSp()
    client = _install(sp)
    items = client.search_tracks("many", limit=25)
    assert len(items) == 23  # catalog ran out on the third page
    assert [(c[3], c[4]) for c in sp.calls] == [(10, 0), (10, 10), (5, 20)]


def test_track_uri_parsing():
    a, b = _tid(1), _tid(2)
    uris, bad = st._track_uris(f"spotify:track:{a}, https://open.spotify.com/track/{b}?si=x,\n{a}, nope, spotify:album:{b}")
    assert uris == [f"spotify:track:{a}", f"spotify:track:{b}"]
    assert bad == ["nope", f"spotify:album:{b}"]


def test_discover_filters_saved_dedupes_and_reports_missing():
    sp = FakeSp()
    _install(sp)
    out = st.spotify_discover_tracks.invoke({"artists": "Nova Kid, Echo Vale, Nobody Real", "tracks_per_artist": 2})
    assert f"spotify:track:{_tid(1)}" not in out  # already in Liked Songs
    assert "Glow - Remastered" not in out  # alternate version of the same song
    assert "Tide" in out and "Harbor" in out and "Lanterns" in out
    assert "Not found on Spotify: Nobody Real" in out
    last = out.splitlines()[-1]
    assert last.startswith("All URIs: ") and len(last.split(",")) == 3


def test_discover_can_skip_familiar_artists():
    sp = FakeSp()
    _install(sp)
    out = st.spotify_discover_tracks.invoke(
        {"artists": "Nova Kid, Echo Vale", "exclude_familiar_artists": True, "exclude_saved": False}
    )
    assert "Skipped (already in the user's top artists): Echo Vale" in out
    assert "Harbor" not in out and "Glow" in out


def test_writes_use_current_endpoints():
    sp = FakeSp()
    _install(sp)
    a, b = f"spotify:track:{_tid(1)}", f"spotify:track:{_tid(2)}"
    created = st.spotify_create_playlist.invoke({"name": "Late Drive", "spotify_bound_user_id": USER})
    assert "ID: " + "P" * 22 in created and "open.spotify.com/playlist/" in created
    assert ("POST", "me/playlists", {"name": "Late Drive", "public": False, "description": ""}) in sp.calls
    added = st.spotify_add_to_playlist.invoke(
        {"playlist_id": "spotify:playlist:" + "P" * 22, "track_uris": f"{a},{b},{a}", "spotify_bound_user_id": USER}
    )
    assert added.startswith("Added 2 track(s)")
    assert ("POST", f"playlists/{'P' * 22}/items", {"uris": [a, b]}) in sp.calls
    saved = st.spotify_save_tracks.invoke({"track_uris": a, "spotify_bound_user_id": USER})
    assert saved.startswith("Saved 1 track(s)")
    assert ("PUT", "me/library", {"uris": a}) in sp.calls


def test_writes_fall_back_to_legacy_endpoints():
    sp = FakeSp(new_endpoints=False)
    _install(sp)
    a = f"spotify:track:{_tid(1)}"
    assert "ID: " + "L" * 22 in st.spotify_create_playlist.invoke({"name": "X", "spotify_bound_user_id": USER})
    st.spotify_add_to_playlist.invoke({"playlist_id": "L" * 22, "track_uris": a, "spotify_bound_user_id": USER})
    st.spotify_save_tracks.invoke({"track_uris": a, "spotify_bound_user_id": USER})
    kinds = [c[0] for c in sp.calls]
    assert "legacy_create" in kinds and "legacy_add" in kinds and "legacy_save" in kinds


def test_writes_refuse_other_accounts():
    sp = FakeSp(me="someone_else")
    _install(sp)
    out = st.spotify_create_playlist.invoke({"name": "X", "spotify_bound_user_id": USER})
    assert "mismatch" in out.lower()
    assert not any(c[0] == "POST" for c in sp.calls)


if __name__ == "__main__":
    failed = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn()
                print(f"ok    {name}")
            except Exception as e:  # noqa: BLE001
                failed += 1
                print(f"FAIL  {name}: {type(e).__name__}: {e}")
    sys.exit(1 if failed else 0)
