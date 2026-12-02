"use client";

import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";

import { ChatMarkdown } from "../components/ChatMarkdown";
import {
  ArrowRightIcon,
  BrandMark,
  ChevronDownIcon,
  CloseIcon,
  EyeIcon,
  EyeOffIcon,
  MenuIcon,
  PlusIcon,
  SendIcon,
  TrashIcon,
} from "../components/Icons";
import { ToolSteps, describeAction, normalizeToolTrace, toolLabel, type ToolTraceEntry } from "../components/ToolTrace";
import { agentApiLabel, agentApiUrl, fetchWithTimeout } from "../lib/agent-api";
import { readResponseBody } from "../lib/parse-api-response";

type ChatMsg = {
  role: "user" | "assistant" | "system";
  content: string;
  toolTrace?: ToolTraceEntry[];
};

type LlmKeyStatus = {
  byok_server_enabled?: boolean;
  has_openai?: boolean;
  has_anthropic?: boolean;
  provider?: string | null;
  /** True when Supabase row fetch failed; saving keys may still work. */
  key_status_degraded?: boolean;
};

/** When `/auth/status` omits `llm_keys` (older API) — never block the BYOK form. */
const LLM_STATUS_IF_EMBED_MISSING: LlmKeyStatus = {
  byok_server_enabled: true,
  has_openai: false,
  has_anthropic: false,
  provider: null,
};

function formatByokSaveError(res: Response, data: Record<string, unknown> | null): string {
  const d = data?.detail;
  let detailStr = "";
  if (typeof d === "string") detailStr = d;
  else if (Array.isArray(d) && d.length) {
    const first = d[0];
    if (first && typeof first === "object" && "msg" in first) {
      detailStr = String((first as { msg: unknown }).msg);
    } else {
      detailStr = JSON.stringify(d);
    }
  }
  const low = detailStr.toLowerCase();
  if (res.status === 404 || low === "not found" || low.includes("not found")) {
    return "Could not reach the save-keys route (404). Start the agent API (e.g. port 8013), check AGENT_API_URL / the /api/agent proxy, and redeploy if routes are missing.";
  }
  if (res.status === 401) return "Session expired — connect Spotify again, then save.";
  if (res.status === 503) return "BYOK is not enabled on this server (USER_LLM_KEYS_FERNET_KEY).";
  if (detailStr) return detailStr;
  return `Save failed (HTTP ${res.status}).`;
}

const T_HEALTH_MS = 15_000;
/** OAuth + cold spotipy import; must exceed proxy upstream GET timeout (90s). */
const T_AUTH_MS = 120_000;
/** Must exceed Next proxy budget for POST /chat and /chat/stream (see route.ts — 600s for chat). */
const T_CHAT_MS = 620_000;
const CHAT_SESSIONS_PREFIX = "spotify-llm-chat-sessions-v2::";
const CHAT_MESSAGES_PREFIX_SCOPED = "spotify-llm-messages-v4::";
const CHAT_ACTIVE_CONV_PREFIX = "spotify-llm-active-conv-v2::";
/** Legacy keys (pre–per-user scope) — migrated once into the active scope. */
const LEGACY_CHAT_SESSIONS_KEY = "spotify-llm-chat-sessions-v1";
const LEGACY_MESSAGES_PREFIX = "spotify-llm-messages-v3::";
const LEGACY_ACTIVE_CONV_KEY = "spotify-llm-active-conv";
const CONVERSATION_ID_KEY = "spotify-llm-conversation-id";
const FROM_ID_KEY = "spotify-llm-from-id";
const MAX_CHAT_SESSIONS = 40;
const APP_NAME = (process.env.NEXT_PUBLIC_APP_NAME || "TempoTrove").trim();

type ChatSessionMeta = { id: string; title: string; updatedAt: number };

function sessionsStorageKey(scope: string) {
  return `${CHAT_SESSIONS_PREFIX}${scope}`;
}

function chatMessagesStorageKey(scope: string, convId: string) {
  return `${CHAT_MESSAGES_PREFIX_SCOPED}${scope}::${convId}`;
}

function activeConvStorageKey(scope: string) {
  return `${CHAT_ACTIVE_CONV_PREFIX}${scope}`;
}

function normalizeSessionRows(p: unknown): ChatSessionMeta[] {
  if (!Array.isArray(p)) return [];
  return p
    .filter((x) => x && typeof (x as ChatSessionMeta).id === "string")
    .map((x) => {
      const o = x as ChatSessionMeta;
      return {
        id: o.id,
        title: typeof o.title === "string" ? o.title : "Chat",
        updatedAt: typeof o.updatedAt === "number" ? o.updatedAt : Date.now(),
      };
    });
}

/** Copy legacy global chat keys into `scope` if the scoped index is still empty. */
function migrateLegacyChatsIntoScope(scope: string): void {
  if (typeof window === "undefined") return;
  try {
    const sk = sessionsStorageKey(scope);
    if (window.localStorage.getItem(sk)) return;

    let raw = window.localStorage.getItem(LEGACY_CHAT_SESSIONS_KEY);
    if (!raw) {
      const legacyConv = window.localStorage.getItem(CONVERSATION_ID_KEY)?.trim();
      if (legacyConv) {
        const one: ChatSessionMeta = { id: legacyConv, title: "Chat", updatedAt: Date.now() };
        raw = JSON.stringify([one]);
      } else {
        return;
      }
    }
    const sessions = normalizeSessionRows(JSON.parse(raw) as unknown);
    if (!sessions.length) return;

    for (const s of sessions) {
      const oldMsg = window.localStorage.getItem(`${LEGACY_MESSAGES_PREFIX}${s.id}`);
      if (oldMsg) {
        window.localStorage.setItem(chatMessagesStorageKey(scope, s.id), oldMsg);
      }
    }
    window.localStorage.setItem(sk, JSON.stringify(sessions));
    const legacyActive = window.localStorage.getItem(LEGACY_ACTIVE_CONV_KEY)?.trim();
    if (legacyActive && sessions.some((x) => x.id === legacyActive)) {
      window.localStorage.setItem(activeConvStorageKey(scope), legacyActive);
    }
  } catch {
    /* ignore */
  }
}

function readChatSessions(scope: string): ChatSessionMeta[] {
  if (typeof window === "undefined") return [];
  try {
    migrateLegacyChatsIntoScope(scope);
    const raw = window.localStorage.getItem(sessionsStorageKey(scope));
    if (raw) {
      const sessions = normalizeSessionRows(JSON.parse(raw) as unknown);
      if (sessions.length) return sessions;
    }
  } catch {
    /* ignore */
  }
  const id = crypto.randomUUID();
  const one: ChatSessionMeta = { id, title: "New chat", updatedAt: Date.now() };
  try {
    window.localStorage.setItem(sessionsStorageKey(scope), JSON.stringify([one]));
    window.localStorage.setItem(activeConvStorageKey(scope), id);
  } catch {
    /* ignore */
  }
  return [one];
}

function writeChatSessions(scope: string, sessions: ChatSessionMeta[]) {
  try {
    window.localStorage.setItem(sessionsStorageKey(scope), JSON.stringify(sessions.slice(0, MAX_CHAT_SESSIONS)));
  } catch {
    /* ignore */
  }
}

function initialSidebarChatStateForScope(scope: string): { sessions: ChatSessionMeta[]; activeId: string } {
  if (typeof window === "undefined") {
    return { sessions: [{ id: "", title: "New chat", updatedAt: 0 }], activeId: "" };
  }
  const sessions = readChatSessions(scope);
  const active = window.localStorage.getItem(activeConvStorageKey(scope))?.trim();
  const activeId =
    (active && sessions.some((x) => x.id === active) ? active : null) || sessions[0]?.id || "";
  return { sessions, activeId };
}

const DEFAULT_SYSTEM_MESSAGE =
  "Ask for recommendations, then say things like “add those to my playlist” or “create a playlist called Discovery”.";

/** Set NEXT_PUBLIC_CHAT_STREAM=0 to use non-streaming POST /chat only. */
const USE_CHAT_STREAM = process.env.NEXT_PUBLIC_CHAT_STREAM !== "0";

function hitlActionCount(hitl: unknown): number {
  if (!hitl || typeof hitl !== "object") return 1;
  const ar = (hitl as { action_requests?: unknown }).action_requests;
  return Array.isArray(ar) && ar.length > 0 ? ar.length : 1;
}

/** Pending approvals as plain sentences ("Create private playlist “Late Drive”"). */
function hitlActions(hitl: unknown): string[] {
  const fallback = ["Make a change to your Spotify account"];
  if (!hitl || typeof hitl !== "object") return fallback;
  const ar = (hitl as { action_requests?: unknown }).action_requests;
  if (!Array.isArray(ar) || ar.length === 0) return fallback;
  return ar.map((raw) => {
    const r = (raw && typeof raw === "object" ? raw : {}) as Record<string, unknown>;
    const name = typeof r.name === "string" ? r.name : typeof r.action === "string" ? r.action : "";
    const argsRaw = r.args ?? r.arguments;
    const args = argsRaw && typeof argsRaw === "object" && !Array.isArray(argsRaw) ? (argsRaw as Record<string, unknown>) : {};
    return name ? describeAction(name, args) : fallback[0]!;
  });
}

const STARTERS_CONNECTED = [
  "Find artists like the ones I’ve had on repeat lately",
  "Up-and-coming indie acts worth hearing this year",
  "Build a late-night drive playlist from my taste",
  "What have I been listening to most this month?",
];

const STARTERS_ANON = [
  "Up-and-coming indie acts worth hearing this year",
  "Albums like Radiohead’s In Rainbows",
  "What’s happening in UK jazz right now?",
];

function parseSseChunks(buffer: string): {
  events: { event: string; data: Record<string, unknown> }[];
  rest: string;
} {
  const events: { event: string; data: Record<string, unknown> }[] = [];
  const norm = buffer.replace(/\r\n/g, "\n");
  const parts = norm.split("\n\n");
  const rest = parts.pop() ?? "";
  for (const block of parts) {
    if (!block.trim()) continue;
    let ev = "message";
    const dataLines: string[] = [];
    for (const line of block.split("\n")) {
      if (line.startsWith("event:")) ev = line.slice(6).trim();
      else if (line.startsWith("data:")) dataLines.push(line.slice(5).trimStart());
    }
    const raw = dataLines.join("\n");
    if (!raw) continue;
    try {
      events.push({ event: ev, data: JSON.parse(raw) as Record<string, unknown> });
    } catch {
      /* malformed chunk */
    }
  }
  return { events, rest };
}

export default function HomePage() {
  const [fromId] = useState(() => {
    if (typeof window === "undefined") return `web-${crypto.randomUUID()}`;
    const existing = window.localStorage.getItem(FROM_ID_KEY);
    if (existing && existing.trim()) return existing;
    const next = `web-${crypto.randomUUID()}`;
    window.localStorage.setItem(FROM_ID_KEY, next);
    return next;
  });
  const [chatSessions, setChatSessions] = useState<ChatSessionMeta[]>([]);
  const [conversationId, setConversationId] = useState("");
  const [input, setInput] = useState("");
  const [busy, setBusy] = useState(false);
  const [authBusy, setAuthBusy] = useState(false);
  const [apiReachable, setApiReachable] = useState<boolean | null>(null);
  const [spotifyUser, setSpotifyUser] = useState<{ id: string; display_name?: string } | null>(null);
  const [agentWarmup, setAgentWarmup] = useState<{ ready: boolean; prewarm: boolean } | null>(null);
  const [messages, setMessages] = useState<ChatMsg[]>([
    {
      role: "system",
      content: DEFAULT_SYSTEM_MESSAGE,
    },
  ]);
  /** Human-in-the-loop: same LangGraph thread until user approves or rejects (POST /chat/resume). */
  const [pendingHitl, setPendingHitl] = useState<Record<string, unknown> | null>(null);
  const [llmKeyStatus, setLlmKeyStatus] = useState<LlmKeyStatus | null>(null);
  /** After first `/auth/status` completes (chat sidebar keys off Spotify user id / anon). */
  const [authReady, setAuthReady] = useState(false);
  const [llmOpenaiInput, setLlmOpenaiInput] = useState("");
  const [llmAnthropicInput, setLlmAnthropicInput] = useState("");
  const [llmProviderChoice, setLlmProviderChoice] = useState<"openai" | "anthropic">("openai");
  const [llmKeysBusy, setLlmKeysBusy] = useState(false);
  const [llmKeysInlineError, setLlmKeysInlineError] = useState<string | null>(null);
  const [showLlmOpenai, setShowLlmOpenai] = useState(false);
  const [showLlmAnthropic, setShowLlmAnthropic] = useState(false);

  /** Tool currently running in a streamed turn (null once text is flowing again). */
  const [liveStatus, setLiveStatus] = useState<string | null>(null);
  /** Phone layout: sidebar is an off-canvas drawer. */
  const [drawerOpen, setDrawerOpen] = useState(false);
  const threadRef = useRef<HTMLDivElement | null>(null);
  const inputRef = useRef<HTMLTextAreaElement | null>(null);
  /** Follow new content only while the reader is already at the bottom. */
  const stickToBottom = useRef(true);

  const list = useMemo(() => messages.filter((m) => m.role !== "system"), [messages]);
  const spotifyUserLabel = useMemo(() => {
    if (!spotifyUser) return "";
    const id = (spotifyUser.id || "").trim();
    const name = (spotifyUser.display_name || "").trim();
    if (name && id && name !== id) return `${name} (@${id})`;
    return name || id || "";
  }, [spotifyUser]);
  const sortedSessions = useMemo(
    () => [...chatSessions].sort((a, b) => b.updatedAt - a.updatedAt),
    [chatSessions],
  );
  const scrollToBottom = useCallback(() => {
    stickToBottom.current = true;
    const el = threadRef.current;
    if (el) el.scrollTop = el.scrollHeight;
  }, []);

  const onThreadScroll = useCallback(() => {
    const el = threadRef.current;
    if (el) stickToBottom.current = el.scrollHeight - el.scrollTop - el.clientHeight < 80;
  }, []);

  useEffect(() => {
    const el = threadRef.current;
    if (el && stickToBottom.current) el.scrollTop = el.scrollHeight;
  }, [messages, liveStatus, busy, pendingHitl]);

  // Grow the composer with its content, up to the CSS max-height.
  useLayoutEffect(() => {
    const el = inputRef.current;
    if (!el) return;
    el.style.height = "auto";
    el.style.height = `${el.scrollHeight}px`;
  }, [input]);

  useEffect(() => {
    if (!drawerOpen) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") setDrawerOpen(false);
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [drawerOpen]);

  const storageScope = spotifyUser?.id ?? "anon";

  useEffect(() => {
    if (!authReady) return;
    const { sessions, activeId } = initialSidebarChatStateForScope(storageScope);
    setChatSessions(sessions);
    setConversationId(activeId);
  }, [authReady, storageScope]);

  const touchSession = useCallback(
    (id: string, title?: string) => {
      const scope = spotifyUser?.id ?? "anon";
      const now = Date.now();
      setChatSessions((prev) => {
        const next = prev.map((s) =>
          s.id === id
            ? { ...s, updatedAt: now, ...(title !== undefined ? { title } : {}) }
            : s,
        );
        next.sort((a, b) => b.updatedAt - a.updatedAt);
        writeChatSessions(scope, next);
        return next;
      });
    },
    [spotifyUser?.id],
  );

  const newChat = useCallback(() => {
    const scope = spotifyUser?.id ?? "anon";
    const id = crypto.randomUUID();
    const row: ChatSessionMeta = { id, title: "New chat", updatedAt: Date.now() };
    setChatSessions((prev) => {
      const next = [row, ...prev].slice(0, MAX_CHAT_SESSIONS);
      writeChatSessions(scope, next);
      return next;
    });
    setConversationId(id);
    setMessages([{ role: "system", content: DEFAULT_SYSTEM_MESSAGE }]);
    setPendingHitl(null);
    setDrawerOpen(false);
    stickToBottom.current = true;
  }, [spotifyUser?.id]);

  const selectChat = useCallback(
    (id: string) => {
      setDrawerOpen(false);
      if (id === conversationId || busy) return;
      stickToBottom.current = true;
      setConversationId(id);
      setPendingHitl(null);
    },
    [conversationId, busy],
  );

  const deleteChat = useCallback(
    (id: string, e: React.MouseEvent) => {
      e.stopPropagation();
      if (busy) return;
      const scope = spotifyUser?.id ?? "anon";
      try {
        window.localStorage.removeItem(chatMessagesStorageKey(scope, id));
      } catch {
        /* ignore */
      }
      setChatSessions((prev) => {
        const filtered = prev.filter((s) => s.id !== id);
        const sorted =
          filtered.length > 0
            ? [...filtered].sort((a, b) => b.updatedAt - a.updatedAt)
            : [{ id: crypto.randomUUID(), title: "New chat", updatedAt: Date.now() }];
        writeChatSessions(scope, sorted);
        if (id === conversationId) {
          const pick = sorted[0]!.id;
          queueMicrotask(() => {
            setConversationId(pick);
            setPendingHitl(null);
          });
        }
        return sorted;
      });
    },
    [busy, conversationId, spotifyUser?.id],
  );

  async function mergeLlmFromDedicatedEndpointQuiet() {
    try {
      const res = await fetchWithTimeout(agentApiUrl("/auth/llm-keys"), { credentials: "include" }, T_AUTH_MS);
      if (!res.ok) return;
      const j = (await res.json()) as LlmKeyStatus;
      if (j && typeof j === "object") setLlmKeyStatus(j);
    } catch {
      /* keep status from /auth/status or LLM_STATUS_IF_EMBED_MISSING */
    }
  }

  async function refreshAuthStatus(): Promise<boolean> {
    try {
      const res = await fetchWithTimeout(
        agentApiUrl("/auth/status"),
        { credentials: "include" },
        T_AUTH_MS,
      );
      const data = (await res.json()) as {
        authenticated?: boolean;
        user?: { id: string; display_name?: string } | null;
        llm_keys?: LlmKeyStatus;
      };
      if (data.authenticated && data.user) {
        setSpotifyUser(data.user);
        const keys =
          data.llm_keys && typeof data.llm_keys === "object" ? data.llm_keys : LLM_STATUS_IF_EMBED_MISSING;
        setLlmKeyStatus(keys);
        if (!data.llm_keys || typeof data.llm_keys !== "object") {
          void mergeLlmFromDedicatedEndpointQuiet();
        }
        return true;
      }
      setSpotifyUser(null);
      setLlmKeyStatus(null);
      return false;
    } catch {
      setSpotifyUser(null);
      setLlmKeyStatus(null);
      return false;
    } finally {
      setAuthReady(true);
    }
  }

  useEffect(() => {
    const p = llmKeyStatus?.provider;
    if (p === "openai" || p === "anthropic") setLlmProviderChoice(p);
  }, [llmKeyStatus?.provider]);

  useEffect(() => {
    let cancelled = false;
    const warmPoll: { id?: number } = {};

    const applyReadyPayload = (data: { agent_ready?: boolean; prewarm_enabled?: boolean }) => {
      const ready = Boolean(data.agent_ready);
      const prewarm = data.prewarm_enabled !== false;
      if (!cancelled) setAgentWarmup({ ready, prewarm });
      if (ready && warmPoll.id !== undefined) {
        window.clearInterval(warmPoll.id);
        warmPoll.id = undefined;
      }
    };

    warmPoll.id = window.setInterval(() => {
      void (async () => {
        try {
          const r = await fetchWithTimeout(agentApiUrl("/health/ready"), { credentials: "omit" }, T_HEALTH_MS);
          if (cancelled || !r.ok) return;
          const data = (await r.json()) as { agent_ready?: boolean; prewarm_enabled?: boolean };
          if (!cancelled && data.agent_ready) applyReadyPayload(data);
        } catch {
          /* ignore */
        }
      })();
    }, 4000);

    void (async () => {
      try {
        const r = await fetchWithTimeout(agentApiUrl("/health"), { credentials: "omit" }, T_HEALTH_MS);
        if (!cancelled) setApiReachable(r.ok);
      } catch {
        if (!cancelled) setApiReachable(false);
      }
    })();
    void (async () => {
      try {
        const r = await fetchWithTimeout(agentApiUrl("/health/ready"), { credentials: "omit" }, T_HEALTH_MS);
        if (cancelled || !r.ok) return;
        const data = (await r.json()) as { agent_ready?: boolean; prewarm_enabled?: boolean };
        applyReadyPayload(data);
      } catch {
        if (!cancelled) setAgentWarmup(null);
      }
    })();
    const params = new URLSearchParams(window.location.search);
    const auth = params.get("spotify_auth");
    if (auth === "success") {
      window.history.replaceState({}, "", "/");
      void (async () => {
        const waits = [0, 120, 350, 900];
        for (let i = 0; i < waits.length; i++) {
          if (waits[i]! > 0) await new Promise((r) => setTimeout(r, waits[i]));
          if (cancelled) return;
          if (await refreshAuthStatus()) return;
        }
        if (cancelled) return;
        setMessages((m) => [
          ...m,
          {
            role: "assistant",
            content:
              "Spotify returned success, but this browser still has no session cookie. " +
              "On DuckDuckGo try allowing **cookies for tempotrove.com**, set Railway **SESSION_COOKIE_SECURE=1**, " +
              "and if needed **SESSION_SAME_SITE=none** (with Secure). Or test in Chrome/Safari.",
          },
        ]);
      })();
    } else {
      void refreshAuthStatus();
      if (auth === "allowlist") {
        window.history.replaceState({}, "", "/");
        setMessages((m) => [
          ...m,
          {
            role: "assistant",
            content:
              "Spotify let you click **Agree**, but then blocked account access because this app is in " +
              "**Development mode**. The owner must add your **Spotify email** (the one you use to log into Spotify) " +
              "under [Spotify Developer Dashboard](https://developer.spotify.com/dashboard) → your app → " +
              "Settings → **Users Management** (up to 5 users). After you’re added, try **Connect Spotify** again. " +
              "Details: https://developer.spotify.com/documentation/web-api/concepts/quota-modes",
          },
        ]);
      } else if (auth === "error") {
        window.history.replaceState({}, "", "/");
        setMessages((m) => [
          ...m,
          {
            role: "assistant",
            content:
              "Spotify login did not complete (state or token exchange failed, or cookies were blocked). " +
              "Try again in **Chrome or Safari**, turn off strict tracking blocking for this site, " +
              "and ensure the API has **SESSION_SECRET** and **SESSION_COOKIE_SECURE=1** on Railway. " +
              "If it **worked on the Spotify page** but you’re still not connected, check **Users Management** " +
              "allowlist (Development mode can return 403 on `/me` after you agree). " +
              "If it keeps failing, check Railway logs for `/auth/callback`.",
          },
        ]);
      }
    }
    return () => {
      cancelled = true;
      if (warmPoll.id !== undefined) window.clearInterval(warmPoll.id);
    };
    // Mount-only bootstrap (health + auth); listing refreshAuthStatus would re-run on every render.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  useEffect(() => {
    if (!conversationId || !authReady) return;
    const scope = spotifyUser?.id ?? "anon";
    try {
      window.localStorage.setItem(activeConvStorageKey(scope), conversationId);
    } catch {
      /* ignore */
    }
  }, [conversationId, authReady, spotifyUser?.id]);

  useLayoutEffect(() => {
    if (!conversationId || !authReady) return;
    const scope = spotifyUser?.id ?? "anon";
    try {
      window.localStorage.removeItem("spotify-llm-chat-v1");
      const raw = window.localStorage.getItem(chatMessagesStorageKey(scope, conversationId));
      if (!raw) {
        setMessages([{ role: "system", content: DEFAULT_SYSTEM_MESSAGE }]);
        return;
      }
      const parsed = JSON.parse(raw) as ChatMsg[];
      if (!Array.isArray(parsed)) {
        setMessages([{ role: "system", content: DEFAULT_SYSTEM_MESSAGE }]);
        return;
      }
      const cleaned = parsed.filter(
        (m) => m && (m.role === "system" || m.role === "assistant" || m.role === "user") && typeof m.content === "string",
      );
      if (!cleaned.length) {
        setMessages([{ role: "system", content: DEFAULT_SYSTEM_MESSAGE }]);
        return;
      }
      const hasSystem = cleaned.some((m) => m.role === "system");
      setMessages(hasSystem ? cleaned : [{ role: "system", content: DEFAULT_SYSTEM_MESSAGE }, ...cleaned]);
    } catch {
      setMessages([{ role: "system", content: DEFAULT_SYSTEM_MESSAGE }]);
    }
  }, [conversationId, authReady, spotifyUser?.id]);

  useEffect(() => {
    if (!conversationId || !authReady) return;
    const scope = spotifyUser?.id ?? "anon";
    try {
      const slim = messages.map((m) => ({ role: m.role, content: m.content }));
      window.localStorage.setItem(chatMessagesStorageKey(scope, conversationId), JSON.stringify(slim));
    } catch {
      /* ignore */
    }
  }, [messages, conversationId, authReady, spotifyUser?.id]);

  async function connectSpotify() {
    setAuthBusy(true);
    try {
      const res = await fetchWithTimeout(
        agentApiUrl("/auth/spotify"),
        { credentials: "include" },
        T_AUTH_MS,
      );
      const parsed = await readResponseBody(res);
      const data = (parsed.json ? parsed.data : null) as { auth_url?: string; error?: string } | null;
      if (!res.ok) {
        const hint =
          typeof data?.error === "string"
            ? data.error
            : parsed.raw.trim().slice(0, 400) || `HTTP ${res.status}`;
        setMessages((m) => [
          ...m,
          {
            role: "assistant",
            content:
              `Spotify login failed (${res.status}): ${hint}\n\n` +
              `Check API logs, SPOTIFY_CLIENT_ID/SECRET, and that uvicorn is running.`,
          },
        ]);
        return;
      }
      if (data?.auth_url) {
        window.location.href = data.auth_url;
      } else {
        setMessages((m) => [
          ...m,
          {
            role: "assistant",
            content:
              "Could not start Spotify login (no auth_url in response). Check API /auth/spotify and Spotify app settings.",
          },
        ]);
      }
    } catch (e) {
      const msg = e instanceof Error ? e.message : String(e);
      const isAbort =
        e instanceof DOMException
          ? e.name === "AbortError" || e.name === "TimeoutError"
          : /abort|timeout/i.test(msg);
      setMessages((m) => [
        ...m,
        {
          role: "assistant",
          content:
            `Spotify login error: ${msg}` +
            (isAbort ? "\n\nThe request timed out or was cancelled — try again in a normal browser window." : ""),
        },
      ]);
    } finally {
      setAuthBusy(false);
    }
  }

  async function saveLlmKeys() {
    if (!spotifyUser || llmKeysBusy) return;
    const o = llmOpenaiInput.trim();
    const a = llmAnthropicInput.trim();
    if (!o && !a) return;
    const body: Record<string, string> = {};
    if (o) body.openai_key = o;
    if (a) body.anthropic_key = a;
    if (o && a) body.provider = llmProviderChoice;
    setLlmKeysBusy(true);
    setLlmKeysInlineError(null);
    try {
      const res = await fetchWithTimeout(
        agentApiUrl("/auth/llm-keys"),
        {
          method: "POST",
          credentials: "include",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(body),
        },
        T_AUTH_MS,
      );
      const data = (await res.json().catch(() => null)) as Record<string, unknown> | null;
      if (!res.ok) {
        setLlmKeysInlineError(formatByokSaveError(res, data));
        return;
      }
      setLlmOpenaiInput("");
      setLlmAnthropicInput("");
      setLlmKeysInlineError(null);
      if (data && typeof data === "object" && "byok_server_enabled" in data) {
        setLlmKeyStatus(data as LlmKeyStatus);
      } else {
        void refreshAuthStatus();
      }
    } catch (e) {
      const msg = e instanceof Error ? e.message : String(e);
      setLlmKeysInlineError(msg);
    } finally {
      setLlmKeysBusy(false);
    }
  }

  async function clearLlmKeys() {
    if (!spotifyUser || llmKeysBusy) return;
    setLlmKeysBusy(true);
    setLlmKeysInlineError(null);
    try {
      const res = await fetchWithTimeout(
        agentApiUrl("/auth/llm-keys"),
        {
          method: "POST",
          credentials: "include",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ openai_key: "", anthropic_key: "" }),
        },
        T_AUTH_MS,
      );
      const data = (await res.json().catch(() => null)) as Record<string, unknown> | LlmKeyStatus | null;
      if (res.ok && data && typeof data === "object" && "byok_server_enabled" in data) {
        setLlmKeyStatus(data as LlmKeyStatus);
        setLlmKeysInlineError(null);
      } else if (!res.ok) {
        setLlmKeysInlineError(formatByokSaveError(res, data && typeof data === "object" ? data : null));
      } else {
        void refreshAuthStatus();
      }
    } catch (e) {
      setLlmKeysInlineError(e instanceof Error ? e.message : String(e));
    } finally {
      setLlmKeysBusy(false);
    }
  }

  async function logoutSpotify() {
    setAuthBusy(true);
    try {
      await fetchWithTimeout(agentApiUrl("/auth/logout"), { method: "POST", credentials: "include" }, T_AUTH_MS);
      setSpotifyUser(null);
      setLlmKeyStatus(null);
    } catch {
      setSpotifyUser(null);
      setLlmKeyStatus(null);
    } finally {
      setAuthBusy(false);
    }
  }

  async function sendHitlResume(kind: "approve" | "reject") {
    if (!pendingHitl || busy) return;
    const n = hitlActionCount(pendingHitl);
    const decisions = Array.from({ length: n }, () => ({ type: kind }));
    const requestId = crypto.randomUUID();
    setBusy(true);
    try {
      const res = await fetchWithTimeout(
        agentApiUrl("/chat/resume"),
        {
          method: "POST",
          headers: { "Content-Type": "application/json", "x-request-id": requestId },
          credentials: "include",
          body: JSON.stringify({
            from: fromId,
            conversation_id: conversationId,
            spotify_user_id: spotifyUser?.id,
            decisions,
          }),
        },
        T_CHAT_MS,
      );
      const parsed = await readResponseBody(res);
      if (!parsed.json || parsed.data === null || typeof parsed.data !== "object") {
        setMessages((m) => [
          ...m,
          {
            role: "assistant",
            content: `Could not parse resume response (${agentApiLabel()}). request_id=${requestId}`,
          },
        ]);
        return;
      }
      const data = parsed.data as {
        reply?: string;
        error?: boolean;
        tool_trace?: unknown;
        hitl_pending?: boolean;
        hitl?: unknown;
      };
      const reply = typeof data.reply === "string" ? data.reply : "(no reply)";
      if (data.hitl_pending && data.hitl && typeof data.hitl === "object") {
        setPendingHitl(data.hitl as Record<string, unknown>);
      } else {
        setPendingHitl(null);
      }
      setMessages((m) => [...m, { role: "assistant", content: reply, toolTrace: normalizeToolTrace(data.tool_trace) }]);
    } catch (e) {
      const msg = e instanceof Error ? e.message : String(e);
      setMessages((m) => [
        ...m,
        {
          role: "assistant",
          content: `Resume error (${agentApiLabel()}).\n\n${msg}\n\nrequest_id=${requestId}`,
        },
      ]);
    } finally {
      touchSession(conversationId);
      setBusy(false);
      setLiveStatus(null);
    }
  }

  async function send(preset?: string) {
    const body = (preset ?? input).trim();
    if (!body || busy) return;
    if (pendingHitl) {
      setMessages((m) => [
        ...m,
        {
          role: "assistant",
          content:
            "There’s a change waiting for your OK. Choose **Approve** or **Don’t do it** above the message box first.",
        },
      ]);
      return;
    }
    const requestId = crypto.randomUUID();
    setInput("");
    setBusy(true);
    scrollToBottom();
    setMessages((m) => [...m, { role: "user", content: body }]);
    setChatSessions((prev) => {
      const next = prev.map((s) => {
        if (s.id !== conversationId) return s;
        const t = body.trim();
        const nextTitle =
          s.title === "New chat" || s.title === "Chat"
            ? `${t.slice(0, 44)}${t.length > 44 ? "…" : ""}` || "Chat"
            : s.title;
        return { ...s, title: nextTitle, updatedAt: Date.now() };
      });
      next.sort((a, b) => b.updatedAt - a.updatedAt);
      writeChatSessions(spotifyUser?.id ?? "anon", next);
      return next;
    });

    const failAssistant = (text: string) => {
      setMessages((m) => [...m, { role: "assistant", content: text }]);
    };

    try {
      if (USE_CHAT_STREAM) {
        const ctrl = new AbortController();
        const timer = window.setTimeout(() => {
          try {
            ctrl.abort(new DOMException(`Request timed out after ${T_CHAT_MS}ms`, "TimeoutError"));
          } catch {
            ctrl.abort();
          }
        }, T_CHAT_MS);
        let res: Response;
        try {
          res = await fetch(agentApiUrl("/chat/stream"), {
            method: "POST",
            headers: { "Content-Type": "application/json", "x-request-id": requestId },
            credentials: "include",
            body: JSON.stringify({
              from: fromId,
              body,
              conversation_id: conversationId,
              spotify_user_id: spotifyUser?.id,
            }),
            signal: ctrl.signal,
          });
        } finally {
          window.clearTimeout(timer);
        }
        if (!res.ok || !res.body) {
          const t = await res.text();
          failAssistant(
            `Stream error (${agentApiLabel()}).\nHTTP ${res.status}.\n${t.slice(0, 400)}…\nrequest_id=${requestId}`,
          );
          return;
        }
        let assistantText = "";
        setMessages((m) => [...m, { role: "assistant", content: "" }]);
        const reader = res.body.getReader();
        const dec = new TextDecoder();
        let buf = "";
        let gotDone = false;
        while (true) {
          const { done, value } = await reader.read();
          if (done) break;
          buf += dec.decode(value, { stream: true });
          const { events, rest } = parseSseChunks(buf);
          buf = rest;
          for (const { event, data } of events) {
            if (event === "token" && typeof data.text === "string" && data.text) {
              assistantText += data.text;
              setLiveStatus(null);
              setMessages((m) => {
                const copy = [...m];
                const last = copy.length - 1;
                if (copy[last]?.role === "assistant") {
                  copy[last] = { role: "assistant", content: assistantText };
                }
                return copy;
              });
            } else if (event === "tool" && typeof data.name === "string") {
              setLiveStatus(data.name);
            } else if (event === "done") {
              gotDone = true;
              const serverRaw = typeof data.reply === "string" ? data.reply : "";
              const serverTrim = serverRaw.trim();
              const localTrim = assistantText.trim();
              // Server can emit "(no reply)" while tokens already arrived (checkpoint lag). Never wipe UI text.
              const reply =
                serverTrim && serverTrim !== "(no reply)"
                  ? serverRaw
                  : localTrim || serverRaw || "(no reply)";
              assistantText = reply;
              const doneTrace = normalizeToolTrace(data.tool_trace);
              setLiveStatus(null);
              if (data.hitl_pending && data.hitl && typeof data.hitl === "object") {
                setPendingHitl(data.hitl as Record<string, unknown>);
              } else {
                setPendingHitl(null);
              }
              setMessages((m) => {
                const copy = [...m];
                const last = copy.length - 1;
                if (copy[last]?.role === "assistant") {
                  copy[last] = { role: "assistant", content: reply, toolTrace: doneTrace };
                }
                return copy;
              });
            } else if (event === "error") {
              const msg = typeof data.message === "string" ? data.message : "Stream error";
              setMessages((m) => {
                const copy = [...m];
                const last = copy.length - 1;
                if (copy[last]?.role === "assistant") {
                  copy[last] = { role: "assistant", content: `Error: ${msg}\n\nrequest_id=${requestId}` };
                  return copy;
                }
                return [...copy, { role: "assistant", content: `Error: ${msg}\n\nrequest_id=${requestId}` }];
              });
              return;
            }
          }
        }
        if (!gotDone && !assistantText) {
          // The stream closed without a reply or an error event: never leave an empty bubble.
          const lost = `No reply came back from the server. Please try again.\n\nrequest_id=${requestId}`;
          setMessages((m) => {
            const copy = [...m];
            const last = copy.length - 1;
            if (copy[last]?.role === "assistant" && !copy[last].content) {
              copy[last] = { role: "assistant", content: lost };
              return copy;
            }
            return [...copy, { role: "assistant", content: lost }];
          });
        }
        if (!gotDone && assistantText) {
          setMessages((m) => {
            const copy = [...m];
            const last = copy.length - 1;
            if (copy[last]?.role === "assistant") {
              copy[last] = { role: "assistant", content: assistantText };
            }
            return copy;
          });
        }
        return;
      }

      const res = await fetchWithTimeout(
        agentApiUrl("/chat"),
        {
          method: "POST",
          headers: { "Content-Type": "application/json", "x-request-id": requestId },
          credentials: "include",
          body: JSON.stringify({
            from: fromId,
            body,
            conversation_id: conversationId,
            spotify_user_id: spotifyUser?.id,
          }),
        },
        T_CHAT_MS,
      );
      const parsed = await readResponseBody(res);
      if (!parsed.json || parsed.data === null || typeof parsed.data !== "object") {
        const snippet = parsed.raw.trim().slice(0, 280);
        failAssistant(
          `Error calling ${agentApiLabel()}.\n\n` +
            `HTTP ${res.status}. Response was not JSON.\n` +
            (snippet ? `${snippet}${parsed.raw.length > 280 ? "…" : ""}` : "(empty body)") +
            `\nrequest_id=${requestId}`,
        );
        return;
      }
      const data = parsed.data as {
        reply?: string;
        error?: boolean;
        tool_trace?: unknown;
        hitl_pending?: boolean;
        hitl?: unknown;
      };
      const reply = typeof data.reply === "string" ? data.reply : "(no reply)";
      if (data.hitl_pending && data.hitl && typeof data.hitl === "object") {
        setPendingHitl(data.hitl as Record<string, unknown>);
      } else {
        setPendingHitl(null);
      }
      setMessages((m) => [...m, { role: "assistant", content: reply, toolTrace: normalizeToolTrace(data.tool_trace) }]);
    } catch (e) {
      const msg = e instanceof Error ? e.message : String(e);
      const streamHint =
        /failed to fetch/i.test(msg) && USE_CHAT_STREAM
          ? "\n\nStreaming often surfaces this if the API drops the connection mid-response. Try `NEXT_PUBLIC_CHAT_STREAM=0` in `apps/web/.env.local` (JSON `/chat`), or confirm `curl -sS http://127.0.0.1:8013/health` and watch the API log for tracebacks."
          : /failed to fetch/i.test(msg)
            ? "\n\nConfirm the API is up: `curl -sS http://127.0.0.1:8013/health` and that `AGENT_API_URL` in `apps/web/.env.local` matches."
            : "";
      failAssistant(
        `Error calling ${agentApiLabel()}.\n\n${msg}${streamHint}\n\nrequest_id=${requestId}`,
      );
    } finally {
      touchSession(conversationId);
      setBusy(false);
      setLiveStatus(null);
    }
  }

  const activeTitle = chatSessions.find((s) => s.id === conversationId)?.title ?? "New chat";
  const lastMsg = list[list.length - 1];
  const awaitingText = busy && !(lastMsg?.role === "assistant" && lastMsg.content);
  const activityLabel = liveStatus ? toolLabel(liveStatus) : awaitingText ? "Thinking" : "";
  const activity = busy && activityLabel ? (
    <div className="activity" role="status">
      <span className="bars" aria-hidden>
        <i />
        <i />
        <i />
      </span>
      {activityLabel}…
    </div>
  ) : null;
  const pendingActions = hitlActions(pendingHitl);
  const keysSaved = Boolean(llmKeyStatus?.has_openai || llmKeyStatus?.has_anthropic);
  const canSend = !busy && !pendingHitl && Boolean(input.trim());

  return (
    <div className="app" data-drawer={drawerOpen ? "open" : "closed"}>
      <button type="button" className="scrim" aria-label="Close menu" tabIndex={-1} onClick={() => setDrawerOpen(false)} />

      <aside className="sidebar" id="sidebar" aria-label="Chats and account">
        <div className="sidebar-head">
          <div className="brand">
            <BrandMark className="brand-mark" />
            {APP_NAME}
          </div>
          <button type="button" className="icon-btn sidebar-close" aria-label="Close menu" onClick={() => setDrawerOpen(false)}>
            <CloseIcon />
          </button>
        </div>

        <button type="button" className="btn btn-block" onClick={() => newChat()} disabled={busy}>
          <PlusIcon size={18} />
          New chat
        </button>

        <nav className="chats" aria-label="Chats">
          <h2 className="section-label">Chats</h2>
          <ul className="chat-list">
            {sortedSessions.map((s) => {
              const active = s.id === conversationId;
              return (
                <li key={s.id} className="chat-row" data-active={active}>
                  <button
                    type="button"
                    className="chat-open"
                    aria-current={active ? "page" : undefined}
                    disabled={busy && !active}
                    onClick={() => selectChat(s.id)}
                  >
                    {s.title}
                  </button>
                  <button
                    type="button"
                    className="icon-btn chat-delete"
                    aria-label={`Delete chat: ${s.title}`}
                    onClick={(e) => deleteChat(s.id, e)}
                    disabled={busy}
                  >
                    <TrashIcon size={16} />
                  </button>
                </li>
              );
            })}
          </ul>
        </nav>

        <div className="sidebar-foot">
          {spotifyUser ? (
            <div className="account">
              <span className="avatar" aria-hidden>
                {(spotifyUser.display_name || spotifyUser.id || "?").trim().charAt(0).toUpperCase()}
              </span>
              <span className="account-name" title={spotifyUserLabel}>
                {spotifyUser.display_name?.trim() || spotifyUser.id}
                <span className="account-sub">Spotify connected</span>
              </span>
              <button type="button" className="btn btn-sm" onClick={() => void logoutSpotify()} disabled={authBusy}>
                Log out
              </button>
            </div>
          ) : (
            <button type="button" className="btn btn-primary btn-block" onClick={() => void connectSpotify()} disabled={authBusy}>
              {authBusy ? "Connecting…" : "Connect Spotify"}
            </button>
          )}

          <details className="keys">
            <summary>
              <span>Your AI key{keysSaved ? " · saved" : ""}</span>
              <ChevronDownIcon size={16} />
            </summary>
            <div className="keys-body">
              {!spotifyUser ? (
                <p className="hint">Connect Spotify first, then you can save your own OpenAI or Anthropic key. Keys are encrypted on the server.</p>
              ) : llmKeyStatus == null ? (
                <p className="hint">Loading…</p>
              ) : !llmKeyStatus.byok_server_enabled ? (
                <p className="hint hint-warn">
                  This server isn’t set up to store personal keys (the operator sets <code>USER_LLM_KEYS_FERNET_KEY</code>).
                </p>
              ) : (
                <>
                  <p className="hint">
                    Optional. Use your own key instead of the shared one. OpenAI {llmKeyStatus.has_openai ? "saved" : "not set"},
                    Anthropic {llmKeyStatus.has_anthropic ? "saved" : "not set"}
                    {llmKeyStatus.has_openai && llmKeyStatus.has_anthropic && llmKeyStatus.provider
                      ? `; using ${llmKeyStatus.provider === "anthropic" ? "Anthropic" : "OpenAI"}.`
                      : "."}
                  </p>
                  <KeyField
                    label="OpenAI API key"
                    placeholder={llmKeyStatus.has_openai ? "Replace OpenAI key" : "OpenAI key (sk-…)"}
                    value={llmOpenaiInput}
                    shown={showLlmOpenai}
                    onToggle={() => setShowLlmOpenai((v) => !v)}
                    onChange={(v) => {
                      setLlmOpenaiInput(v);
                      setLlmKeysInlineError(null);
                    }}
                  />
                  <KeyField
                    label="Anthropic API key"
                    placeholder={llmKeyStatus.has_anthropic ? "Replace Anthropic key" : "Anthropic key (sk-ant-…)"}
                    value={llmAnthropicInput}
                    shown={showLlmAnthropic}
                    onToggle={() => setShowLlmAnthropic((v) => !v)}
                    onChange={(v) => {
                      setLlmAnthropicInput(v);
                      setLlmKeysInlineError(null);
                    }}
                  />
                  {llmOpenaiInput.trim() && llmAnthropicInput.trim() ? (
                    <label className="hint">
                      Which one should chat use?
                      <select
                        className="input"
                        style={{ width: "100%", marginTop: 6 }}
                        value={llmProviderChoice}
                        onChange={(e) => setLlmProviderChoice(e.target.value as "openai" | "anthropic")}
                      >
                        <option value="openai">OpenAI</option>
                        <option value="anthropic">Anthropic</option>
                      </select>
                    </label>
                  ) : null}
                  {llmKeysInlineError ? (
                    <p className="hint hint-danger" role="alert">
                      {llmKeysInlineError}
                    </p>
                  ) : null}
                  <div className="row">
                    <button
                      type="button"
                      className="btn btn-sm btn-primary"
                      disabled={llmKeysBusy || (!llmOpenaiInput.trim() && !llmAnthropicInput.trim())}
                      onClick={() => void saveLlmKeys()}
                    >
                      {llmKeysBusy ? "Saving…" : "Save key"}
                    </button>
                    {keysSaved ? (
                      <button type="button" className="btn btn-sm btn-danger" disabled={llmKeysBusy} onClick={() => void clearLlmKeys()}>
                        Remove saved keys
                      </button>
                    ) : null}
                  </div>
                </>
              )}
            </div>
          </details>
        </div>
      </aside>

      <main className="main">
        <header className="topbar">
          <button
            type="button"
            className="icon-btn"
            aria-label="Open menu"
            aria-controls="sidebar"
            aria-expanded={drawerOpen}
            onClick={() => setDrawerOpen(true)}
          >
            <MenuIcon />
          </button>
          <div className="topbar-title">{list.length ? activeTitle : APP_NAME}</div>
          <button type="button" className="icon-btn" aria-label="New chat" onClick={() => newChat()} disabled={busy}>
            <PlusIcon />
          </button>
        </header>

        {apiReachable === false ? (
          <div className="banner banner-danger" role="alert">
            TempoTrove can’t reach its server right now. Check your connection and try again in a minute.
          </div>
        ) : agentWarmup?.prewarm && agentWarmup.ready === false ? (
          <div className="banner" role="status">
            Warming up — your first reply may take a little longer.
          </div>
        ) : null}

        <div className="thread" ref={threadRef} onScroll={onThreadScroll}>
          <div className="thread-inner">
            {list.length === 0 ? (
              <section className="welcome">
                <h1>What do you want to hear?</h1>
                <p>
                  {spotifyUser
                    ? "Ask for something new, something like an artist you love, or a playlist for a mood. I’ll check your library so the picks are new to you."
                    : "Connect Spotify and I can learn your taste, find music you haven’t saved yet, and build playlists in your account."}
                </p>
                {!spotifyUser && authReady ? (
                  <p>
                    <button type="button" className="btn btn-primary" onClick={() => void connectSpotify()} disabled={authBusy}>
                      {authBusy ? "Connecting…" : "Connect Spotify"}
                    </button>
                  </p>
                ) : null}
                <ul className="starters">
                  {(spotifyUser ? STARTERS_CONNECTED : STARTERS_ANON).map((text) => (
                    <li key={text}>
                      <button type="button" className="starter" disabled={busy} onClick={() => void send(text)}>
                        {text}
                        <ArrowRightIcon size={18} />
                      </button>
                    </li>
                  ))}
                </ul>
              </section>
            ) : (
              list.map((m, i) => {
                const last = i === list.length - 1;
                if (m.role === "user") {
                  return (
                    <div key={i} className={`msg msg-user${last ? " msg-enter" : ""}`}>
                      <div className="bubble">{m.content}</div>
                    </div>
                  );
                }
                return (
                  <div key={i} className="msg msg-assistant">
                    {m.content ? <ChatMarkdown text={m.content} /> : null}
                    {last ? activity : null}
                    {m.toolTrace?.length && !(last && busy) ? <ToolSteps entries={m.toolTrace} /> : null}
                  </div>
                );
              })
            )}
            {activity && lastMsg?.role !== "assistant" ? <div className="msg msg-assistant msg-enter">{activity}</div> : null}
          </div>
        </div>

        <div className="dock">
          <div className="dock-inner">
            {pendingHitl ? (
              <section className="approval" aria-live="polite">
                <h2>Approve this change to your Spotify?</h2>
                <ul>
                  {pendingActions.map((a, i) => (
                    <li key={i}>{a}</li>
                  ))}
                </ul>
                <div className="row">
                  <button type="button" className="btn btn-primary" onClick={() => void sendHitlResume("approve")} disabled={busy}>
                    Approve
                  </button>
                  <button type="button" className="btn" onClick={() => void sendHitlResume("reject")} disabled={busy}>
                    Don’t do it
                  </button>
                </div>
              </section>
            ) : null}
            <form
              className="composer"
              onSubmit={(e) => {
                e.preventDefault();
                void send();
              }}
            >
              <label className="sr-only" htmlFor="composer-input">
                Message
              </label>
              <textarea
                id="composer-input"
                ref={inputRef}
                rows={1}
                value={input}
                enterKeyHint="send"
                placeholder={pendingHitl ? "Approve or decline above to continue" : "Ask for music, a mood, or a playlist"}
                disabled={Boolean(pendingHitl)}
                onChange={(e) => setInput(e.target.value)}
                onKeyDown={(e) => {
                  if (e.key === "Enter" && !e.shiftKey && !e.nativeEvent.isComposing) {
                    e.preventDefault();
                    void send();
                  }
                }}
              />
              <button type="submit" className="send" aria-label="Send message" disabled={!canSend}>
                <SendIcon />
              </button>
            </form>
          </div>
        </div>
      </main>
    </div>
  );
}

function KeyField({
  label,
  placeholder,
  value,
  shown,
  onToggle,
  onChange,
}: {
  label: string;
  placeholder: string;
  value: string;
  shown: boolean;
  onToggle: () => void;
  onChange: (value: string) => void;
}) {
  return (
    <div className="field">
      <input
        className="input"
        type={shown ? "text" : "password"}
        aria-label={label}
        autoComplete="off"
        autoCapitalize="off"
        spellCheck={false}
        value={value}
        placeholder={placeholder}
        onChange={(e) => onChange(e.target.value)}
      />
      <button type="button" className="icon-btn" aria-label={shown ? `Hide ${label}` : `Show ${label}`} onClick={onToggle}>
        {shown ? <EyeOffIcon size={18} /> : <EyeIcon size={18} />}
      </button>
    </div>
  );
}
