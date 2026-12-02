# TempoTrove MCP server

`src/mcp_server.py` exposes the same Spotify and music-search tools the web agent uses to any
[Model Context Protocol](https://modelcontextprotocol.io) client (Claude Desktop, Claude Code, Cursor, …).

It is **local and single-user**: it runs on your machine over stdio, signs in to Spotify once in
your browser, and stores the refresh token in `~/.tempotrove/mcp-spotify-token.json`. It does not
use, or have access to, the hosted app's user sessions.

## Setup

```bash
pip install -e ".[mcp]"
```

1. In the [Spotify Developer Dashboard](https://developer.spotify.com/dashboard), add this redirect
   URI to the app: `http://127.0.0.1:8765/callback`
   (override with `SPOTIFY_MCP_REDIRECT_URI` if that port is taken).
2. Make sure `SPOTIFY_CLIENT_ID` and `SPOTIFY_CLIENT_SECRET` are in the repo-root `.env`.
   `TAVILY_API_KEY` is optional; with it the server also offers `music_web_search`.
3. Sign in once:

   ```bash
   tempotrove-mcp --login
   ```

4. Check what the server will offer: `tempotrove-mcp --list-tools`

## Connect a client

Use the absolute path to the script inside this repo's virtualenv.

**Claude Code**

```bash
claude mcp add tempotrove -- /absolute/path/to/spotify-llm/.venv/bin/tempotrove-mcp
```

**Claude Desktop / other clients** (`mcpServers` JSON)

```json
{
  "mcpServers": {
    "tempotrove": {
      "command": "/absolute/path/to/spotify-llm/.venv/bin/tempotrove-mcp"
    }
  }
}
```

## Tools

| Tool | What it does | Writes? |
|------|--------------|---------|
| `spotify_search_tracks` | Catalog search with filters (`genre:`, `year:`, `tag:new`, `tag:hipster`) | |
| `spotify_search_artists` | Find or disambiguate artists | |
| `spotify_get_artist_tracks` | An artist's best-known tracks | |
| `spotify_get_artist_releases` | Albums and singles, newest first | |
| `spotify_discover_tracks` | Artist names in, verified tracks you haven't saved out, in one call | |
| `spotify_build_library_profile` | One-call overview of your taste | |
| `spotify_get_top_items` | Top artists or tracks for a time range | |
| `spotify_get_recently_played` | Recent listening | |
| `spotify_get_saved_tracks` | Liked Songs | |
| `spotify_list_playlists` | Your playlists | |
| `spotify_get_playlist_tracks` | Tracks in a playlist you own | |
| `spotify_retrieve_taste_memory` | Search stored taste notes (needs Supabase) | |
| `spotify_create_playlist` | Create a playlist (private by default) | yes |
| `spotify_add_to_playlist` | Add tracks to a playlist | yes |
| `spotify_save_tracks` | Add tracks to Liked Songs | yes |
| `spotify_ingest_taste_memory` | Store a taste snapshot (needs Supabase) | yes |
| `music_web_search` | Web search tuned for music (needs `TAVILY_API_KEY`) | |

Read tools are annotated `readOnlyHint`, so clients can auto-approve them and still ask before a write.
The web app's human-approval step does not apply here; your MCP client's own permission prompts do.

## Spotify API limits

The tools follow Spotify's
[February 2026 Development Mode rules](https://developer.spotify.com/documentation/web-api/tutorials/february-2026-migration-guide):
search returns at most 10 results per request (the tools page up to 30), and recommendations,
related artists, audio features, artist top tracks and popularity scores are not available.
`spotify_get_artist_tracks` and `spotify_discover_tracks` use relevance-ranked search instead.

## Settings

| Variable | Default | Purpose |
|----------|---------|---------|
| `SPOTIFY_MCP_REDIRECT_URI` | `http://127.0.0.1:8765/callback` | Redirect used by `--login` |
| `TEMPOTROVE_MCP_TOKEN_CACHE` | `~/.tempotrove/mcp-spotify-token.json` | Where the token is kept |
| `TEMPOTROVE_MCP_LOG_LEVEL` | `WARNING` | Log level (logs go to stderr) |

To sign out, delete the token file.
