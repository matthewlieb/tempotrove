"use client";

import { ChevronRightIcon } from "./Icons";

export type ToolTraceEntry =
  | {
      kind: "tool_call";
      name: string;
      args: Record<string, unknown>;
      id: string;
    }
  | {
      kind: "tool_result";
      name: string;
      tool_call_id: string;
      content: string;
    };

function isRecord(v: unknown): v is Record<string, unknown> {
  return typeof v === "object" && v !== null && !Array.isArray(v);
}

export function normalizeToolTrace(raw: unknown): ToolTraceEntry[] {
  if (!Array.isArray(raw)) return [];
  const out: ToolTraceEntry[] = [];
  for (const item of raw) {
    if (!isRecord(item)) continue;
    const kind = item.kind;
    if (kind === "tool_call" && typeof item.name === "string") {
      const args = isRecord(item.args) ? item.args : {};
      out.push({
        kind: "tool_call",
        name: item.name,
        args,
        id: typeof item.id === "string" ? item.id : "",
      });
    } else if (kind === "tool_result" && typeof item.content === "string") {
      out.push({
        kind: "tool_result",
        name: typeof item.name === "string" ? item.name : "",
        tool_call_id: typeof item.tool_call_id === "string" ? item.tool_call_id : "",
        content: item.content,
      });
    }
  }
  return out;
}

/** [while running, once finished] */
const LABELS: Record<string, [string, string]> = {
  music_web_search: ["Searching the web", "Searched the web"],
  spotify_search_tracks: ["Searching Spotify tracks", "Searched Spotify tracks"],
  spotify_search_artists: ["Looking up artists", "Looked up artists"],
  spotify_get_artist_tracks: ["Getting an artist’s tracks", "Got an artist’s tracks"],
  spotify_get_artist_top_tracks: ["Getting an artist’s tracks", "Got an artist’s tracks"],
  spotify_get_artist_releases: ["Checking recent releases", "Checked recent releases"],
  spotify_discover_tracks: ["Finding tracks you haven’t saved", "Found tracks you haven’t saved"],
  spotify_get_top_items: ["Reading your top listens", "Read your top listens"],
  spotify_get_recently_played: ["Reading your recent plays", "Read your recent plays"],
  spotify_get_saved_tracks: ["Reading your Liked Songs", "Read your Liked Songs"],
  spotify_list_playlists: ["Listing your playlists", "Listed your playlists"],
  spotify_get_playlist_tracks: ["Reading a playlist", "Read a playlist"],
  spotify_build_library_profile: ["Reading your listening profile", "Read your listening profile"],
  spotify_retrieve_taste_memory: ["Recalling your taste notes", "Recalled your taste notes"],
  spotify_ingest_taste_memory: ["Saving a taste snapshot", "Saved a taste snapshot"],
  spotify_create_playlist: ["Creating a playlist", "Created a playlist"],
  spotify_add_to_playlist: ["Adding tracks to a playlist", "Added tracks to a playlist"],
  spotify_save_tracks: ["Saving to Liked Songs", "Saved to Liked Songs"],
  write_todos: ["Planning", "Planned the steps"],
  task: ["Researching in depth", "Researched in depth"],
};

export function toolLabel(name: string, done = false): string {
  const hit = LABELS[name];
  if (hit) return hit[done ? 1 : 0];
  const plain = name.replace(/^spotify_/, "").replace(/_/g, " ");
  return plain.charAt(0).toUpperCase() + plain.slice(1);
}

function countList(v: unknown): number {
  return typeof v === "string" ? v.split(",").filter((s) => s.trim()).length : 0;
}

/** One short human-readable line for a tool call's arguments. */
export function toolDetail(name: string, args: Record<string, unknown>): string {
  const s = (k: string) => (typeof args[k] === "string" ? (args[k] as string).trim() : "");
  if (s("query")) return `“${s("query")}”`;
  if (name === "spotify_create_playlist" && s("name")) return `“${s("name")}”`;
  if (name === "spotify_add_to_playlist" || name === "spotify_save_tracks") {
    const n = countList(args.track_uris);
    return n ? `${n} track${n === 1 ? "" : "s"}` : "";
  }
  if (s("artists")) return s("artists");
  if (s("artist")) return s("artist");
  if (name === "spotify_get_top_items") {
    return [s("item_type") || "artists", s("time_range").replace("_", " ")].filter(Boolean).join(", ");
  }
  return "";
}

/** A pending approval, phrased as the action the user is agreeing to. */
export function describeAction(name: string, args: Record<string, unknown>): string {
  const n = countList(args.track_uris);
  const tracks = n ? `${n} track${n === 1 ? "" : "s"}` : "tracks";
  switch (name) {
    case "spotify_create_playlist": {
      const title = typeof args.name === "string" && args.name.trim() ? `“${args.name.trim()}”` : "a new playlist";
      return `Create ${args.public === true ? "public" : "private"} playlist ${title}`;
    }
    case "spotify_add_to_playlist":
      return `Add ${tracks} to a playlist`;
    case "spotify_save_tracks":
      return `Save ${tracks} to your Liked Songs`;
    case "spotify_ingest_taste_memory":
      return "Store a snapshot of your top artists and tracks for future recommendations";
    default:
      return toolLabel(name);
  }
}

/** Collapsed record of what a reply did, expandable for the curious. */
export function ToolSteps({ entries }: { entries: ToolTraceEntry[] }) {
  const calls = entries.filter((e): e is Extract<ToolTraceEntry, { kind: "tool_call" }> => e.kind === "tool_call");
  if (!calls.length) return null;
  const results = new Map<string, string>();
  for (const e of entries) {
    if (e.kind === "tool_result" && e.tool_call_id) results.set(e.tool_call_id, e.content);
  }
  return (
    <details className="steps">
      <summary>
        <ChevronRightIcon size={14} />
        {calls.length === 1 ? toolLabel(calls[0]!.name, true) : `${calls.length} steps`}
      </summary>
      <ol>
        {calls.map((c, i) => {
          const detail = toolDetail(c.name, c.args);
          const result = c.id ? results.get(c.id) : undefined;
          return (
            <li key={c.id || i}>
              <span className="step-title">{toolLabel(c.name, true)}</span>
              {detail ? <span className="step-detail"> · {detail}</span> : null}
              {result ? <pre className="step-result">{result}</pre> : null}
            </li>
          );
        })}
      </ol>
    </details>
  );
}
