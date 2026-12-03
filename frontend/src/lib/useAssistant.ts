"use client";

import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { type AudioEngine, getAudioEngine, type MicFrame } from "@/lib/audio";
import { type HelpArticle, wsUrl } from "@/lib/api";
import { EnergyVad } from "@/lib/vad";
import { type ConnectionStatus, type ServerEvent, WsClient } from "@/lib/wsClient";

export type AssistantState = "idle" | "listening" | "transcribing" | "thinking" | "speaking";

export type ApprovalState = "pending" | "approved" | "rejected" | "expired" | "executed" | "failed";

export type CitationSource = { n: number; doc_id: string; title: string; where: string; snippet: string };

export type FeedItem =
  | { kind: "user"; id: string; text: string; typed?: boolean; pending?: boolean }
  | { kind: "assistant"; id: string; text: string; done: boolean; interrupted?: boolean }
  | { kind: "snapshot"; id: string; url: string }
  | { kind: "tool"; id: string; name: string; status: string; summary: string }
  | { kind: "data"; id: string; name: string; content: string }
  | {
      kind: "approval";
      id: string;
      label: string;
      summary: string;
      params: Record<string, unknown>;
      expiresAt: string;
      state: ApprovalState;
      /** nobody answered while the conversation waited, so it sits in the Approvals inbox until it expires */
      parked?: boolean;
      /** what happened after approval (the tool's result, or why it failed) */
      result?: string;
      note?: string;
    }
  | { kind: "media"; id: string; mediaKind: "image" | "video"; url: string; prompt?: string; model?: string }
  | { kind: "video_job"; id: string; status: string; prompt?: string; error?: string }
  | { kind: "help"; id: string; topic: string; articles: HelpArticle[] }
  | { kind: "citations"; id: string; query: string; sources: CitationSource[] }
  | { kind: "table"; id: string; title: string; sql: string; columns: string[]; rows: (string | number | boolean | null)[][]; truncated: boolean; note?: string; warn?: boolean; findings?: string[] }
  | { kind: "notice"; id: string; text: string }
  | { kind: "error"; id: string; message: string };

export type Budget = { tokens_used: number; token_limit: number; cost_used_usd: number; cost_limit_usd: number };

export type VoicePrefs = { tts: boolean; voice: string; language: string };

const PREFS_KEY = "ephimerai.voicePrefs";
const PREROLL_FRAMES = 15; // 300 ms of audio before the VAD fired
const MIN_PTT_MS = 300;

function loadPrefs(): VoicePrefs {
  const fallback: VoicePrefs = { tts: true, voice: "", language: "" };
  try {
    return { ...fallback, ...JSON.parse(localStorage.getItem(PREFS_KEY) || "{}") };
  } catch {
    return fallback;
  }
}

let localId = 0;
const ROLE_KEY = "ephimerai.role";
const nextId = (prefix: string) => `${prefix}-${Date.now()}-${localId++}`;

export type RoleInfo = { id: string; name: string; icon: string; department: string; description: string; examples: string[]; sensitivity: string };

export function useAssistant() {
  const [connection, setConnection] = useState<ConnectionStatus>("connecting");
  const [state, setState] = useState<AssistantState>("idle");
  const [feed, setFeed] = useState<FeedItem[]>([]);
  const [budget, setBudget] = useState<Budget>();
  const [tools, setTools] = useState<string[]>([]);
  const [roles, setRoles] = useState<RoleInfo[]>([]);
  const [role, setRole] = useState<RoleInfo | null>(null);
  const [localOnly, setLocalOnly] = useState(false);
  const [roleMode, setRoleMode] = useState<"auto" | "manual">("manual");
  const [connected, setConnected] = useState<string[]>([]);
  const [providers, setProviders] = useState<Record<string, string[]>>({});
  const [vadOn, setVadOn] = useState(false);
  const [recording, setRecording] = useState(false);
  const [micError, setMicError] = useState<string>();
  const [prefs, setPrefsState] = useState<VoicePrefs>({ tts: true, voice: "", language: "" });
  const [guest, setGuest] = useState(false);
  const [onboardingStep, setOnboardingStep] = useState("ask");
  // A command from the server's scripted conversation ("capture" = fire the shutter); `n` makes repeats distinct.
  const [onboardingCmd, setOnboardingCmd] = useState<{ cmd: string; n: number }>();

  const ws = useRef<WsClient>(undefined);
  const audio: AudioEngine = useMemo(() => getAudioEngine(), []);
  const vad = useRef(new EnergyVad());
  const ttsRate = useRef(24000);
  const preroll = useRef<Int16Array[]>([]);
  const streaming = useRef(false); // currently sending an utterance
  const pttStarted = useRef(0);
  const vadOnRef = useRef(false);
  const speaking = useRef(false);

  // ---------------------------------------------------------------- feed helpers

  const upsert = useCallback((item: FeedItem) => {
    setFeed((items) => {
      const index = items.findIndex((i) => i.kind === item.kind && i.id === item.id);
      if (index === -1) return [...items, item];
      const next = items.slice();
      next[index] = { ...items[index], ...item } as FeedItem;
      return next;
    });
  }, []);

  const patch = useCallback(<K extends FeedItem["kind"]>(kind: K, id: string, fn: (item: Extract<FeedItem, { kind: K }>) => FeedItem) => {
    setFeed((items) => items.map((i) => (i.kind === kind && i.id === id ? fn(i as Extract<FeedItem, { kind: K }>) : i)));
  }, []);

  // ---------------------------------------------------------------- server events

  const handleEvent = useCallback(
    (e: ServerEvent) => {
      switch (e.type) {
        case "ready":
          setBudget(e.budget as Budget);
          setTools(e.tools as string[]);
          setConnected((e.connected as string[]) ?? []);
          setRoles((e.skills as RoleInfo[]) ?? []);
          setRole((e.skill as RoleInfo | null) ?? null);
          setRoleMode((e.skill_mode as "auto" | "manual") ?? "manual");
          setLocalOnly(e.sensitivity === "restricted");
          setProviders((e.providers as Record<string, string[]>) ?? {});
          setGuest(!!e.guest);
          break;
        case "onboarding":
          setOnboardingStep(String(e.step));
          break;
        case "onboarding_cmd":
          setOnboardingCmd((c) => ({ cmd: String(e.cmd), n: (c?.n ?? 0) + 1 }));
          break;
        case "status":
          setState(e.state as AssistantState);
          break;
        case "transcript": {
          const text = String(e.text ?? "");
          setFeed((items) => {
            const pending = items.findIndex((i) => i.kind === "user" && i.pending);
            const item: FeedItem = { kind: "user", id: String(e.turn_id), text: text || "(didn't catch that)", typed: !!e.typed };
            if (pending === -1) return [...items, item];
            const next = items.slice();
            next[pending] = item;
            return next;
          });
          break;
        }
        case "assistant_delta":
          setFeed((items) => {
            const id = String(e.turn_id);
            const index = items.findIndex((i) => i.kind === "assistant" && i.id === id);
            if (index === -1) return [...items, { kind: "assistant", id, text: String(e.text), done: false }];
            const next = items.slice();
            const current = items[index] as Extract<FeedItem, { kind: "assistant" }>;
            next[index] = { ...current, text: current.text + String(e.text) };
            return next;
          });
          break;
        case "assistant_done":
          patch("assistant", String(e.turn_id), (i) => ({ ...i, text: String(e.text ?? i.text), done: true }));
          setBudget(e.budget as Budget);
          break;
        case "turn_cancelled":
          patch("assistant", String(e.turn_id), (i) => ({ ...i, done: true, interrupted: true }));
          break;
        case "tool_status":
          upsert({ kind: "tool", id: String(e.call_id), name: String(e.name), status: String(e.status), summary: String(e.summary ?? "") });
          break;
        case "tool_result":
          upsert({ kind: "data", id: String(e.call_id), name: String(e.name), content: String(e.content) });
          break;
        case "approval_required":
          upsert({
            kind: "approval",
            id: String(e.approval_id),
            label: String(e.label),
            summary: String(e.summary ?? ""),
            params: (e.params as Record<string, unknown>) ?? {},
            expiresAt: String(e.expires_at),
            state: "pending",
            parked: !!e.parked,
          });
          if (navigator.vibrate) navigator.vibrate(60);
          break;
        case "approval_expired":
          patch("approval", String(e.approval_id), (i) => (i.state === "pending" ? { ...i, state: "expired" } : i));
          break;
        case "approval_parked":
          patch("approval", String(e.approval_id), (i) => (i.state === "pending" ? { ...i, parked: true, expiresAt: String(e.expires_at ?? i.expiresAt) } : i));
          break;
        case "approval_update": {
          // Decided or run from another device or the Approvals inbox.
          const status = String(e.status) as ApprovalState;
          patch("approval", String(e.approval_id), (i) => ({
            ...i,
            state: status,
            parked: false,
            result: e.result ? String(e.result) : i.result,
            note: e.error ? String(e.error) : i.note,
          }));
          break;
        }
        case "approval_ack": {
          const id = String(e.approval_id);
          if (!e.ok) {
            patch("approval", id, (i) => ({ ...i, state: "pending", note: String(e.message ?? "That couldn't be answered.") }));
          } else if (e.status === "executed" || e.status === "failed") {
            patch("approval", id, (i) => ({ ...i, state: e.status as ApprovalState, parked: false }));
          }
          break;
        }
        case "media":
          upsert({
            kind: "media",
            id: String(e.url),
            mediaKind: e.kind === "video" ? "video" : "image",
            url: String(e.url),
            prompt: e.prompt as string | undefined,
            model: e.model as string | undefined,
          });
          if (e.job_id) patch("video_job", String(e.job_id), (i) => ({ ...i, status: "succeeded" }));
          break;
        case "video_status":
          upsert({
            kind: "video_job",
            id: String(e.job_id),
            status: String(e.status),
            ...(e.prompt ? { prompt: String(e.prompt) } : {}),
            ...(e.error ? { error: String(e.error) } : {}),
          });
          break;
        case "help":
          upsert({ kind: "help", id: nextId("help"), topic: String(e.topic ?? ""), articles: (e.articles as HelpArticle[]) ?? [] });
          break;
        case "citations":
          upsert({ kind: "citations", id: nextId("cite"), query: String(e.query ?? ""), sources: (e.sources as CitationSource[]) ?? [] });
          break;
        case "table":
          upsert({
            kind: "table", id: nextId("table"), note: e.note ? String(e.note) : undefined, warn: !!e.warn, findings: (e.findings as string[]) ?? undefined,
            title: String(e.title ?? ""), sql: String(e.sql ?? ""),
            columns: (e.columns as string[]) ?? [], rows: (e.rows as (string | number | boolean | null)[][]) ?? [], truncated: !!e.truncated,
          });
          break;
        case "tts_start":
          ttsRate.current = Number(e.sample_rate) || 24000;
          break;
        case "skill_changed":
          setRoles((e.skills as RoleInfo[]) ?? []);
          setRole((e.skill as RoleInfo | null) ?? null);
          setRoleMode((e.mode as "auto" | "manual") ?? "manual");
          break;
        case "sensitivity":
          setLocalOnly(!!e.local_only);
          if (e.text) upsert({ kind: "notice", id: nextId("note"), text: String(e.text) });
          break;
        case "notice":
          upsert({ kind: "notice", id: nextId("note"), text: String(e.text) });
          break;
        case "tts_stop":
          audio.stopPlayback();
          break;
        case "error":
          setFeed((items) => [...items.filter((i) => !(i.kind === "user" && i.pending)), { kind: "error", id: nextId("err"), message: String(e.message) }]);
          break;
      }
    },
    [audio, patch, upsert],
  );

  useEffect(() => {
    setPrefsState(loadPrefs());
    const client = new WsClient(wsUrl("/ws/session"));
    ws.current = client;
    const offStatus = client.onStatus((status) => {
      setConnection(status);
      if (status === "open") {
        const p = loadPrefs();
        client.send({ type: "settings", tts: p.tts, voice: p.voice || undefined, language: p.language || undefined, timezone: Intl.DateTimeFormat().resolvedOptions().timeZone });
        try {
          const saved = localStorage.getItem(ROLE_KEY); // the person's last choice of role comes back with them
          if (saved && saved !== "general") client.send({ type: "skill", skill: saved });
        } catch {
          /* storage unavailable */
        }
      }
    });
    const offEvent = client.onEvent(handleEvent);
    const offBinary = client.onBinary((buf) => audio.play(buf, ttsRate.current));
    const offPlaying = audio.onPlaying((p) => {
      speaking.current = p;
    });
    client.connect();
    return () => {
      offStatus();
      offEvent();
      offBinary();
      offPlaying();
      client.close();
      audio.stopMic();
    };
  }, [audio, handleEvent]);

  // ---------------------------------------------------------------- voice

  const interrupt = useCallback(() => {
    audio.stopPlayback();
    ws.current?.send({ type: "interrupt" }, { queue: false });
  }, [audio]);

  const beginUtterance = useCallback(() => {
    if (speaking.current) interrupt(); // barge-in
    streaming.current = true;
    setRecording(true);
    ws.current?.send({ type: "audio_start", mime: "audio/pcm", sample_rate: 16000 }, { queue: false });
    setFeed((items) => [...items.filter((i) => !(i.kind === "user" && i.pending)), { kind: "user", id: nextId("utt"), text: "…", pending: true }]);
  }, [interrupt]);

  const endUtterance = useCallback((cancel = false) => {
    if (!streaming.current) return;
    streaming.current = false;
    setRecording(false);
    ws.current?.send({ type: cancel ? "audio_cancel" : "audio_end" }, { queue: false });
    if (cancel) setFeed((items) => items.filter((i) => !(i.kind === "user" && i.pending)));
  }, []);

  const onMicFrame = useCallback(
    ({ pcm, rms }: MicFrame) => {
      if (vadOnRef.current && !streaming.current) {
        preroll.current.push(pcm);
        if (preroll.current.length > PREROLL_FRAMES) preroll.current.shift();
      }
      if (vadOnRef.current) {
        // Demand louder speech while the assistant is talking, so its own voice
        // leaking from the speaker doesn't trigger a barge-in.
        const event = vad.current.feed(rms, speaking.current ? 10 : 0);
        if (event === "start") {
          beginUtterance();
          for (const frame of preroll.current.splice(0)) ws.current?.sendBinary(frame);
        } else if (event === "end") {
          endUtterance();
        }
      }
      if (streaming.current) ws.current?.sendBinary(pcm);
    },
    [beginUtterance, endUtterance],
  );

  // The OS took the microphone away (phone call, Siri, app in background).
  const onMicEnded = useCallback(() => {
    endUtterance(true);
    vadOnRef.current = false;
    setVadOn(false);
    vad.current.reset();
    setMicError("The microphone was interrupted. Tap to start again.");
  }, [endUtterance]);

  const ensureMic = useCallback(async () => {
    setMicError(undefined);
    try {
      await audio.startMic(onMicFrame, onMicEnded);
      return true;
    } catch (err) {
      const name = (err as DOMException)?.name;
      console.warn("Microphone start failed", err);
      setMicError(
        name === "NotAllowedError"
          ? "Microphone permission was denied. Allow it in your browser settings (and in your OS privacy settings)."
          : !window.isSecureContext
            ? "The microphone needs HTTPS. Open the app through its https:// address."
            : name === "NotReadableError"
              ? "The microphone is in use by another app or blocked by the OS. Close other apps using it and try again."
              : name === "NotFoundError"
                ? "No microphone was found."
                : name === "AbortError"
                  ? "The audio engine could not load. If you clicked past a certificate warning, install the certificate instead (see README) and reload."
                  : `Could not start the microphone (${name || "unknown error"}).`,
      );
      return false;
    }
  }, [audio, onMicFrame, onMicEnded]);

  const startPushToTalk = useCallback(async () => {
    if (!(await ensureMic())) return;
    pttStarted.current = Date.now();
    beginUtterance();
  }, [beginUtterance, ensureMic]);

  const stopPushToTalk = useCallback(() => {
    endUtterance(Date.now() - pttStarted.current < MIN_PTT_MS);
    if (!vadOnRef.current) audio.stopMic();
  }, [audio, endUtterance]);

  const toggleVad = useCallback(async () => {
    if (vadOnRef.current) {
      vadOnRef.current = false;
      setVadOn(false);
      endUtterance(true); // switching off mid-sentence discards the partial utterance
      vad.current.reset();
      audio.stopMic();
      return;
    }
    if (!(await ensureMic())) return;
    vad.current.reset();
    preroll.current = [];
    vadOnRef.current = true;
    setVadOn(true);
  }, [audio, endUtterance, ensureMic]);

  // Keep the screen awake during hands-free conversations; the lock is dropped
  // whenever the page is hidden, so take it again when it comes back.
  useEffect(() => {
    if (!vadOn || !("wakeLock" in navigator)) return;
    let lock: WakeLockSentinel | undefined;
    let active = true;
    const acquire = async () => {
      if (document.visibilityState !== "visible") return;
      try {
        const next = await navigator.wakeLock.request("screen");
        if (active) lock = next;
        else void next.release();
      } catch {
        /* denied (e.g. battery saver): the screen may dim, nothing else breaks */
      }
    };
    void acquire();
    document.addEventListener("visibilitychange", acquire);
    return () => {
      active = false;
      document.removeEventListener("visibilitychange", acquire);
      void lock?.release().catch(() => undefined);
    };
  }, [vadOn]);

  // ---------------------------------------------------------------- text, vision, approvals

  const sendText = useCallback(
    async (text: string) => {
      const trimmed = text.trim();
      if (!trimmed) return;
      await audio.unlock().catch(() => undefined); // allow TTS playback (iOS needs a gesture)
      if (speaking.current) interrupt();
      ws.current?.send({ type: "text", text: trimmed });
    },
    [audio, interrupt],
  );

  const sendFrame = useCallback(
    (base64: string, mime: string, source: "snapshot" | "sample", previewUrl?: string) => {
      const sent = ws.current?.send({ type: "frame", data: base64, mime, source }, { queue: source === "snapshot" });
      if (source === "snapshot" && previewUrl) upsert({ kind: "snapshot", id: nextId("snap"), url: previewUrl });
      return !!sent;
    },
    [upsert],
  );

  const respondApproval = useCallback(
    (id: string, approved: boolean, params?: Record<string, unknown>) => {
      ws.current?.send({ type: "approval_response", approval_id: id, approved, ...(params ? { params } : {}) });
      patch("approval", id, (i) => ({ ...i, state: approved ? "approved" : "rejected", params: params ?? i.params }));
    },
    [patch],
  );

  const setPrefs = useCallback((next: VoicePrefs) => {
    setPrefsState(next);
    try {
      localStorage.setItem(PREFS_KEY, JSON.stringify(next));
    } catch {
      /* storage unavailable: preference lasts for this session */
    }
    ws.current?.send({ type: "settings", tts: next.tts, voice: next.voice || undefined, language: next.language || undefined });
  }, []);

  const clearFeed = useCallback(() => {
    setFeed([]);
    ws.current?.send({ type: "reset" }); // a new conversation: the server forgets it too, including any restricted-data state
  }, []);

  /** Ask the assistant to greet the person (it speaks only if audio is already unlocked, so nothing autoplays). */
  const greet = useCallback(() => {
    ws.current?.send({ type: "greet", hour: new Date().getHours(), speak: audio.ctx?.state === "running" });
  }, [audio]);

  /** A tapped answer in the scripted account setup: yes, no, skip_photo, photo_saved, use_photo, retake. */
  const onboardingAction = useCallback(
    async (action: string) => {
      await audio.unlock().catch(() => undefined);
      ws.current?.send({ type: "onboarding", action });
    },
    [audio],
  );

  const chooseRole = useCallback((choice: string) => {
    try {
      localStorage.setItem(ROLE_KEY, choice);
    } catch {
      /* storage unavailable */
    }
    ws.current?.send({ type: "skill", skill: choice });
  }, []);

  return {
    localOnly,
    roles,
    role,
    roleMode,
    chooseRole,
    audio,
    connection,
    state: recording ? "listening" : state,
    feed,
    budget,
    tools,
    connected,
    providers,
    vadOn,
    recording,
    micError,
    prefs,
    guest,
    onboardingStep,
    onboardingCmd,
    greet,
    onboardingAction,
    sendText,
    sendFrame,
    startPushToTalk,
    stopPushToTalk,
    toggleVad,
    interrupt,
    respondApproval,
    setPrefs,
    clearFeed,
  };
}

export type Assistant = ReturnType<typeof useAssistant>;
