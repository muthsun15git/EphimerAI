"use client";

import Icon, { type IconName } from "@/components/Icon";
import type { Assistant } from "@/lib/useAssistant";

/** A pill bar for choosing the assistant's role. "Auto" lets it pick from what you ask. Hidden when there's only one role. */
export default function RoleSwitcher({ assistant }: { assistant: Assistant }) {
  const { roles, role, roleMode, chooseRole, localOnly } = assistant;
  const lock = localOnly && (
    <span
      title="This conversation holds restricted data. Only the local model is used, and no outside services. Clear the conversation to start fresh."
      className="mb-2 inline-flex items-center gap-1.5 rounded-full border border-amber/50 bg-amber/10 px-3 py-1 text-xs text-amber"
    >
      <Icon name="lock" size={14} />
      Local only
    </span>
  );
  if (roles.length < 2) return lock || null;
  const pill = (active: boolean) =>
    `inline-flex shrink-0 items-center gap-1.5 rounded-full border px-3 py-1.5 text-xs transition ${
      active ? "border-cyan bg-cyan/15 text-cyan" : "border-line text-muted hover:border-cyan hover:text-ink"
    }`;
  return (
    <div className="mb-2 flex items-start gap-2">
    {lock}
    <div role="radiogroup" aria-label="Assistant role" className="flex min-w-0 flex-1 gap-2 overflow-x-auto pb-1">
      <button type="button" role="radio" aria-checked={roleMode === "auto"} title="Pick the right role for each request" className={pill(roleMode === "auto")} onClick={() => chooseRole("auto")}>
        <Icon name="sparkle" size={14} />
        Auto
      </button>
      {roles.map((r) => (
        <button
          key={r.id}
          type="button"
          role="radio"
          aria-checked={roleMode === "manual" && role?.id === r.id}
          title={r.description}
          className={pill(roleMode === "manual" ? role?.id === r.id : false)}
          onClick={() => chooseRole(r.id)}
        >
          <Icon name={r.icon as IconName} size={14} />
          {r.name}
        </button>
      ))}
      {roleMode === "auto" && role && <span className="self-center pl-1 text-[11px] text-muted whitespace-nowrap">now: {role.name}</span>}
    </div>
    </div>
  );
}
