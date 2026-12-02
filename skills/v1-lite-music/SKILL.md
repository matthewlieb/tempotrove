---
name: v1-lite-music
description: Use for spotify-llm product behavior — discovery vs library questions, tool choice, citations, and optional /memories/ notes when long-term store is enabled.
---

# spotify-llm v1-lite (music assistant)

## When this skill applies

Use for any user question about **their Spotify library**, **playlists**, **recommendations**, **new artists**, or **music discovery**.

## Decision tree (read first)

1. **Library-only facts** (favorite artist, top artists, most played, “what do I listen to”, genres from my account): call **only** Spotify read tools (`spotify_get_top_items`, `spotify_get_recently_played`, `spotify_get_saved_tracks`, `spotify_build_library_profile`). **No** `music_web_search`. **No** writes unless the user explicitly asks in **this** message.
2. **Discovery / recommendations / “something like X” / “what’s new”**:
   - Taste-dependent and no seed given → `spotify_build_library_profile` once.
   - Pick 8–12 candidate artists (your knowledge + `music_web_search` for new or niche scenes; `spotify_search_tracks` with `genre:` / `year:` / `tag:new` filters for genre or era requests). Mostly close matches plus two or three adjacent stretches; skip artists already in the user’s profile.
   - Verify with **one** `spotify_discover_tracks` call (it also drops tracks the user already saved). Drop names it cannot find.
   - Answer with artist, one or two linked tracks (`https://open.spotify.com/track/<id>`), and a one-line reason. **Article links**: only URLs that appear in search tool results.
   - Spotify has no recommendations / related-artists / audio-features / popularity for this app — never promise them.
3. **Playlists**: create or modify when the user clearly asks **in the current turn** or clearly continues prior work (“add those”, “blend”, “put them in a playlist”, “like you said”). Reuse the **exact** artists, tracks and URIs from **your earlier assistant messages** in this thread; if a name could match more than one catalog entry, use `spotify_search_artists` or one short clarifying question before writes. One `spotify_add_to_playlist` call with all URIs. Confirm ambiguous playlist **titles** before modifying an existing playlist; `spotify_get_playlist_tracks` helps avoid duplicates.
4. **Single-turn focus**: do not start **unrelated** bonus work from old messages (no surprise extra research). Continuing an explicit playlist / discovery thread is **not** unrelated.

## Long-term memory (`/memories/`)

If the deployment routes `/memories/` to a persistent store, you **may** save stable user **preferences** (e.g. preferred genres, “always concise”) under paths like `/memories/user_preferences.txt`. **Do not** store OAuth tokens or secrets. Skip `/memories/` if not configured.

## Subagents and planning

Avoid delegating simple one-shot questions. Use `task` / heavy `write_todos` only for explicit multi-step research the user asked for.
