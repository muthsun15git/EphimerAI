"use client";

import Link from "next/link";
import { useCallback, useEffect, useState } from "react";
import AuthGate from "@/components/AuthGate";
import { ApiError, api } from "@/lib/api";

type Org = {
  name: string;
  role: "owner" | "admin" | "member";
  department: string;
  is_admin: boolean;
  limits: { session_tokens: number; session_cost_usd: number; actions_per_hour: number };
};
type Member = {
  user_id: string;
  name: string;
  email: string | null;
  role: "owner" | "admin" | "member";
  department: string;
  status: "active" | "suspended";
  last_login_at: string | null;
};
type Invite = {
  id: string;
  hint: string;
  role: string;
  department: string;
  note: string;
  uses: number;
  max_uses: number;
  expires_at: string;
  state: "active" | "used_up" | "expired" | "revoked";
};

const errorText = (err: unknown) => (err instanceof ApiError ? err.message : "Request failed.");
const input = "w-full rounded-lg border border-line bg-obsidian px-3 py-2 text-sm outline-none focus:border-cyan";
const button = "rounded-lg border border-line px-3 py-2 text-sm hover:border-cyan disabled:opacity-50";

function Members({ org, flash }: { org: Org; flash: (ok: boolean, text: string) => void }) {
  const [rows, setRows] = useState<Member[]>();
  const load = useCallback(() => {
    api<Member[]>("/api/org/members").then(setRows).catch((e) => flash(false, errorText(e)));
  }, [flash]);
  useEffect(load, [load]);

  const patch = async (id: string, body: Record<string, string>) => {
    try {
      await api(`/api/org/members/${id}`, { method: "PATCH", body: JSON.stringify(body) });
      flash(true, "Saved.");
    } catch (e) {
      flash(false, errorText(e));
    }
    load();
  };

  return (
    <ul className="space-y-2">
      {(rows ?? []).map((m) => {
        const locked = org.role !== "owner" && m.role !== "member"; // admins manage members only
        return (
          <li key={m.user_id} className="space-y-2 rounded-xl border border-line bg-charcoal p-3">
            <div className="flex flex-wrap items-center gap-2">
              <span className="font-medium">{m.name}</span>
              {m.status === "suspended" && <span className="rounded-full border border-danger/50 px-2 py-0.5 font-mono text-[10px] text-danger uppercase">Suspended</span>}
              <span className="text-xs text-muted">{m.email ?? "no email"}</span>
            </div>
            <div className="flex flex-wrap items-center gap-2">
              <select
                aria-label={`Role of ${m.name}`}
                className={`${input} !w-auto`}
                value={m.role}
                disabled={locked || org.role !== "owner"}
                onChange={(e) => void patch(m.user_id, { role: e.target.value })}
              >
                <option value="owner">Owner</option>
                <option value="admin">Admin</option>
                <option value="member">Member</option>
              </select>
              <input
                aria-label={`Department of ${m.name}`}
                className={`${input} !w-40`}
                defaultValue={m.department}
                placeholder="Department"
                maxLength={64}
                disabled={locked}
                onBlur={(e) => e.target.value !== m.department && void patch(m.user_id, { department: e.target.value })}
              />
              <button
                type="button"
                className={`${button} ml-auto`}
                disabled={locked}
                onClick={() => void patch(m.user_id, { status: m.status === "active" ? "suspended" : "active" })}
              >
                {m.status === "active" ? "Suspend" : "Reactivate"}
              </button>
            </div>
          </li>
        );
      })}
      {rows?.length === 0 && <p className="text-sm text-muted">No members yet.</p>}
    </ul>
  );
}

function Invites({ org, flash }: { org: Org; flash: (ok: boolean, text: string) => void }) {
  const [rows, setRows] = useState<Invite[]>();
  const [fresh, setFresh] = useState<string>();
  const [form, setForm] = useState({ role: "member", department: "", days: 7, max_uses: 1, note: "" });
  const load = useCallback(() => {
    api<Invite[]>("/api/org/invites").then(setRows).catch((e) => flash(false, errorText(e)));
  }, [flash]);
  useEffect(load, [load]);

  const create = async () => {
    try {
      const r = await api<{ code: string }>("/api/org/invites", { method: "POST", body: JSON.stringify(form) });
      setFresh(r.code);
    } catch (e) {
      flash(false, errorText(e));
    }
    load();
  };
  const revoke = async (id: string) => {
    try {
      await api(`/api/org/invites/${id}`, { method: "DELETE" });
    } catch (e) {
      flash(false, errorText(e));
    }
    load();
  };

  return (
    <div className="space-y-4">
      <div className="space-y-3 rounded-xl border border-line bg-charcoal p-3">
        <h3 className="font-medium">New invite</h3>
        <div className="grid grid-cols-2 gap-2">
          <label className="text-xs text-muted">
            Role
            <select className={input} value={form.role} onChange={(e) => setForm({ ...form, role: e.target.value })}>
              <option value="member">Member</option>
              {org.role === "owner" && <option value="admin">Admin</option>}
            </select>
          </label>
          <label className="text-xs text-muted">
            Department
            <input className={input} value={form.department} maxLength={64} onChange={(e) => setForm({ ...form, department: e.target.value })} />
          </label>
          <label className="text-xs text-muted">
            Valid for (days)
            <input className={input} type="number" min={1} max={90} value={form.days} onChange={(e) => setForm({ ...form, days: Number(e.target.value) })} />
          </label>
          <label className="text-xs text-muted">
            Number of people
            <input className={input} type="number" min={1} max={500} value={form.max_uses} onChange={(e) => setForm({ ...form, max_uses: Number(e.target.value) })} />
          </label>
        </div>
        <label className="block text-xs text-muted">
          Note (who is it for?)
          <input className={input} value={form.note} maxLength={120} onChange={(e) => setForm({ ...form, note: e.target.value })} />
        </label>
        <button type="button" className={`${button} border-cyan text-cyan`} onClick={() => void create()}>
          Create invite
        </button>
        {fresh && (
          <div className="rounded-lg border border-amber/50 bg-amber/10 p-3 text-sm">
            <p className="text-xs text-muted">Copy this now. It won&apos;t be shown again.</p>
            <p className="font-mono text-lg tracking-wide break-all">{fresh}</p>
            <button type="button" className={`${button} mt-2`} onClick={() => void navigator.clipboard?.writeText(fresh)}>
              Copy
            </button>
          </div>
        )}
      </div>
      <ul className="space-y-2">
        {(rows ?? []).map((i) => (
          <li key={i.id} className="flex flex-wrap items-center gap-2 rounded-xl border border-line bg-charcoal p-3 text-sm">
            <span className="font-mono">join-…{i.hint.replace("…", "")}</span>
            <span>
              {i.role}
              {i.department && ` · ${i.department}`}
            </span>
            {i.note && <span className="text-muted">{i.note}</span>}
            <span className="text-xs text-muted">
              {i.uses}/{i.max_uses} used · {i.state === "active" ? `until ${new Date(i.expires_at).toLocaleDateString()}` : i.state.replace("_", " ")}
            </span>
            {i.state === "active" && (
              <button type="button" className={`${button} ml-auto`} onClick={() => void revoke(i.id)}>
                Revoke
              </button>
            )}
          </li>
        ))}
      </ul>
    </div>
  );
}

const EXAMPLE = `{
  "budgets": {
    "roles": { "member": { "session_cost_usd": 0.5, "actions_per_hour": 5 } },
    "departments": { "Finance": { "session_cost_usd": 2 } }
  },
  "tools": [
    { "match": "scope:erp", "roles": ["member"], "effect": "require_approval" }
  ],
  "sovereignty": {
    "sources": { "erp": "restricted" },
    "masking": { "enabled": true, "patterns": [{ "name": "PO", "regex": "PO-[0-9]{6}" }] }
  }
}`;

function Limits({ flash }: { flash: (ok: boolean, text: string) => void }) {
  const [text, setText] = useState<string>();
  useEffect(() => {
    api<unknown>("/api/org/policy").then((p) => setText(JSON.stringify(p, null, 2))).catch((e) => flash(false, errorText(e)));
  }, [flash]);

  const save = async () => {
    let body: unknown;
    try {
      body = JSON.parse(text ?? "{}");
    } catch {
      flash(false, "That isn't valid JSON.");
      return;
    }
    try {
      const stored = await api<unknown>("/api/org/policy", { method: "PUT", body: JSON.stringify(body) });
      setText(JSON.stringify(stored, null, 2));
      flash(true, "Rules saved. They apply to the next action.");
    } catch (e) {
      flash(false, errorText(e));
    }
  };

  return (
    <div className="space-y-3">
      <p className="text-sm text-muted">
        Limits per role or department, and rules for which tools people may use. A rule can <b>deny</b> a tool or make it <b>require approval</b>. The server&apos;s own limits are a ceiling these can only lower.
      </p>
      <textarea
        aria-label="Rules"
        className={`${input} h-72 font-mono text-xs`}
        value={text ?? ""}
        onChange={(e) => setText(e.target.value)}
        spellCheck={false}
      />
      <div className="flex flex-wrap gap-2">
        <button type="button" className={`${button} border-cyan text-cyan`} onClick={() => void save()}>
          Save rules
        </button>
        <button type="button" className={button} onClick={() => setText(EXAMPLE)}>
          Show an example
        </button>
      </div>
    </div>
  );
}

type Pack = {
  id: string;
  name: string;
  source: "builtin" | "org";
  version: number;
  department: string;
  description: string;
  allowed_roles: string[];
  sensitivity: string;
  history: string[];
};
type Dry = { tools: { tool: string; scope: string; approval: boolean }[]; approvals: string[]; prompt_preview: string };

const NEW_MD = `---
id: legal
name: Legal
icon: file
department: Legal
description: "Contract questions answered from your documents."
keywords: [contract, clause, nda]
examples:
  - Does this contract have an NDA clause
---
Be careful and cite the clause number. Never give legal advice; say when a lawyer should look.
`;
const NEW_POLICY = `version: 1
allowed_tools: ["scope:documents", "scope:cloud"]
approvals: [write_cloud_file]
sensitivity: internal
`;

function Roles({ flash }: { flash: (ok: boolean, text: string) => void }) {
  const [data, setData] = useState<{ packs: Pack[]; problems: { pack: string; error: string }[] }>();
  const [md, setMd] = useState(NEW_MD);
  const [pol, setPol] = useState(NEW_POLICY);
  const [dry, setDry] = useState<Dry>();
  const [problem, setProblem] = useState<string>();
  const load = useCallback(() => {
    api<{ packs: Pack[]; problems: { pack: string; error: string }[] }>("/api/org/skills").then(setData).catch((e) => flash(false, errorText(e)));
  }, [flash]);
  useEffect(load, [load]);

  const edit = async (id: string) => {
    try {
      const s = await api<{ skill_md: string; policy_yaml: string }>(`/api/org/skills/${id}/source`);
      setMd(s.skill_md);
      setPol(s.policy_yaml);
      setDry(undefined);
      setProblem(undefined);
    } catch (e) {
      flash(false, errorText(e));
    }
  };
  const check = async () => {
    setDry(undefined);
    setProblem(undefined);
    try {
      setDry(await api<Dry>("/api/org/skills/validate", { method: "POST", body: JSON.stringify({ skill_md: md, policy_yaml: pol }) }));
    } catch (e) {
      setProblem(errorText(e));
    }
  };
  const publish = async () => {
    try {
      await api("/api/org/skills", { method: "PUT", body: JSON.stringify({ skill_md: md, policy_yaml: pol }) });
      flash(true, "Published. People get it the next time they open the assistant.");
      setProblem(undefined);
    } catch (e) {
      setProblem(errorText(e));
    }
    load();
  };
  const remove = async (id: string) => {
    try {
      await api(`/api/org/skills/${id}`, { method: "DELETE" });
      flash(true, "Removed.");
    } catch (e) {
      flash(false, errorText(e));
    }
    load();
  };

  return (
    <div className="space-y-4">
      <p className="text-sm text-muted">
        A role is a short set of instructions plus what it may do. Built-in roles can be copied but not changed. Who may use each role is set under Rules &amp; limits (<code className="font-mono">skills</code>).
      </p>
      <ul className="space-y-2">
        {(data?.packs ?? []).map((p) => (
          <li key={p.id} className="flex flex-wrap items-center gap-2 rounded-xl border border-line bg-charcoal p-3 text-sm">
            <span className="font-medium">{p.name}</span>
            <span className="font-mono text-[10px] text-muted uppercase">{p.source === "builtin" ? "built in" : `custom v${p.version}`}</span>
            <span className="text-xs text-muted">{p.description}</span>
            <span className="ml-auto flex gap-2">
              <button type="button" className={button} onClick={() => void edit(p.id)}>
                {p.source === "builtin" ? "Copy" : "Edit"}
              </button>
              {p.source === "org" && (
                <button type="button" className={button} onClick={() => void remove(p.id)}>
                  Remove
                </button>
              )}
            </span>
          </li>
        ))}
      </ul>
      {data?.problems.map((p) => (
        <p key={p.pack} className="rounded-lg border border-danger/50 p-2 text-xs text-danger">
          {p.pack}: {p.error}
        </p>
      ))}
      <div className="space-y-3 rounded-xl border border-line bg-charcoal p-3">
        <label className="block text-xs text-muted">
          SKILL.md (who the role is and how it works)
          <textarea className={`${input} h-56 font-mono text-xs`} value={md} onChange={(e) => setMd(e.target.value)} spellCheck={false} />
        </label>
        <label className="block text-xs text-muted">
          policy.yaml (what it may do)
          <textarea className={`${input} h-32 font-mono text-xs`} value={pol} onChange={(e) => setPol(e.target.value)} spellCheck={false} />
        </label>
        <div className="flex flex-wrap gap-2">
          <button type="button" className={button} onClick={() => void check()}>
            Check
          </button>
          <button type="button" className={`${button} border-cyan text-cyan`} onClick={() => void publish()}>
            Publish
          </button>
        </div>
        {problem && <p className="rounded-lg border border-danger/50 p-2 text-sm text-danger">{problem}</p>}
        {dry && (
          <div className="space-y-1 rounded-lg border border-ok/40 p-2 text-sm">
            <p className="text-ok">Looks good. This role can use {dry.tools.length} tools:</p>
            <p className="font-mono text-xs break-words text-muted">
              {dry.tools.map((t) => t.tool + (t.approval ? " (asks first)" : "")).join(", ")}
            </p>
          </div>
        )}
      </div>
    </div>
  );
}

function TeamPage() {
  const [org, setOrg] = useState<Org>();
  const [tab, setTab] = useState<"members" | "invites" | "roles" | "limits">("members");
  const [message, setMessage] = useState<{ ok: boolean; text: string }>();
  const flash = useCallback((ok: boolean, text: string) => setMessage({ ok, text }), []);

  useEffect(() => {
    api<Org>("/api/org").then(setOrg).catch((e) => flash(false, errorText(e)));
  }, [flash]);

  return (
    <main className="mx-auto max-w-2xl space-y-5 px-4 py-6 pb-[calc(4rem+env(safe-area-inset-bottom))]">
      <header>
        <Link href="/" className="font-mono text-sm text-muted hover:text-cyan">
          ← Back to assistant
        </Link>
      </header>
      <div>
        <h1 className="text-2xl font-semibold">Team</h1>
        <p className="text-sm text-muted">
          {org ? `${org.name} · you are ${org.role}${org.department ? ` in ${org.department}` : ""}` : "Loading…"}
        </p>
      </div>
      {org && !org.is_admin && <p className="rounded-lg border border-line p-3 text-sm text-muted">Only owners and administrators can manage the team. Your limits: {org.limits.actions_per_hour} actions per hour, ${org.limits.session_cost_usd.toFixed(2)} per conversation.</p>}
      {org?.is_admin && (
        <>
          <div className="flex gap-2" role="tablist">
            {(["members", "invites", "roles", "limits"] as const).map((t) => (
              <button
                key={t}
                type="button"
                role="tab"
                aria-selected={tab === t}
                onClick={() => setTab(t)}
                className={`rounded-full border px-4 py-1.5 text-sm capitalize ${tab === t ? "border-cyan text-cyan" : "border-line text-muted"}`}
              >
                {t === "limits" ? "Rules & limits" : t}
              </button>
            ))}
          </div>
          {message && (
            <p role="status" className={`rounded-lg border p-2 text-sm ${message.ok ? "border-ok/40 text-ok" : "border-danger/50 text-danger"}`}>
              {message.text}
            </p>
          )}
          {tab === "members" && <Members org={org} flash={flash} />}
          {tab === "invites" && <Invites org={org} flash={flash} />}
          {tab === "roles" && <Roles flash={flash} />}
          {tab === "limits" && <Limits flash={flash} />}
        </>
      )}
    </main>
  );
}

export default function Page() {
  return (
    <AuthGate>
      {() => <TeamPage />}
    </AuthGate>
  );
}
