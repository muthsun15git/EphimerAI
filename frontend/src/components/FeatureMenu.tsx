"use client";

import Link from "next/link";
import { useEffect, useMemo, useState } from "react";
import Icon, { type IconName } from "@/components/Icon";
import { api, fetchHelp, type HelpArticle } from "@/lib/api";

/** What happens when a tile is tapped. */
type Action =
  | { kind: "route"; href: string }
  | { kind: "camera" }
  | { kind: "record" }
  | { kind: "help" }
  | { kind: "talk" }
  | { kind: "compose"; text: string };

type Tile = {
  id: string;
  label: string;
  hint: string;
  icon: IconName;
  article?: string;
  action: Action;
  /** works with no setup at all (the camera itself needs no AI key; only asking about what it sees does) */
  alwaysReady?: boolean;
  /** only shown to organisation owners and administrators */
  admin?: boolean;
};

const TILES: Tile[] = [
  { id: "talk", label: "Talk", hint: "Hands-free voice", icon: "mic", article: "voice", action: { kind: "talk" } },
  { id: "camera", label: "Camera", hint: "Selfie and snapshots", icon: "camera", article: "camera", action: { kind: "camera" }, alwaysReady: true },
  { id: "record", label: "Record video", hint: "Capture a clip", icon: "video", action: { kind: "record" } },
  { id: "documents", label: "Documents", hint: "Ask about your files", icon: "file", article: "documents", action: { kind: "route", href: "/documents/" } },
  { id: "databases", label: "My data", hint: "Ask your databases", icon: "database", article: "databases", action: { kind: "compose", text: "What tables do I have in my database?" } },
  { id: "erp", label: "Business", hint: "SAP, Oracle, Dynamics…", icon: "briefcase", article: "erp", action: { kind: "compose", text: "How much stock do we have of item A-100?" } },
  { id: "email", label: "Email", hint: "Read and reply", icon: "mail", article: "email", action: { kind: "compose", text: "Summarize my unread email" } },
  { id: "social", label: "Social", hint: "Draft and post", icon: "megaphone", article: "social", action: { kind: "compose", text: "Draft a LinkedIn post about our latest news" } },
  { id: "images", label: "Images", hint: "Create pictures", icon: "image", article: "images", action: { kind: "compose", text: "Create an image of a lighthouse at sunrise" } },
  { id: "video", label: "Make video", hint: "Generate a clip", icon: "film", article: "video", action: { kind: "compose", text: "Make a 5 second video of waves on a beach" } },
  { id: "approvals", label: "Approvals", hint: "Waiting for your OK", icon: "inbox", action: { kind: "route", href: "/approvals/" } },
  { id: "activity", label: "Activity", hint: "What I've done", icon: "list", action: { kind: "route", href: "/activity/" } },
  { id: "team", label: "Team", hint: "People, invites, limits", icon: "users", action: { kind: "route", href: "/team/" }, admin: true },
  { id: "scheduled", label: "Scheduled", hint: "Posts waiting to go out", icon: "list", action: { kind: "route", href: "/scheduled/" } },
  { id: "recordings", label: "Recordings", hint: "Your saved clips", icon: "play", action: { kind: "route", href: "/recordings/" } },
  { id: "connections", label: "Connect", hint: "Drive, databases, ERP", icon: "plug", action: { kind: "route", href: "/connections/" } },
  { id: "account", label: "My account", hint: "Photo, email, key", icon: "user", action: { kind: "route", href: "/settings/#account" } },
  { id: "settings", label: "Settings", hint: "Keys and voice", icon: "gear", action: { kind: "route", href: "/settings/" } },
  { id: "help", label: "Help", hint: "What can I do?", icon: "help", action: { kind: "help" } },
];

// The order in which "next step" suggestions are offered to someone still getting set up.
const NEXT_ORDER = ["documents", "connections", "databases", "erp", "email", "social", "images", "video"];

export type MenuHandlers = {
  onTalk: () => void;
  onCamera: () => void;
  onRecord: () => void;
  onCompose: (text: string) => void;
  onHelp: () => void;
};

export default function FeatureMenu({
  name,
  hasTextProvider,
  isAdmin = false,
  handlers,
  onClose,
}: {
  name: string;
  isAdmin?: boolean;
  /** false until an AI provider key is configured: then adding one is the very first step */
  hasTextProvider: boolean;
  handlers: MenuHandlers;
  onClose: () => void;
}) {
  const [articles, setArticles] = useState<HelpArticle[]>();
  const [suggestions, setSuggestions] = useState<string[]>([]);
  const [pending, setPending] = useState(0);

  useEffect(() => {
    fetchHelp()
      .then((r) => {
        setArticles(r.articles);
        setSuggestions(r.suggestions);
      })
      .catch(() => setArticles([]));
  }, []);

  useEffect(() => {
    api<{ pending_count: number }>("/api/approvals")
      .then((r) => setPending(r.pending_count))
      .catch(() => undefined);
  }, []);

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => e.key === "Escape" && onClose();
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [onClose]);

  const byId = useMemo(() => new Map((articles ?? []).map((a) => [a.id, a])), [articles]);
  const statusOf = (t: Tile): "ready" | "setup" => {
    if (t.alwaysReady) return "ready";
    if (t.id === "documents" || t.id === "connections") return byId.get("documents")?.status ?? "ready";
    return t.article ? (byId.get(t.article)?.status ?? "ready") : "ready";
  };

  // The single most useful next thing to do.
  const next = useMemo(() => {
    if (!hasTextProvider) return { title: "Add an AI key", why: "I need one AI provider (OpenAI, Anthropic…) before I can answer.", href: "/settings/#providers" };
    if (!articles) return undefined;
    for (const id of NEXT_ORDER) {
      const a = byId.get(id === "connections" ? "documents" : id);
      if (a?.status === "setup" && a.setup) {
        const needs = a.setup.needs.join(" and ");
        return id === "connections"
          ? { title: "Connect Google Drive or OneDrive", why: "So I can search your cloud files too.", href: "/connections/" }
          : { title: a.title, why: `Needs ${needs}.`, href: a.setup.href };
      }
    }
    return undefined;
  }, [articles, byId, hasTextProvider]);

  const run = (t: Tile) => {
    const a = t.action;
    if (a.kind === "route") return; // rendered as a link
    onClose();
    if (a.kind === "talk") handlers.onTalk();
    else if (a.kind === "camera") handlers.onCamera();
    else if (a.kind === "record") handlers.onRecord();
    else if (a.kind === "help") handlers.onHelp();
    else handlers.onCompose(a.text);
  };

  const tileClass = (setup: boolean) =>
    `group relative flex min-h-[124px] flex-col items-center justify-start gap-2 rounded-2xl border bg-obsidian px-2 pt-3 pb-3 text-center transition active:scale-[0.97] ${
      setup ? "border-amber/40 hover:border-amber" : "border-line hover:border-cyan"
    }`;

  const inner = (t: Tile, setup: boolean) => (
    <>
      <span className={`grid h-14 w-14 place-items-center rounded-full ${setup ? "bg-amber/10 text-amber" : "bg-cyan/10 text-cyan"} group-hover:scale-105`}>
        <Icon name={t.icon} size={30} />
      </span>
      <span className="text-sm font-medium">{t.label}</span>
      <span className="text-[11px] leading-tight text-muted">{setup ? "Needs setup" : t.id === "approvals" && pending > 0 ? `${pending} waiting` : t.hint}</span>
      {t.id === "approvals" && pending > 0 && (
        <span className="absolute top-2 right-2 grid h-5 min-w-5 place-items-center rounded-full bg-amber px-1 font-mono text-[11px] font-semibold text-obsidian">{pending}</span>
      )}
    </>
  );

  return (
    <div role="dialog" aria-modal="true" aria-label="Menu" className="fixed inset-0 z-50 flex items-end justify-center bg-black/70 backdrop-blur-sm sm:items-center" onClick={onClose}>
      <div
        className="max-h-[92dvh] w-full max-w-2xl overflow-y-auto rounded-t-3xl border border-line bg-charcoal p-4 pb-[max(1rem,env(safe-area-inset-bottom))] shadow-2xl sm:rounded-3xl sm:p-6"
        onClick={(e) => e.stopPropagation()}
      >
        <div className="mb-4 flex items-start justify-between gap-3">
          <div>
            <p className="font-mono text-[11px] tracking-widest text-muted uppercase">Menu</p>
            <h2 className="text-xl font-semibold">{name ? `What would you like to do, ${name.split(" ")[0]}?` : "What would you like to do?"}</h2>
          </div>
          <button type="button" onClick={onClose} aria-label="Close menu" className="grid h-10 w-10 shrink-0 place-items-center rounded-full border border-line text-muted hover:text-ink">
            <Icon name="close" size={20} />
          </button>
        </div>

        {next ? (
          <Link href={next.href} className="mb-4 flex items-center gap-3 rounded-2xl border border-cyan/40 bg-cyan/10 p-3 hover:bg-cyan/15">
            <span className="grid h-10 w-10 shrink-0 place-items-center rounded-full bg-cyan text-obsidian">
              <Icon name="sparkle" size={22} />
            </span>
            <span className="min-w-0 flex-1">
              <span className="block text-[11px] tracking-widest text-cyan uppercase">Suggested next step</span>
              <span className="block truncate font-medium">{next.title}</span>
              <span className="block text-xs text-muted">{next.why}</span>
            </span>
            <Icon name="arrow" size={20} className="shrink-0 text-cyan" />
          </Link>
        ) : (
          articles && suggestions.length > 0 && (
            <div className="mb-4 rounded-2xl border border-ok/30 bg-ok/10 p-3">
              <p className="mb-2 flex items-center gap-2 text-[11px] tracking-widest text-ok uppercase">
                <Icon name="check" size={16} /> You&apos;re all set. Try asking
              </p>
              <div className="flex flex-wrap gap-2">
                {suggestions.slice(0, 3).map((s) => (
                  <button
                    key={s}
                    type="button"
                    onClick={() => {
                      onClose();
                      handlers.onCompose(s);
                    }}
                    className="rounded-full border border-ok/40 px-3 py-1.5 text-left text-xs hover:bg-ok/10"
                  >
                    {s}
                  </button>
                ))}
              </div>
            </div>
          )
        )}

        <div className="grid grid-cols-3 gap-3 sm:grid-cols-4 lg:grid-cols-5">
          {TILES.filter((t) => !t.admin || isAdmin).map((t) => {
            const setup = statusOf(t) === "setup";
            if (t.action.kind === "route") {
              return (
                <Link key={t.id} href={t.action.href} onClick={onClose} className={tileClass(false)}>
                  {inner(t, false)}
                </Link>
              );
            }
            // A feature that still needs setup sends the person to the place that sets it up.
            const article = t.article ? byId.get(t.article) : undefined;
            if (setup && article?.setup) {
              return (
                <Link key={t.id} href={article.setup.href} onClick={onClose} className={tileClass(true)}>
                  {inner(t, true)}
                </Link>
              );
            }
            return (
              <button key={t.id} type="button" onClick={() => run(t)} className={tileClass(false)}>
                {inner(t, false)}
              </button>
            );
          })}
        </div>
      </div>
    </div>
  );
}
