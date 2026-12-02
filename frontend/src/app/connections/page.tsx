"use client";

import Link from "next/link";
import { type ReactNode, useCallback, useEffect, useMemo, useState } from "react";
import AuthGate from "@/components/AuthGate";
import { ApiError, api, BACKEND_URL } from "@/lib/api";

// ---------------------------------------------------------------- types

type FieldDef = {
  key: string;
  label: string;
  kind: "text" | "password" | "url" | "number" | "select" | "textarea" | "checkbox";
  required: boolean;
  secret: boolean;
  placeholder: string;
  help: string;
  options: { value: string; label: string }[];
  default: string | boolean | null;
  show_if: Record<string, string[]>;
};
type ConnType = { id: string; category: string; label: string; description: string; docs: string; fields: FieldDef[]; oauth: boolean };
type Category = { id: string; label: string; description: string };
type TestResult = { ok: boolean; level: "reachable" | "unreachable" | "saved" | "verified" | "unauthorized"; text: string; at: string };
type SyncInfo = {
  state: "running" | "done" | "error";
  at: string;
  files?: number;
  added?: number;
  updated?: number;
  removed?: number;
  unchanged?: number;
  errors?: string[];
  truncated?: boolean;
  error?: string;
};
type Connection = {
  id: string;
  type: string;
  category: string;
  label: string;
  values: Record<string, string | boolean>;
  secrets_set: string[];
  test: TestResult | null;
  updated_at: string | null;
  oauth: { account: string; authorized: boolean; write: boolean } | null;
  sync: SyncInfo | null;
};
type Catalog = { categories: Category[]; types: ConnType[]; connections: Connection[]; redirect_uri: string };
type Account = { name: string; label: string; connector: string; type: string; connected: boolean; account: string | null };

const errorText = (err: unknown) => (err instanceof ApiError ? err.message : "Request failed.");

// ---------------------------------------------------------------- small UI

function Badge({ tone, children }: { tone: "ok" | "muted" | "amber" | "danger"; children: ReactNode }) {
  const cls = {
    ok: "border-ok/40 text-ok",
    muted: "border-line text-muted",
    amber: "border-amber/50 text-amber",
    danger: "border-danger/50 text-danger",
  }[tone];
  return <span className={`rounded-full border px-2 py-0.5 font-mono text-[10px] tracking-wide uppercase ${cls}`}>{children}</span>;
}

function Button({ variant = "secondary", ...props }: { variant?: "primary" | "secondary" | "danger" } & React.ButtonHTMLAttributes<HTMLButtonElement>) {
  const cls = {
    primary: "bg-cyan font-medium text-obsidian",
    secondary: "border border-line hover:border-cyan hover:text-cyan",
    danger: "border border-line text-muted hover:border-danger hover:text-danger",
  }[variant];
  return <button type="button" {...props} className={`rounded-lg px-3 py-1.5 text-sm disabled:opacity-40 ${cls} ${props.className ?? ""}`} />;
}

const inputCls = "w-full rounded-lg border border-line bg-obsidian px-3 py-2 text-sm outline-none focus:border-cyan disabled:opacity-50";

function statusOf(c: Connection): { tone: "ok" | "muted" | "amber" | "danger"; text: string } {
  if (c.oauth?.authorized && (!c.test || c.test.level === "verified")) return { tone: "ok", text: "Signed in" };
  if (!c.oauth && c.test?.level === "verified") return { tone: "ok", text: "Connected" };
  if (!c.test) return { tone: "amber", text: c.oauth ? "Not signed in" : "Not tested" };
  if (c.test.level === "unauthorized") return { tone: "amber", text: "Not signed in" };
  if (c.test.level === "verified") return { tone: "ok", text: c.oauth ? "Signed in" : "Connected" };
  if (c.test.level === "unreachable") return { tone: "danger", text: "Unreachable" };
  if (c.test.level === "reachable") return { tone: "ok", text: "Reachable" };
  return { tone: "muted", text: "Saved" };
}

// ---------------------------------------------------------------- form

function visible(f: FieldDef, values: Record<string, string | boolean>, fields: FieldDef[]): boolean {
  return Object.entries(f.show_if).every(([dep, allowed]) => {
    const def = fields.find((x) => x.key === dep)?.default;
    return allowed.includes(String(values[dep] ?? def ?? ""));
  });
}

function ConnectionForm({ type, existing, redirectUri, onDone, onCancel }: { type: ConnType; existing?: Connection; redirectUri: string; onDone: () => void; onCancel: () => void }) {
  const initial = useMemo(() => {
    const v: Record<string, string | boolean> = {};
    for (const f of type.fields) v[f.key] = existing?.values[f.key] ?? f.default ?? (f.kind === "checkbox" ? false : "");
    return v;
  }, [type, existing]);
  const [values, setValues] = useState(initial);
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState<{ ok: boolean; text: string }>();
  const set = (key: string, value: string | boolean) => setValues((v) => ({ ...v, [key]: value }));

  const save = async () => {
    setBusy(true);
    setMessage(undefined);
    try {
      const saved = await api<Connection>(`/api/connections/${type.id}`, {
        method: "PUT",
        body: JSON.stringify({ id: existing?.id, values }),
      });
      const result = await api<TestResult>(`/api/connections/${type.id}/${saved.id}/test`, { method: "POST" });
      // For sign-in types "not signed in yet" is the expected next step, not an error.
      setMessage({ ok: result.ok || result.level === "unauthorized", text: result.text });
      onDone();
      if (result.ok) setTimeout(onCancel, 1200);
    } catch (err) {
      setMessage({ ok: false, text: errorText(err) });
    } finally {
      setBusy(false);
    }
  };

  return (
    <form
      className="space-y-3 rounded-xl border border-cyan/40 bg-charcoal p-4"
      onSubmit={(e) => {
        e.preventDefault();
        void save();
      }}
    >
      <div>
        <h3 className="font-semibold">{existing ? `Edit ${existing.label}` : `Add ${type.label}`}</h3>
        {type.docs && <p className="mt-1 text-xs text-muted">{type.docs}</p>}
      </div>
      {type.oauth && (
        <div className="rounded-lg border border-line bg-obsidian p-3">
          <p className="text-xs text-muted">Redirect URL to register with the provider (must match exactly):</p>
          <code className="block break-all font-mono text-xs text-cyan">{redirectUri}</code>
        </div>
      )}
      {type.fields
        .filter((f) => visible(f, values, type.fields))
        .map((f) => (
          <label key={f.key} className={f.kind === "checkbox" ? "flex items-start gap-2" : "block space-y-1"}>
            {f.kind === "checkbox" ? (
              <>
                <input type="checkbox" className="mt-1" checked={!!values[f.key]} onChange={(e) => set(f.key, e.target.checked)} />
                <span className="text-sm">
                  {f.label}
                  {f.help && <span className="block text-[11px] text-muted">{f.help}</span>}
                </span>
              </>
            ) : (
              <>
                <span className="text-xs text-muted">
                  {f.label}
                  {f.required && <span className="text-amber"> *</span>}
                </span>
                {f.kind === "select" ? (
                  <select className={inputCls} value={String(values[f.key] ?? "")} onChange={(e) => set(f.key, e.target.value)}>
                    {f.options.map((o) => (
                      <option key={o.value} value={o.value}>
                        {o.label}
                      </option>
                    ))}
                  </select>
                ) : f.kind === "textarea" ? (
                  <textarea className={inputCls} rows={3} value={String(values[f.key] ?? "")} onChange={(e) => set(f.key, e.target.value)} />
                ) : (
                  <input
                    className={inputCls}
                    type={f.kind === "password" ? "password" : f.kind === "number" ? "text" : f.kind === "url" ? "url" : "text"}
                    inputMode={f.kind === "number" ? "numeric" : undefined}
                    autoComplete="off"
                    value={String(values[f.key] ?? "")}
                    placeholder={f.secret && existing?.secrets_set.includes(f.key) ? "•••••• saved (leave blank to keep)" : f.placeholder}
                    onChange={(e) => set(f.key, e.target.value)}
                  />
                )}
                {f.help && <span className="block text-[11px] text-muted">{f.help}</span>}
              </>
            )}
          </label>
        ))}
      {message && <p className={`text-sm ${message.ok ? "text-ok" : "text-danger"}`}>{message.text}</p>}
      <div className="flex gap-2">
        <Button variant="primary" type="submit" disabled={busy}>
          {busy ? "Saving…" : "Save and test"}
        </Button>
        <Button onClick={onCancel}>Cancel</Button>
      </div>
    </form>
  );
}

// ---------------------------------------------------------------- cards

function SyncSummary({ sync }: { sync: SyncInfo | null }) {
  if (!sync) return <p className="text-xs text-muted">Not synced yet.</p>;
  if (sync.state === "running") return <p className="text-xs text-amber">Syncing files…</p>;
  if (sync.state === "error") return <p className="text-xs text-danger">Last sync failed: {sync.error}</p>;
  const parts = [
    `${sync.files ?? 0} files`,
    sync.added ? `${sync.added} new` : "",
    sync.updated ? `${sync.updated} updated` : "",
    sync.removed ? `${sync.removed} removed` : "",
  ].filter(Boolean);
  return (
    <div className="space-y-0.5 text-xs text-muted">
      <p>
        Last sync {new Date(sync.at).toLocaleString()}: {parts.join(", ")}.{" "}
        <Link href="/documents/" className="text-cyan underline">
          View documents
        </Link>
      </p>
      {sync.truncated && <p className="text-amber">Only the first 200 files were indexed. Choose a narrower folder to cover the rest.</p>}
      {sync.errors?.map((e) => (
        <p key={e} className="text-danger">
          {e}
        </p>
      ))}
    </div>
  );
}

type ApiOp = {
  id: string;
  method: string;
  path: string;
  summary: string;
  read: boolean;
  enabled: boolean;
  params: { name: string; in: string; required: boolean; type: string }[];
  body: { fields: Record<string, { type: string }>; required: string[] } | null;
};

/** Preview an API's operations, choose which the assistant may use, and try a read-only call. */
function ApiOperations({ conn, onChange }: { conn: Connection; onChange: () => void }) {
  const [ops, setOps] = useState<ApiOp[]>();
  const [filter, setFilter] = useState("");
  const [chosen, setChosen] = useState<Set<string>>(new Set());
  const [msg, setMsg] = useState<string>();
  const [trying, setTrying] = useState<{ id: string; path: string; query: string; out?: string }>();
  const canWrite = conn.values.allow_write === true;

  const load = useCallback(async () => {
    try {
      const r = await api<{ operations: ApiOp[] }>(`/api/apis/${conn.id}/operations`);
      setOps(r.operations);
      setChosen(new Set(r.operations.filter((o) => o.enabled).map((o) => o.id)));
      setMsg(undefined);
    } catch (err) {
      setMsg(errorText(err));
    }
  }, [conn.id]);
  useEffect(() => {
    void load();
  }, [load]);

  const save = async () => {
    const reads = (ops ?? []).filter((o) => o.read);
    const allReads = reads.every((o) => chosen.has(o.id));
    const writes = (ops ?? []).filter((o) => !o.read && chosen.has(o.id)).map((o) => o.id);
    const list = allReads && !writes.length ? "" : [...chosen].join("\n"); // empty means "every read-only operation"
    try {
      await api("/api/connections/openapi", { method: "PUT", body: JSON.stringify({ id: conn.id, values: { ...conn.values, operations: list } }) });
      setMsg("Saved.");
      onChange();
      await load();
    } catch (err) {
      setMsg(errorText(err));
    }
  };
  const tryIt = async () => {
    if (!trying) return;
    try {
      const body = { operation: trying.id, path: JSON.parse(trying.path || "{}"), query: JSON.parse(trying.query || "{}") };
      const r = await api<{ result: string }>(`/api/apis/${conn.id}/try`, { method: "POST", body: JSON.stringify(body) });
      setTrying({ ...trying, out: r.result });
    } catch (err) {
      setTrying({ ...trying, out: err instanceof SyntaxError ? "Path and query must be JSON, e.g. {\"id\": \"42\"}." : errorText(err) });
    }
  };

  const shown = (ops ?? []).filter((o) => !filter || `${o.id} ${o.path} ${o.summary}`.toLowerCase().includes(filter.toLowerCase())).slice(0, 80);
  return (
    <div className="space-y-2 rounded-lg border border-line bg-obsidian p-3">
      {msg && <p className="text-xs text-muted">{msg}</p>}
      {!ops && !msg && <p className="text-xs text-muted">Reading the API description…</p>}
      {ops && (
        <>
          <div className="flex flex-wrap items-center gap-2">
            <input className={`${inputCls} !w-48`} placeholder="Filter operations" value={filter} onChange={(e) => setFilter(e.target.value)} aria-label="Filter operations" />
            <span className="text-xs text-muted">{chosen.size} of {ops.length} available to the assistant</span>
            <Button variant="primary" onClick={() => void save()}>Save choice</Button>
          </div>
          <ul className="max-h-72 space-y-1 overflow-y-auto text-xs">
            {shown.map((o) => (
              <li key={o.id} className="rounded border border-line p-2">
                <label className="flex items-start gap-2">
                  <input
                    type="checkbox"
                    checked={chosen.has(o.id)}
                    disabled={!o.read && !canWrite}
                    onChange={(e) => setChosen((s) => { const n = new Set(s); if (e.target.checked) n.add(o.id); else n.delete(o.id); return n; })}
                  />
                  <span className="min-w-0 flex-1">
                    <span className={`mr-1 font-mono ${o.read ? "text-ok" : "text-amber"}`}>{o.method}</span>
                    <span className="font-mono">{o.path}</span> <span className="text-muted">({o.id})</span>
                    <span className="block text-muted">{o.summary}{!o.read && !canWrite ? " · turn on “Let the assistant change data” to allow" : ""}</span>
                  </span>
                  {o.read && o.enabled && (
                    <button type="button" className="shrink-0 text-cyan hover:underline" onClick={() => setTrying({ id: o.id, path: "", query: "" })}>Try</button>
                  )}
                </label>
                {trying?.id === o.id && (
                  <div className="mt-2 space-y-1">
                    {o.params.length > 0 && <p className="text-muted">Parameters: {o.params.map((p) => `${p.in} ${p.name}${p.required ? "*" : ""}`).join(", ")}</p>}
                    <input className={inputCls} placeholder='path values as JSON, e.g. {"id": "42"}' value={trying.path} onChange={(e) => setTrying({ ...trying, path: e.target.value })} />
                    <input className={inputCls} placeholder='query values as JSON, e.g. {"limit": 5}' value={trying.query} onChange={(e) => setTrying({ ...trying, query: e.target.value })} />
                    <Button onClick={() => void tryIt()}>Run read-only call</Button>
                    {trying.out && <pre className="max-h-40 overflow-auto rounded bg-charcoal p-2 font-mono whitespace-pre-wrap">{trying.out}</pre>}
                  </div>
                )}
              </li>
            ))}
          </ul>
        </>
      )}
    </div>
  );
}

function ConnectionCard({ conn, type, onEdit, onChange }: { conn: Connection; type: ConnType; onEdit: () => void; onChange: () => void }) {
  const [busy, setBusy] = useState(false);
  const [note, setNote] = useState<string>();
  const [showOps, setShowOps] = useState(false);
  const st = statusOf(conn);

  const test = async () => {
    setBusy(true);
    try {
      const r = await api<TestResult>(`/api/connections/${conn.type}/${conn.id}/test`, { method: "POST" });
      setNote(r.text);
      onChange();
    } catch (err) {
      setNote(errorText(err));
    } finally {
      setBusy(false);
    }
  };
  const remove = async () => {
    if (!window.confirm(`Remove "${conn.label}"? Its saved credentials are deleted.`)) return;
    await api(`/api/connections/${conn.type}/${conn.id}`, { method: "DELETE" });
    onChange();
  };

  const sync = async () => {
    setBusy(true);
    try {
      await api(`/api/connections/${conn.type}/${conn.id}/sync`, { method: "POST" });
      setNote(undefined);
      onChange();
    } catch (err) {
      setNote(errorText(err));
    } finally {
      setBusy(false);
    }
  };

  const summary = ["host", "base_url", "environment_url", "site_url", "folder", "path", "database"]
    .map((k) => conn.values[k])
    .filter(Boolean)
    .join(" · ");

  return (
    <div className="space-y-2 rounded-xl border border-line bg-charcoal p-4">
      <div className="flex flex-wrap items-center gap-2">
        <h3 className="font-semibold">{conn.label}</h3>
        <Badge tone="muted">{type.label}</Badge>
        <Badge tone={st.tone}>{st.text}</Badge>
        {conn.values.read_only === true && <Badge tone="muted">Read-only</Badge>}
        {type.oauth && conn.oauth?.authorized && <Badge tone={conn.oauth.write ? "amber" : "muted"}>{conn.oauth.write ? "Can create files" : "Read-only"}</Badge>}
      </div>
      {conn.oauth?.authorized && <p className="text-xs text-muted">Signed in as {conn.oauth.account}</p>}
      {type.oauth && <SyncSummary sync={conn.sync} />}
      {summary && <p className="truncate font-mono text-xs text-muted">{summary}</p>}
      {(note ?? conn.test?.text) && <p className={`text-xs ${conn.test && !conn.test.ok ? "text-danger" : "text-muted"}`}>{note ?? conn.test?.text}</p>}
      <div className="flex flex-wrap gap-2">
        {type.oauth && (
          <a href={`${BACKEND_URL}/api/connections/${conn.type}/${conn.id}/connect`} className="rounded-lg bg-cyan px-3 py-1.5 text-sm font-medium text-obsidian">
            {conn.oauth?.authorized ? "Reconnect" : "Connect"}
          </a>
        )}
        {type.oauth && conn.oauth?.authorized && (
          <Button onClick={() => void sync()} disabled={busy || conn.sync?.state === "running"}>
            {conn.sync?.state === "running" ? "Syncing…" : "Sync now"}
          </Button>
        )}
        <Button onClick={() => void test()} disabled={busy}>
          {busy ? "Working…" : "Test"}
        </Button>
        {conn.type === "openapi" && <Button onClick={() => setShowOps((s) => !s)}>{showOps ? "Hide operations" : "Operations"}</Button>}
        <Button onClick={onEdit}>Edit</Button>
        <Button variant="danger" onClick={() => void remove()}>
          Remove
        </Button>
      </div>
      {showOps && conn.type === "openapi" && <ApiOperations conn={conn} onChange={onChange} />}
    </div>
  );
}

// ---------------------------------------------------------------- page

function ConnectionsPage() {
  const [catalog, setCatalog] = useState<Catalog>();
  const [accounts, setAccounts] = useState<Account[]>([]);
  const [tab, setTab] = useState("documents");
  const [adding, setAdding] = useState<string>();
  const [editing, setEditing] = useState<Connection>();
  const [loadError, setLoadError] = useState<string>();
  const [banner, setBanner] = useState<{ ok: boolean; text: string }>();

  const load = useCallback(() => {
    api<Catalog>("/api/connections").then(setCatalog).catch((e) => setLoadError(errorText(e)));
    api<{ accounts: Account[] }>("/api/connectors").then((r) => setAccounts(r.accounts)).catch(() => undefined);
  }, []);
  useEffect(load, [load]);

  // Returning from a provider's sign-in page.
  useEffect(() => {
    const params = new URLSearchParams(window.location.search);
    if (params.get("connected")) {
      setTab("documents");
      setBanner({ ok: true, text: `Signed in${params.get("account") ? ` as ${params.get("account")}` : ""}. Indexing your files now.` });
    } else if (params.get("error")) {
      setBanner({ ok: false, text: params.get("error") ?? "Sign-in failed." });
    }
    if (params.size) window.history.replaceState(null, "", window.location.pathname);
  }, []);

  const syncing = catalog?.connections.some((c) => c.sync?.state === "running");
  useEffect(() => {
    if (!syncing) return;
    const t = setInterval(load, 2500);
    return () => clearInterval(t);
  }, [syncing, load]);

  const switchTab = (id: string) => {
    setTab(id);
    setAdding(undefined);
    setEditing(undefined);
  };

  if (loadError) return <main className="p-6 text-danger">{loadError}</main>;
  if (!catalog) return <main className="p-6 text-muted">Loading…</main>;

  const tabs = [...catalog.categories, { id: "accounts", label: "Email & social", description: "Gmail, IMAP, LinkedIn and X. Set up in Settings." }];
  const category = tabs.find((c) => c.id === tab) ?? tabs[0];
  const types = catalog.types.filter((t) => t.category === tab);
  const conns = catalog.connections.filter((c) => c.category === tab);
  const typeById = (id: string) => catalog.types.find((t) => t.id === id)!;
  const formType = editing ? typeById(editing.type) : adding ? typeById(adding) : undefined;
  const legacyErp = tab === "erp" ? accounts.find((a) => a.name === "erp" && a.connected) : undefined;
  const count = (id: string) => catalog.connections.filter((c) => c.category === id).length;

  return (
    <main className="mx-auto max-w-3xl space-y-6 px-4 py-6 pb-[calc(4rem+env(safe-area-inset-bottom))]">
      <header className="flex items-center justify-between">
        <Link href="/" className="font-mono text-sm text-muted hover:text-cyan">
          ← Back to assistant
        </Link>
        <Link href="/settings/" className="font-mono text-sm text-muted hover:text-cyan">
          Settings
        </Link>
      </header>
      <div>
        <h1 className="text-2xl font-semibold">Connections</h1>
        <p className="text-sm text-muted">Connect the systems the assistant can use. Credentials are encrypted on your server and never shown again.</p>
      </div>

      {banner && (
        <p className={`rounded-lg border px-3 py-2 text-sm ${banner.ok ? "border-ok/40 bg-ok/10 text-ok" : "border-danger/40 bg-danger/10 text-danger"}`}>{banner.text}</p>
      )}

      <div className="flex flex-wrap gap-2" role="tablist">
        {tabs.map((c) => (
          <button
            key={c.id}
            type="button"
            role="tab"
            aria-selected={c.id === tab}
            onClick={() => switchTab(c.id)}
            className={`rounded-lg border px-3 py-1.5 text-sm ${c.id === tab ? "border-cyan text-cyan" : "border-line text-muted hover:border-cyan"}`}
          >
            {c.label}
            {c.id !== "accounts" && count(c.id) > 0 && <span className="ml-1.5 font-mono text-[10px]">{count(c.id)}</span>}
          </button>
        ))}
      </div>
      <p className="text-sm text-muted">{category.description}</p>

      {tab === "accounts" ? (
        <div className="space-y-3">
          {accounts
            .filter((a) => a.name !== "erp")
            .map((a) => (
              <div key={a.name} className="flex items-center justify-between rounded-xl border border-line bg-charcoal p-4">
                <div>
                  <h3 className="font-semibold">{a.label}</h3>
                  {a.account && <p className="text-xs text-muted">{a.account}</p>}
                </div>
                <div className="flex items-center gap-3">
                  <Badge tone={a.connected ? "ok" : "muted"}>{a.connected ? "Connected" : "Not connected"}</Badge>
                  <Link href="/settings/#connections" className="text-sm text-cyan underline">
                    Manage
                  </Link>
                </div>
              </div>
            ))}
        </div>
      ) : (
        <>
          {formType && (
            <ConnectionForm
              key={`${formType.id}-${editing?.id ?? "new"}`}
              type={formType}
              existing={editing}
              redirectUri={catalog.redirect_uri}
              onDone={load}
              onCancel={() => {
                setAdding(undefined);
                setEditing(undefined);
              }}
            />
          )}

          {conns.length > 0 && (
            <div className="space-y-3">
              {conns.map((c) => (
                <ConnectionCard
                  key={`${c.type}:${c.id}`}
                  conn={c}
                  type={typeById(c.type)}
                  onEdit={() => {
                    setAdding(undefined);
                    setEditing(c);
                  }}
                  onChange={load}
                />
              ))}
            </div>
          )}

          {tab === "documents" && (
            <div className="flex items-center justify-between rounded-xl border border-line bg-charcoal p-4">
              <div>
                <h3 className="font-semibold">Uploaded files</h3>
                <p className="text-xs text-muted">PDF, Word, Excel, PowerPoint, CSV, HTML, Markdown and text.</p>
              </div>
              <Link href="/documents/" className="text-sm text-cyan underline">
                Manage documents
              </Link>
            </div>
          )}

          {legacyErp && (
            <div className="flex items-center justify-between rounded-xl border border-line bg-charcoal p-4">
              <div>
                <h3 className="font-semibold">Existing ERP connection</h3>
                <p className="text-xs text-muted">{legacyErp.account ?? "Set up earlier in Settings"} · still works; add new ones here.</p>
              </div>
              <div className="flex items-center gap-3">
                <Badge tone={legacyErp.connected ? "ok" : "muted"}>{legacyErp.connected ? "Connected" : "Not connected"}</Badge>
                <Link href="/settings/#connections" className="text-sm text-cyan underline">
                  Manage
                </Link>
              </div>
            </div>
          )}

          <div>
            <h2 className="mb-2 text-sm font-semibold text-muted">Add a connection</h2>
            <div className="grid gap-3 sm:grid-cols-2">
              {types.map((t) => (
                <button
                  key={t.id}
                  type="button"
                  onClick={() => {
                    setEditing(undefined);
                    setAdding(t.id);
                    window.scrollTo({ top: 0, behavior: "smooth" });
                  }}
                  className={`rounded-xl border p-4 text-left hover:border-cyan ${adding === t.id ? "border-cyan" : "border-line"} bg-charcoal`}
                >
                  <span className="block font-medium">{t.label}</span>
                  <span className="block text-xs text-muted">{t.description}</span>
                </button>
              ))}
            </div>
          </div>
        </>
      )}
    </main>
  );
}

export default function Connections() {
  return <AuthGate>{() => <ConnectionsPage />}</AuthGate>;
}
