"use client";

import Link from "next/link";
import { useEffect, useState } from "react";
import { fetchHelp, type HelpArticle } from "@/lib/api";

type Ask = (text: string) => void;

function Chip({ text, onAsk }: { text: string; onAsk: Ask }) {
  return (
    <button
      type="button"
      onClick={() => onAsk(text)}
      className="rounded-full border border-cyan/40 px-3 py-1 text-left text-xs text-cyan hover:bg-cyan/10 active:scale-[0.98]"
    >
      {text}
    </button>
  );
}

function SetupNote({ setup }: { setup: NonNullable<HelpArticle["setup"]> }) {
  return (
    <p className="text-xs text-amber">
      Needs {setup.needs.join(" and ")}.{" "}
      <Link href={setup.href} className="underline">
        Set up
      </Link>
    </p>
  );
}

/** Article text: paragraphs and "- " bullet lists. */
function ArticleBody({ body }: { body: string }) {
  const blocks: { list: boolean; lines: string[] }[] = [];
  for (const line of body.split("\n")) {
    if (!line.trim()) {
      blocks.push({ list: false, lines: [] });
      continue;
    }
    const list = line.startsWith("- ");
    const last = blocks[blocks.length - 1];
    if (last && last.list === list && (list || last.lines.length)) last.lines.push(list ? line.slice(2) : line);
    else blocks.push({ list, lines: [list ? line.slice(2) : line] });
  }
  return (
    <div className="space-y-2 text-sm leading-relaxed text-ink/90">
      {blocks
        .filter((b) => b.lines.length)
        .map((b, i) =>
          b.list ? (
            <ul key={i} className="list-disc space-y-1 pl-5">
              {b.lines.map((l, j) => (
                <li key={j}>{l}</li>
              ))}
            </ul>
          ) : (
            <p key={i}>{b.lines.join(" ")}</p>
          ),
        )}
    </div>
  );
}

/** Suggestion chips for the empty conversation, based on what this user has set up. */
export function HelpSuggestions({ onAsk }: { onAsk: Ask }) {
  const [suggestions, setSuggestions] = useState<string[]>([]);
  useEffect(() => {
    fetchHelp()
      .then((r) => setSuggestions(r.suggestions))
      .catch(() => setSuggestions([]));
  }, []);
  if (!suggestions.length) return null;
  return (
    <div className="flex flex-wrap justify-center gap-2 pt-2">
      {suggestions.map((s) => (
        <Chip key={s} text={s} onAsk={onAsk} />
      ))}
    </div>
  );
}

/** Shown in the conversation when the assistant looks up help. */
export function HelpCard({ topic, articles, onAsk }: { topic: string; articles: HelpArticle[]; onAsk: Ask }) {
  const ready = articles.filter((a) => a.status === "ready");
  const setup = articles.filter((a) => a.status === "setup");
  return (
    <div className="max-w-[92%] space-y-3 rounded-2xl border border-cyan/30 bg-charcoal px-3.5 py-3">
      <p className="font-mono text-[11px] tracking-wide text-cyan uppercase">Help{topic ? ` · ${topic}` : ""}</p>
      {ready.map((a) => (
        <div key={a.id} className="space-y-1.5">
          <p className="text-sm">
            <span className="font-medium">{a.title}</span> <span className="text-muted">· {a.summary}</span>
          </p>
          {a.examples.length > 0 && (
            <div className="flex flex-wrap gap-1.5">
              {a.examples.slice(0, topic ? 4 : 2).map((e) => (
                <Chip key={e} text={e} onAsk={onAsk} />
              ))}
            </div>
          )}
        </div>
      ))}
      {setup.length > 0 && (
        <div className="space-y-1.5 border-t border-line pt-2">
          <p className="font-mono text-[10px] tracking-wide text-muted uppercase">Not set up yet</p>
          {setup.map((a) => (
            <div key={a.id}>
              <p className="text-sm">{a.title}</p>
              {a.setup && <SetupNote setup={a.setup} />}
            </div>
          ))}
        </div>
      )}
      {!topic && <p className="text-xs text-muted">More tips and setup guides: tap Help at the top.</p>}
    </div>
  );
}

/** Searchable help panel: every feature, whether it's ready, and things to try. */
export function HelpPanel({ open, onClose, onAsk }: { open: boolean; onClose: () => void; onAsk: Ask }) {
  const [query, setQuery] = useState("");
  const [articles, setArticles] = useState<HelpArticle[]>();
  const [expanded, setExpanded] = useState<string>();
  const [error, setError] = useState<string>();

  useEffect(() => {
    if (!open) return;
    const timer = setTimeout(() => {
      fetchHelp(query.trim())
        .then((r) => {
          setArticles(r.articles);
          setError(undefined);
          if (query.trim() && r.articles[0]) setExpanded(r.articles[0].id);
        })
        .catch(() => setError("Couldn't load help. Check your connection."));
    }, 200);
    return () => clearTimeout(timer);
  }, [open, query]);

  useEffect(() => {
    if (!open) return;
    const onKey = (e: KeyboardEvent) => e.key === "Escape" && onClose();
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [open, onClose]);

  if (!open) return null;

  const ask = (text: string) => {
    onClose();
    onAsk(text);
  };

  return (
    <div className="fixed inset-0 z-40 flex justify-end bg-black/50" onClick={onClose}>
      <aside
        role="dialog"
        aria-label="Help"
        onClick={(e) => e.stopPropagation()}
        className="flex h-full w-full max-w-md flex-col border-l border-line bg-obsidian pt-[env(safe-area-inset-top)] pb-[env(safe-area-inset-bottom)]"
      >
        <header className="flex items-center justify-between gap-3 border-b border-line px-4 py-3">
          <h2 className="font-mono text-sm tracking-widest uppercase">What can I do?</h2>
          <button type="button" onClick={onClose} aria-label="Close help" className="font-mono text-[11px] text-muted uppercase hover:text-ink">
            Close
          </button>
        </header>
        <div className="border-b border-line p-3">
          <input
            value={query}
            onChange={(e) => setQuery(e.target.value)}
            placeholder="Search help, e.g. email, camera, install"
            className="w-full rounded-lg border border-line bg-charcoal px-3 py-2 text-sm outline-none focus:border-cyan"
          />
          <p className="mt-2 text-xs text-muted">Tap an example to try it, or just ask the assistant &ldquo;what can you do?&rdquo;</p>
        </div>
        <div className="min-h-0 flex-1 space-y-2 overflow-y-auto p-3">
          {error && <p className="text-sm text-danger">{error}</p>}
          {articles && !articles.length && <p className="text-sm text-muted">Nothing matched. Try another word, or ask the assistant.</p>}
          {articles?.map((a) => {
            const isOpen = expanded === a.id;
            return (
              <div key={a.id} className="rounded-xl border border-line bg-charcoal">
                <button
                  type="button"
                  onClick={() => setExpanded(isOpen ? undefined : a.id)}
                  aria-expanded={isOpen}
                  className="flex w-full items-start justify-between gap-3 px-3.5 py-3 text-left"
                >
                  <span>
                    <span className="block text-sm font-medium">{a.title}</span>
                    <span className="block text-xs text-muted">{a.summary}</span>
                  </span>
                  <span
                    className={`shrink-0 rounded-full border px-2 py-0.5 font-mono text-[10px] uppercase ${
                      a.status === "ready" ? "border-ok/40 text-ok" : "border-amber/50 text-amber"
                    }`}
                  >
                    {a.status === "ready" ? "Ready" : "Set up"}
                  </span>
                </button>
                {isOpen && (
                  <div className="space-y-3 border-t border-line px-3.5 py-3">
                    {a.setup && <SetupNote setup={a.setup} />}
                    {a.body && <ArticleBody body={a.body} />}
                    {a.examples.length > 0 && a.status === "ready" && (
                      <div className="space-y-1.5">
                        <p className="font-mono text-[10px] tracking-wide text-muted uppercase">Try</p>
                        <div className="flex flex-wrap gap-1.5">
                          {a.examples.map((e) => (
                            <Chip key={e} text={e} onAsk={ask} />
                          ))}
                        </div>
                      </div>
                    )}
                    {a.examples.length > 0 && a.status === "setup" && (
                      <div className="space-y-1">
                        <p className="font-mono text-[10px] tracking-wide text-muted uppercase">Once set up, try</p>
                        <ul className="space-y-0.5 text-xs text-muted">
                          {a.examples.map((e) => (
                            <li key={e}>&ldquo;{e}&rdquo;</li>
                          ))}
                        </ul>
                      </div>
                    )}
                  </div>
                )}
              </div>
            );
          })}
        </div>
      </aside>
    </div>
  );
}
