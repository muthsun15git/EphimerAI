"use client";

import { useEffect, useRef } from "react";
import ApprovalCard from "@/components/ApprovalCard";
import { HelpCard, HelpSuggestions } from "@/components/Help";
import DataTable from "@/components/DataTable";
import Sources from "@/components/Sources";
import { DataResult, GeneratedMedia, VideoJobStatus } from "@/components/MediaOutput";
import type { Assistant, FeedItem } from "@/lib/useAssistant";

const TOOL_TONE: Record<string, string> = {
  running: "text-cyan",
  done: "text-ok",
  denied: "text-amber",
  error: "text-danger",
};

/** Multimodal canvas: transcripts, snapshots, tool activity, approvals, media and data. */
export default function Feed({ assistant }: { assistant: Assistant }) {
  const { feed } = assistant;
  const end = useRef<HTMLDivElement>(null);

  useEffect(() => {
    end.current?.scrollIntoView({ behavior: "smooth", block: "end" });
  }, [feed]);

  if (!feed.length) {
    return (
      <div className="grid h-full place-items-center p-8 text-center text-sm text-muted">
        <div className="max-w-sm space-y-2">
          <p className="text-ink">Ask anything, or show me something.</p>
          <p>Hold the mic (or space bar) to talk, turn on Auto for hands-free, or tap the shutter to share what your camera sees.</p>
          <HelpSuggestions onAsk={(text) => void assistant.sendText(text)} />
        </div>
      </div>
    );
  }

  return (
    <ol className="space-y-3 p-3 sm:p-4">
      {feed.map((item) => (
        <li key={`${item.kind}:${item.id}`}>
          <Item item={item} assistant={assistant} />
        </li>
      ))}
      <div ref={end} />
    </ol>
  );
}

function Item({ item, assistant }: { item: FeedItem; assistant: Assistant }) {
  switch (item.kind) {
    case "user":
      return (
        <div className="flex justify-end">
          <p className={`max-w-[85%] rounded-2xl rounded-br-sm bg-cyan/15 px-3.5 py-2 text-sm ${item.pending ? "animate-pulse text-muted" : "text-ink"}`}>
            {item.text}
          </p>
        </div>
      );
    case "assistant":
      return (
        <div className="max-w-[92%] rounded-2xl rounded-bl-sm border border-line bg-charcoal px-3.5 py-2.5 text-sm leading-relaxed whitespace-pre-wrap">
          {item.text}
          {!item.done && <span className="ml-0.5 inline-block h-4 w-1.5 animate-pulse bg-cyan align-text-bottom" />}
          {item.interrupted && <span className="ml-1 font-mono text-[11px] text-muted">(interrupted)</span>}
        </div>
      );
    case "notice":
      return <p className="text-center text-xs text-cyan">{item.text}</p>;
    case "snapshot":
      return (
        <div className="flex justify-end">
          {/* eslint-disable-next-line @next/next/no-img-element */}
          <img src={item.url} alt="Camera snapshot" className="max-h-48 rounded-xl border border-cyan/40" />
        </div>
      );
    case "tool":
      return (
        <p className="flex items-center gap-2 font-mono text-[11px] text-muted">
          <span className={TOOL_TONE[item.status] ?? "text-muted"}>●</span>
          <span className="uppercase">{item.name.replaceAll("_", " ")}</span>
          <span className="truncate">{item.status === "running" ? "…" : item.status}</span>
          {item.summary && item.status !== "running" && <span className="truncate opacity-70">· {item.summary}</span>}
        </p>
      );
    case "data":
      return <DataResult name={item.name} content={item.content} />;
    case "approval":
      return <ApprovalCard {...item} onRespond={assistant.respondApproval} />;
    case "media":
      return <GeneratedMedia kind={item.mediaKind} url={item.url} prompt={item.prompt} model={item.model} />;
    case "video_job":
      return item.status === "succeeded" ? null : <VideoJobStatus status={item.status} prompt={item.prompt} error={item.error} />;
    case "help":
      return <HelpCard topic={item.topic} articles={item.articles} onAsk={(text) => void assistant.sendText(text)} />;
    case "table":
      return <DataTable title={item.title} sql={item.sql} columns={item.columns} rows={item.rows} truncated={item.truncated} note={item.note} warn={item.warn} findings={item.findings} />;
    case "citations":
      return <Sources query={item.query} sources={item.sources} />;
    case "error":
      return <p className="rounded-lg border border-danger/40 bg-danger/10 px-3 py-2 text-sm text-danger">{item.message}</p>;
  }
}
