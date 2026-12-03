"use client";

import Link from "next/link";
import { type FormEvent, type ReactNode, useCallback, useEffect, useState } from "react";
import AuthGate, { signInError } from "@/components/AuthGate";
import { ApiError, BACKEND_URL, type Me, api } from "@/lib/api";
import { AUTO_CAMERA_KEY } from "@/lib/prefs";

// ---------------------------------------------------------------- types

type Provider = {
  name: string;
  label: string;
  modalities: string[];
  needs_base_url: boolean;
  docs_url: string;
  configured: boolean;
  source: "vault" | "env" | "none";
  key_hint: string | null;
  base_url: string | null;
  models: Record<string, string>;
};
type ProvidersResponse = { providers: Provider[]; defaults: Record<string, string>; modalities: string[] };

type Account = {
  name: string;
  label: string;
  connector: string;
  type: "oauth" | "credentials";
  connected: boolean;
  account: string | null;
  app_configured?: boolean;
  app_source?: string | null;
  redirect_uri?: string;
  console_url?: string;
  details?: Record<string, string>;
};

type AuditRow = { ts: string; action: string; decision: string; status: string; detail: string | null };

const MODALITY_LABELS: Record<string, string> = {
  text: "Chat & reasoning",
  vision: "Camera understanding",
  stt: "Speech to text",
  tts: "Text to speech",
  image: "Image generation",
  video: "Video generation",
};
const OPENAI_VOICES = ["alloy", "ash", "ballad", "coral", "echo", "fable", "nova", "onyx", "sage", "shimmer", "verse"];
const PREFS_KEY = "ephimerai.voicePrefs";

// ---------------------------------------------------------------- shared UI

function Section({ id, title, description, children }: { id?: string; title: string; description?: ReactNode; children: ReactNode }) {
  return (
    <section id={id} className="scroll-mt-4 space-y-4">
      <div>
        <h2 className="text-lg font-semibold">{title}</h2>
        {description && <p className="text-sm text-muted">{description}</p>}
      </div>
      {children}
    </section>
  );
}

function Card({ children }: { children: ReactNode }) {
  return <div className="space-y-3 rounded-xl border border-line bg-charcoal p-4">{children}</div>;
}

function Badge({ tone, children }: { tone: "ok" | "muted" | "amber"; children: ReactNode }) {
  const cls = { ok: "border-ok/40 text-ok", muted: "border-line text-muted", amber: "border-amber/50 text-amber" }[tone];
  return <span className={`rounded-full border px-2 py-0.5 font-mono text-[10px] tracking-wide uppercase ${cls}`}>{children}</span>;
}

function Field({ label, hint, ...props }: { label: string; hint?: string } & React.InputHTMLAttributes<HTMLInputElement>) {
  return (
    <label className="block space-y-1">
      <span className="text-xs text-muted">{label}</span>
      <input
        {...props}
        className="w-full rounded-lg border border-line bg-obsidian px-3 py-2 text-sm outline-none focus:border-cyan disabled:opacity-50"
      />
      {hint && <span className="block text-[11px] text-muted">{hint}</span>}
    </label>
  );
}

function Button({ variant = "secondary", ...props }: { variant?: "primary" | "secondary" | "danger" } & React.ButtonHTMLAttributes<HTMLButtonElement>) {
  const cls = {
    primary: "bg-cyan text-obsidian font-medium",
    secondary: "border border-line hover:border-cyan hover:text-cyan",
    danger: "border border-line text-muted hover:border-danger hover:text-danger",
  }[variant];
  return <button type="button" {...props} className={`rounded-lg px-3 py-1.5 text-sm disabled:opacity-40 ${cls} ${props.className ?? ""}`} />;
}

function Result({ value }: { value?: { ok: boolean; text: string } }) {
  if (!value) return null;
  return <p className={`text-xs ${value.ok ? "text-ok" : "text-danger"}`}>{value.text}</p>;
}

const errorText = (err: unknown) => (err instanceof ApiError ? err.message : "Request failed.");

// ---------------------------------------------------------------- providers

function ProviderCard({ provider, onChange }: { provider: Provider; onChange: () => void }) {
  const [apiKey, setApiKey] = useState("");
  const [baseUrl, setBaseUrl] = useState(provider.base_url ?? "");
  const [busy, setBusy] = useState(false);
  const [result, setResult] = useState<{ ok: boolean; text: string }>();

  const run = async (fn: () => Promise<void>) => {
    setBusy(true);
    setResult(undefined);
    try {
      await fn();
    } catch (err) {
      setResult({ ok: false, text: errorText(err) });
    } finally {
      setBusy(false);
    }
  };

  const save = (e: FormEvent) => {
    e.preventDefault();
    void run(async () => {
      await api(`/api/settings/providers/${provider.name}`, { method: "PUT", body: JSON.stringify({ api_key: apiKey, base_url: baseUrl }) });
      setApiKey("");
      const test = await api<{ ok: boolean; detail: string }>(`/api/settings/providers/${provider.name}/test`, { method: "POST" });
      setResult({ ok: test.ok, text: test.ok ? `Saved and working: ${test.detail}` : `Saved, but the test failed: ${test.detail}` });
      onChange();
    });
  };

  const test = () =>
    run(async () => {
      const r = await api<{ ok: boolean; detail: string; latency_ms: number }>(`/api/settings/providers/${provider.name}/test`, { method: "POST" });
      setResult({ ok: r.ok, text: r.ok ? `${r.detail} (${r.latency_ms} ms)` : r.detail });
    });

  const remove = () =>
    run(async () => {
      await api(`/api/settings/providers/${provider.name}`, { method: "DELETE" });
      onChange();
    });

  return (
    <Card>
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex items-center gap-2">
          <h3 className="font-medium">{provider.label}</h3>
          {provider.configured ? (
            <Badge tone="ok">{provider.source === "env" ? "from .env" : "connected"}</Badge>
          ) : (
            <Badge tone="muted">not set</Badge>
          )}
          {provider.key_hint && <span className="font-mono text-[11px] text-muted">{provider.key_hint}</span>}
        </div>
        <div className="flex flex-wrap gap-1">
          {provider.modalities.map((m) => (
            <span key={m} className="rounded bg-obsidian px-1.5 py-0.5 font-mono text-[10px] text-muted">
              {m}
            </span>
          ))}
        </div>
      </div>
      <form onSubmit={save} className="grid gap-2 sm:grid-cols-[1fr_auto] sm:items-end">
        <div className="grid gap-2">
          {provider.needs_base_url && (
            <Field label="Base URL" placeholder="http://localhost:11434/v1" value={baseUrl} onChange={(e) => setBaseUrl(e.target.value)} />
          )}
          <Field
            label={provider.needs_base_url ? "API key (optional)" : "API key"}
            type="password"
            autoComplete="off"
            placeholder={provider.configured ? "Paste a new key to replace" : "Paste your key"}
            value={apiKey}
            onChange={(e) => setApiKey(e.target.value)}
          />
        </div>
        <div className="flex gap-2">
          <button type="submit" disabled={busy || (!apiKey && !(provider.needs_base_url && baseUrl))} className="rounded-lg bg-cyan px-3 py-2 text-sm font-medium text-obsidian disabled:opacity-40">
            Save
          </button>
          <Button onClick={test} disabled={busy || !provider.configured}>
            Test
          </Button>
          {provider.source === "vault" && (
            <Button variant="danger" onClick={remove} disabled={busy}>
              Remove
            </Button>
          )}
        </div>
      </form>
      <div className="flex items-center justify-between gap-2">
        <Result value={result} />
        {provider.docs_url && (
          <a href={provider.docs_url} target="_blank" rel="noreferrer" className="ml-auto shrink-0 text-xs text-cyan hover:underline">
            Get a key ↗
          </a>
        )}
      </div>
    </Card>
  );
}

function RoutingCard({ data, onChange }: { data: ProvidersResponse; onChange: () => void }) {
  const [defaults, setDefaults] = useState(data.defaults);
  const [models, setModels] = useState<Record<string, string>>({});
  const [result, setResult] = useState<{ ok: boolean; text: string }>();
  useEffect(() => setDefaults(data.defaults), [data.defaults]);

  const save = async () => {
    setResult(undefined);
    try {
      await api("/api/settings/routing", { method: "PUT", body: JSON.stringify({ defaults, models }) });
      setResult({ ok: true, text: "Saved. New conversations use these choices." });
      setModels({});
      onChange();
    } catch (err) {
      setResult({ ok: false, text: errorText(err) });
    }
  };

  return (
    <Card>
      <div className="grid gap-3 sm:grid-cols-2">
        {data.modalities.map((modality) => {
          const options = data.providers.filter((p) => p.modalities.includes(modality));
          const selected = options.find((p) => p.name === defaults[modality]);
          const modelKey = `${defaults[modality]}.${modality}`;
          return (
            <div key={modality} className="space-y-1.5">
              <span className="text-xs text-muted">{MODALITY_LABELS[modality] ?? modality}</span>
              <select
                value={defaults[modality] ?? ""}
                onChange={(e) => setDefaults({ ...defaults, [modality]: e.target.value })}
                className="w-full rounded-lg border border-line bg-obsidian px-3 py-2 text-sm outline-none focus:border-cyan"
              >
                {options.map((p) => (
                  <option key={p.name} value={p.name}>
                    {p.label}
                    {p.configured ? "" : " (no key)"}
                  </option>
                ))}
              </select>
              <input
                value={models[modelKey] ?? selected?.models[modality] ?? ""}
                onChange={(e) => setModels({ ...models, [modelKey]: e.target.value })}
                placeholder="model id"
                aria-label={`${modality} model`}
                className="w-full rounded-lg border border-line bg-obsidian px-3 py-1.5 font-mono text-xs text-muted outline-none focus:border-cyan focus:text-ink"
              />
            </div>
          );
        })}
      </div>
      <div className="flex items-center gap-3">
        <Button variant="primary" onClick={() => void save()}>
          Save routing
        </Button>
        <Result value={result} />
      </div>
    </Card>
  );
}

// ---------------------------------------------------------------- connections

function OAuthCard({ account, onChange }: { account: Account; onChange: () => void }) {
  const [clientId, setClientId] = useState("");
  const [secret, setSecret] = useState("");
  const [result, setResult] = useState<{ ok: boolean; text: string }>();
  const [copied, setCopied] = useState(false);

  const saveApp = async (e: FormEvent) => {
    e.preventDefault();
    try {
      await api(`/api/connectors/apps/${account.name}`, { method: "PUT", body: JSON.stringify({ client_id: clientId, client_secret: secret }) });
      setClientId("");
      setSecret("");
      setResult({ ok: true, text: "App credentials saved. You can connect now." });
      onChange();
    } catch (err) {
      setResult({ ok: false, text: errorText(err) });
    }
  };

  const disconnect = async () => {
    await api(`/api/connectors/${account.name}`, { method: "DELETE" });
    onChange();
  };

  return (
    <Card>
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex items-center gap-2">
          <h3 className="font-medium">{account.label}</h3>
          {account.connected ? <Badge tone="ok">{account.account ?? "connected"}</Badge> : <Badge tone="muted">not connected</Badge>}
        </div>
        {account.connected ? (
          <Button variant="danger" onClick={() => void disconnect()}>
            Disconnect
          </Button>
        ) : (
          <a
            href={`${BACKEND_URL}/api/auth/${account.name}/start`}
            aria-disabled={!account.app_configured}
            className={`rounded-lg px-3 py-1.5 text-sm font-medium ${account.app_configured ? "bg-cyan text-obsidian" : "pointer-events-none border border-line text-muted"}`}
          >
            Connect {account.label}
          </a>
        )}
      </div>

      <details open={!account.app_configured} className="text-sm">
        <summary className="cursor-pointer text-xs text-muted">
          OAuth app {account.app_configured ? `· configured${account.app_source === "env" ? " in .env" : ""}` : "· required first"}
        </summary>
        <div className="mt-3 space-y-3">
          <div className="space-y-1">
            <span className="text-xs text-muted">Redirect URL to register in your app</span>
            <div className="flex gap-2">
              <code className="min-w-0 flex-1 truncate rounded-lg border border-line bg-obsidian px-3 py-2 font-mono text-xs">{account.redirect_uri}</code>
              <Button
                onClick={() => {
                  void navigator.clipboard?.writeText(account.redirect_uri ?? "");
                  setCopied(true);
                  setTimeout(() => setCopied(false), 1500);
                }}
              >
                {copied ? "Copied" : "Copy"}
              </Button>
            </div>
          </div>
          <form onSubmit={saveApp} className="grid gap-2 sm:grid-cols-2">
            <Field label="Client ID" value={clientId} onChange={(e) => setClientId(e.target.value)} autoComplete="off" />
            <Field label="Client secret" type="password" value={secret} onChange={(e) => setSecret(e.target.value)} autoComplete="off" />
            <div className="flex items-center gap-3 sm:col-span-2">
              <button type="submit" disabled={!clientId} className="rounded-lg border border-line px-3 py-1.5 text-sm hover:border-cyan hover:text-cyan disabled:opacity-40">
                Save app credentials
              </button>
              {account.console_url && (
                <a href={account.console_url} target="_blank" rel="noreferrer" className="text-xs text-cyan hover:underline">
                  Open developer console ↗
                </a>
              )}
            </div>
          </form>
          <Result value={result} />
        </div>
      </details>
    </Card>
  );
}

function ImapCard({ account, onChange }: { account: Account; onChange: () => void }) {
  const [form, setForm] = useState({ imap_host: "imap.gmail.com", imap_port: "993", smtp_host: "", smtp_port: "465", username: "", password: "", from_address: "" });
  const [busy, setBusy] = useState(false);
  const [result, setResult] = useState<{ ok: boolean; text: string }>();
  const set = (k: keyof typeof form) => (e: React.ChangeEvent<HTMLInputElement>) => setForm({ ...form, [k]: e.target.value });

  const save = async (e: FormEvent) => {
    e.preventDefault();
    setBusy(true);
    setResult(undefined);
    try {
      const r = await api<{ account: string }>("/api/connectors/imap", {
        method: "PUT",
        body: JSON.stringify({ ...form, imap_port: Number(form.imap_port), smtp_port: Number(form.smtp_port) }),
      });
      setResult({ ok: true, text: `Connected as ${r.account}.` });
      setForm({ ...form, password: "" });
      onChange();
    } catch (err) {
      setResult({ ok: false, text: errorText(err) });
    } finally {
      setBusy(false);
    }
  };

  return (
    <Card>
      <div className="flex items-center justify-between gap-2">
        <div className="flex items-center gap-2">
          <h3 className="font-medium">{account.label}</h3>
          {account.connected ? <Badge tone="ok">{account.account}</Badge> : <Badge tone="muted">not connected</Badge>}
        </div>
        {account.connected && (
          <Button variant="danger" onClick={() => void api("/api/connectors/imap", { method: "DELETE" }).then(onChange)}>
            Disconnect
          </Button>
        )}
      </div>
      <details className="text-sm">
        <summary className="cursor-pointer text-xs text-muted">{account.connected ? "Change mailbox" : "Set up with a password / app password"}</summary>
        <form onSubmit={save} className="mt-3 grid gap-2 sm:grid-cols-4">
          <div className="sm:col-span-3">
            <Field label="IMAP host" value={form.imap_host} onChange={set("imap_host")} required />
          </div>
          <Field label="Port" inputMode="numeric" value={form.imap_port} onChange={set("imap_port")} />
          <div className="sm:col-span-3">
            <Field label="SMTP host" placeholder="derived from IMAP host" value={form.smtp_host} onChange={set("smtp_host")} />
          </div>
          <Field label="Port" inputMode="numeric" value={form.smtp_port} onChange={set("smtp_port")} />
          <div className="sm:col-span-2">
            <Field label="Username" autoComplete="username" value={form.username} onChange={set("username")} required />
          </div>
          <div className="sm:col-span-2">
            <Field label="Password / app password" type="password" autoComplete="current-password" value={form.password} onChange={set("password")} required />
          </div>
          <div className="sm:col-span-4">
            <Field label="From address (optional)" value={form.from_address} onChange={set("from_address")} />
          </div>
          <div className="flex items-center gap-3 sm:col-span-4">
            <button type="submit" disabled={busy} className="rounded-lg bg-cyan px-3 py-1.5 text-sm font-medium text-obsidian disabled:opacity-40">
              {busy ? "Testing…" : "Test & save"}
            </button>
            <Result value={result} />
          </div>
        </form>
      </details>
    </Card>
  );
}

function ErpCard({ account, onChange }: { account: Account; onChange: () => void }) {
  const [form, setForm] = useState<Record<string, string>>({ kind: "odoo", auth: "basic" });
  const [busy, setBusy] = useState(false);
  const [result, setResult] = useState<{ ok: boolean; text: string }>();
  const set = (k: string) => (e: React.ChangeEvent<HTMLInputElement | HTMLSelectElement>) => setForm({ ...form, [k]: e.target.value });
  const kind = form.kind;

  const save = async (e: FormEvent) => {
    e.preventDefault();
    setBusy(true);
    setResult(undefined);
    try {
      const r = await api<{ account: string; warning?: string }>("/api/connectors/erp", { method: "PUT", body: JSON.stringify(form) });
      setResult({ ok: true, text: `Connected as ${r.account}.${r.warning ? ` ${r.warning}` : ""}` });
      onChange();
    } catch (err) {
      setResult({ ok: false, text: errorText(err) });
    } finally {
      setBusy(false);
    }
  };

  return (
    <Card>
      <div className="flex items-center justify-between gap-2">
        <div className="flex items-center gap-2">
          <h3 className="font-medium">{account.label}</h3>
          {account.connected ? <Badge tone="ok">{`${account.details?.kind ?? ""} · ${account.account ?? ""}`}</Badge> : <Badge tone="muted">not connected</Badge>}
          {account.details?.warning && <Badge tone="amber">limited access</Badge>}
        </div>
        {account.connected && (
          <Button variant="danger" onClick={() => void api("/api/connectors/erp", { method: "DELETE" }).then(onChange)}>
            Disconnect
          </Button>
        )}
      </div>
      <p className="text-xs text-muted">The assistant uses your own ERP login, so your ERP roles decide what it can see and create.</p>
      <details className="text-sm">
        <summary className="cursor-pointer text-xs text-muted">{account.connected ? "Change ERP connection" : "Set up"}</summary>
        <form onSubmit={save} className="mt-3 grid gap-2 sm:grid-cols-2">
          <label className="block space-y-1">
            <span className="text-xs text-muted">System</span>
            <select value={kind} onChange={set("kind")} className="w-full rounded-lg border border-line bg-obsidian px-3 py-2 text-sm">
              <option value="odoo">Odoo</option>
              <option value="erpnext">ERPNext / Frappe</option>
              <option value="sap">SAP S/4HANA / BTP (OData)</option>
            </select>
          </label>
          <Field
            label="Base URL"
            placeholder={kind === "sap" ? "https://host/sap/opu/odata/sap" : "https://erp.yourcompany.com"}
            value={form.base_url ?? ""}
            onChange={set("base_url")}
            required
          />
          {kind === "odoo" && (
            <>
              <Field label="Database" value={form.database ?? ""} onChange={set("database")} required />
              <Field label="Login (email)" value={form.username ?? ""} onChange={set("username")} required />
              <div className="sm:col-span-2">
                <Field label="API key" type="password" hint="Odoo: Preferences → Account Security → New API Key" value={form.api_key ?? ""} onChange={set("api_key")} required />
              </div>
            </>
          )}
          {kind === "erpnext" && (
            <>
              <Field label="API key" value={form.api_key ?? ""} onChange={set("api_key")} required />
              <Field label="API secret" type="password" value={form.api_secret ?? ""} onChange={set("api_secret")} required />
            </>
          )}
          {kind === "sap" && (
            <>
              <label className="block space-y-1">
                <span className="text-xs text-muted">Authentication</span>
                <select value={form.auth} onChange={set("auth")} className="w-full rounded-lg border border-line bg-obsidian px-3 py-2 text-sm">
                  <option value="basic">My SAP user + password</option>
                  <option value="bearer">My OAuth token (principal propagation)</option>
                </select>
              </label>
              <Field label="SAP client (optional)" placeholder="100" value={form.sap_client ?? ""} onChange={set("sap_client")} />
              {form.auth === "bearer" ? (
                <div className="sm:col-span-2">
                  <Field label="Access token" type="password" value={form.token ?? ""} onChange={set("token")} required />
                </div>
              ) : (
                <>
                  <Field label="SAP user" value={form.username ?? ""} onChange={set("username")} required />
                  <Field label="Password" type="password" value={form.password ?? ""} onChange={set("password")} required />
                </>
              )}
              <Field label="Order entity (optional)" placeholder="API_SALES_ORDER_SRV/A_SalesOrder" value={form.order_entity ?? ""} onChange={set("order_entity")} />
              <Field label="Stock entity (optional)" placeholder="API_MATERIAL_STOCK_SRV/A_MatlStkInAcctMod" value={form.inventory_entity ?? ""} onChange={set("inventory_entity")} />
            </>
          )}
          <div className="flex items-center gap-3 sm:col-span-2">
            <button type="submit" disabled={busy} className="rounded-lg bg-cyan px-3 py-1.5 text-sm font-medium text-obsidian disabled:opacity-40">
              {busy ? "Testing…" : "Test & save"}
            </button>
            <Result value={result} />
          </div>
        </form>
      </details>
    </Card>
  );
}

// ---------------------------------------------------------------- voice & activity

function VoiceCard() {
  const [prefs, setPrefs] = useState({ tts: true, voice: "", language: "" });
  const [saved, setSaved] = useState(false);
  useEffect(() => {
    try {
      setPrefs((p) => ({ ...p, ...JSON.parse(localStorage.getItem(PREFS_KEY) || "{}") }));
    } catch {
      /* defaults */
    }
  }, []);
  const update = (next: typeof prefs) => {
    setPrefs(next);
    try {
      localStorage.setItem(PREFS_KEY, JSON.stringify(next));
      setSaved(true);
      setTimeout(() => setSaved(false), 1200);
    } catch {
      /* storage unavailable */
    }
  };
  return (
    <Card>
      <label className="flex items-center justify-between gap-3">
        <span className="text-sm">Speak replies aloud</span>
        <input type="checkbox" checked={prefs.tts} onChange={(e) => update({ ...prefs, tts: e.target.checked })} className="h-5 w-5 accent-cyan" />
      </label>
      <div className="grid gap-2 sm:grid-cols-2">
        <label className="block space-y-1">
          <span className="text-xs text-muted">Voice</span>
          <select value={prefs.voice} onChange={(e) => update({ ...prefs, voice: e.target.value })} className="w-full rounded-lg border border-line bg-obsidian px-3 py-2 text-sm">
            <option value="">Provider default</option>
            {OPENAI_VOICES.map((v) => (
              <option key={v} value={v}>
                {v}
              </option>
            ))}
          </select>
        </label>
        <Field
          label="Spoken language (optional)"
          placeholder="auto-detect, or e.g. en, de, hi"
          value={prefs.language}
          onChange={(e) => update({ ...prefs, language: e.target.value.trim() })}
        />
      </div>
      <p className="text-[11px] text-muted">{saved ? "Saved on this device." : "Stored on this device; applies to the next connection."}</p>
    </Card>
  );
}

function ActivityCard() {
  const [rows, setRows] = useState<AuditRow[]>();
  useEffect(() => {
    api<AuditRow[]>("/api/settings/audit?limit=30").then(setRows).catch(() => setRows([]));
  }, []);
  if (!rows) return null;
  return (
    <Card>
      {rows.length === 0 ? (
        <p className="text-sm text-muted">No actions yet.</p>
      ) : (
        <div className="max-h-72 overflow-auto">
          <table className="w-full text-left text-xs">
            <thead className="sticky top-0 bg-charcoal text-muted">
              <tr>
                <th className="py-1 pr-3 font-normal">When</th>
                <th className="py-1 pr-3 font-normal">Action</th>
                <th className="py-1 pr-3 font-normal">Decision</th>
                <th className="py-1 font-normal">Result</th>
              </tr>
            </thead>
            <tbody className="font-mono">
              {rows.map((r, i) => (
                <tr key={i} className="border-t border-line" title={r.detail ?? ""}>
                  <td className="py-1 pr-3 whitespace-nowrap text-muted">{new Date(r.ts).toLocaleString()}</td>
                  <td className="py-1 pr-3">{r.action}</td>
                  <td className={`py-1 pr-3 ${r.decision === "approved" ? "text-ok" : r.decision === "auto" ? "text-muted" : "text-amber"}`}>{r.decision}</td>
                  <td className={r.status === "ok" ? "text-ok" : r.status === "error" ? "text-danger" : "text-muted"}>{r.status}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </Card>
  );
}

// ---------------------------------------------------------------- page

function AccountCard() {
  const [me, setMe] = useState<Me>();
  const [name, setName] = useState("");
  const [phone, setPhone] = useState("");
  const [busy, setBusy] = useState(false);
  const [result, setResult] = useState<{ ok: boolean; text: string }>();
  const [newKey, setNewKey] = useState<string>();
  const [photoVersion, setPhotoVersion] = useState(0);
  const [autoCamera, setAutoCamera] = useState(true);

  const load = useCallback(() => {
    api<Me>("/api/auth/me")
      .then((m) => {
        setMe(m);
        setName(m.display_name);
        setPhone(m.phone ?? "");
      })
      .catch(() => undefined);
  }, []);
  useEffect(() => {
    load();
    try {
      setAutoCamera(localStorage.getItem(AUTO_CAMERA_KEY) !== "off");
    } catch {
      /* default on */
    }
  }, [load]);

  if (!me) return null;
  if (!me.email_hint) {
    return (
      <Card>
        <p className="text-sm text-muted">Accounts aren&apos;t enabled on this server, so there is no profile to edit.</p>
      </Card>
    );
  }

  const run = async (fn: () => Promise<void>) => {
    setBusy(true);
    setResult(undefined);
    try {
      await fn();
    } catch (err) {
      setResult({ ok: false, text: errorText(err) });
    } finally {
      setBusy(false);
    }
  };

  return (
    <Card>
      <div className="flex items-center gap-4">
        <span className="grid h-16 w-16 shrink-0 place-items-center overflow-hidden rounded-full border border-line bg-obsidian font-mono text-xl text-cyan">
          {me.photo ? (
            // eslint-disable-next-line @next/next/no-img-element
            <img src={`/api/account/photo?v=${photoVersion}`} alt="" className="h-full w-full object-cover" />
          ) : (
            (me.display_name || "?").charAt(0).toUpperCase()
          )}
        </span>
        <div className="min-w-0">
          <p className="truncate font-medium">{me.display_name}</p>
          <p className="truncate text-xs text-muted">{me.email_hint}</p>
          <label className="mt-1 inline-block cursor-pointer text-xs text-cyan underline">
            {me.photo ? "Change photo" : "Add a photo"}
            <input
              type="file"
              accept="image/*"
              capture="user"
              hidden
              onChange={(e) => {
                const file = e.target.files?.[0];
                if (!file) return;
                void run(async () => {
                  const body = new FormData();
                  body.append("file", file);
                  await api("/api/account/photo", { method: "POST", body });
                  setPhotoVersion((v) => v + 1);
                  load();
                  setResult({ ok: true, text: "Photo updated." });
                });
              }}
            />
          </label>
        </div>
      </div>
      <Field label="Name" value={name} maxLength={80} onChange={(e) => setName(e.target.value)} />
      <Field label="Phone (optional)" value={phone} type="tel" inputMode="tel" onChange={(e) => setPhone(e.target.value)} />
      <div className="flex flex-wrap gap-2">
        <Button
          variant="primary"
          disabled={busy || !name.trim()}
          onClick={() =>
            void run(async () => {
              await api("/api/account", { method: "PATCH", body: JSON.stringify({ name, phone }) });
              load();
              setResult({ ok: true, text: "Saved." });
            })
          }
        >
          Save profile
        </Button>
        <Button
          disabled={busy}
          onClick={() =>
            void run(async () => {
              if (!window.confirm("Get a new access key? Your current key stops working once the new one is created.")) return;
              const r = await api<{ status: "emailed" | "shown"; email_hint: string; key: string | null }>("/api/account/rotate-key", { method: "POST" });
              if (r.key) setNewKey(r.key);
              setResult({ ok: true, text: r.status === "emailed" ? `A new key was emailed to ${r.email_hint}. Your old key no longer works.` : "Your new key is shown below. Copy it now; it won't be shown again." });
            })
          }
        >
          Get a new access key
        </Button>
      </div>
      {newKey && <p className="rounded-lg bg-obsidian px-3 py-3 font-mono break-all text-cyan select-all">{newKey}</p>}
      <label className="flex items-start gap-2 text-sm">
        <input
          type="checkbox"
          className="mt-1"
          checked={autoCamera}
          onChange={(e) => {
            setAutoCamera(e.target.checked);
            try {
              localStorage.setItem(AUTO_CAMERA_KEY, e.target.checked ? "on" : "off");
            } catch {
              /* lasts for this session only */
            }
          }}
        />
        <span>
          Open the camera in selfie view when I sign in on my phone
          <span className="block text-[11px] text-muted">The camera is only shared with the assistant when you tap the shutter or turn on Live.</span>
        </span>
      </label>
      <Result value={result} />
    </Card>
  );
}

type Linked = { id: string; label: string; email: string | null };

/** Link or remove "Sign in with Google / Microsoft" for the signed-in person. */
function SignInCard() {
  const [rows, setRows] = useState<Linked[]>([]);
  const [message, setMessage] = useState<{ ok: boolean; text: string }>();
  const load = useCallback(() => {
    api<{ providers: Linked[] }>("/api/auth/oidc/mine")
      .then((r) => setRows(r.providers))
      .catch(() => undefined);
  }, []);
  useEffect(() => {
    load();
    const url = new URL(window.location.href);
    const failed = url.searchParams.get("signin_error");
    const linked = url.searchParams.get("linked_signin");
    if (failed) setMessage({ ok: false, text: signInError(failed) });
    if (linked) setMessage({ ok: true, text: "Linked. You can now sign in with it." });
  }, [load]);

  const remove = async (id: string) => {
    setMessage(undefined);
    try {
      await api(`/api/auth/oidc/${id}`, { method: "DELETE" });
      setMessage({ ok: true, text: "Removed." });
    } catch (e) {
      setMessage({ ok: false, text: e instanceof ApiError ? e.message : "Couldn't remove it." });
    }
    load();
  };

  if (!rows.length) return null;
  return (
    <Card>
      <h3 className="font-semibold">Other ways to sign in</h3>
      {rows.map((p) => (
        <div key={p.id} className="flex flex-wrap items-center gap-2 text-sm">
          <span className="font-medium">{p.label}</span>
          {p.email ? <Badge tone="ok">Linked as {p.email}</Badge> : <Badge tone="muted">Not linked</Badge>}
          <span className="ml-auto">
            {p.email ? (
              <Button onClick={() => void remove(p.id)}>Remove</Button>
            ) : (
              <a href={`${BACKEND_URL}/api/auth/oidc/${p.id}/start?link=true`} className="rounded-lg border border-cyan px-3 py-1.5 text-sm text-cyan">
                Link {p.label}
              </a>
            )}
          </span>
        </div>
      ))}
      {message && <p className={`text-sm ${message.ok ? "text-ok" : "text-danger"}`}>{message.text}</p>}
    </Card>
  );
}

function SettingsPage() {
  const [providers, setProviders] = useState<ProvidersResponse>();
  const [accounts, setAccounts] = useState<Account[]>();
  const [banner, setBanner] = useState<{ ok: boolean; text: string }>();

  const load = useCallback(() => {
    api<ProvidersResponse>("/api/settings/providers").then(setProviders).catch(() => undefined);
    api<{ accounts: Account[] }>("/api/connectors").then((r) => setAccounts(r.accounts)).catch(() => undefined);
  }, []);

  useEffect(() => {
    load();
    const params = new URLSearchParams(window.location.search);
    if (params.get("connected")) {
      setBanner({ ok: true, text: `Connected ${params.get("connected")}${params.get("account") ? ` as ${params.get("account")}` : ""}.` });
    } else if (params.get("error")) {
      setBanner({ ok: false, text: params.get("error") ?? "Connection failed." });
    }
    if (params.size) window.history.replaceState(null, "", window.location.pathname);
  }, [load]);

  // Deep links from Help ("/settings/#connections"): scroll once the cards have loaded.
  const loaded = !!providers && !!accounts;
  useEffect(() => {
    if (loaded && window.location.hash) document.getElementById(window.location.hash.slice(1))?.scrollIntoView();
  }, [loaded]);

  const signOut = async () => {
    await api("/api/auth/logout", { method: "POST" });
    window.location.href = "/";
  };

  return (
    <main className="mx-auto max-w-3xl space-y-10 px-4 py-6 pb-[calc(4rem+env(safe-area-inset-bottom))]">
      <header className="flex items-center justify-between">
        <Link href="/" className="font-mono text-sm text-muted hover:text-cyan">
          ← Back to assistant
        </Link>
        <Button variant="danger" onClick={() => void signOut()}>
          Sign out
        </Button>
      </header>
      <h1 className="text-2xl font-semibold">Settings</h1>

      {banner && (
        <p className={`rounded-lg border px-3 py-2 text-sm ${banner.ok ? "border-ok/40 bg-ok/10 text-ok" : "border-danger/40 bg-danger/10 text-danger"}`}>{banner.text}</p>
      )}

      <Section id="account" title="My account" description="Your profile, photo and access key.">
        <AccountCard />
        <SignInCard />
      </Section>

      <Section id="providers" title="AI providers" description="Paste API keys here; they're encrypted on your server. Keys in .env work too, but keys saved here take priority.">
        <div className="space-y-3">{providers?.providers.map((p) => <ProviderCard key={p.name} provider={p} onChange={load} />)}</div>
      </Section>

      {providers && (
        <Section id="routing" title="Which provider does what" description="Choose the default provider and model for each capability.">
          <RoutingCard data={providers} onChange={load} />
        </Section>
      )}

      <Section
        id="connections"
        title="Connections"
        description={
          <>
            Let the assistant work in your accounts. Sending, posting and ERP changes always ask for your approval first.
            Step-by-step setup: <code className="font-mono text-xs">docs/CONNECTORS.md</code>
          </>
        }
      >
        <div className="space-y-3">
          {accounts?.map((a) =>
            a.type === "oauth" ? (
              <OAuthCard key={a.name} account={a} onChange={load} />
            ) : a.name === "imap" ? (
              <ImapCard key={a.name} account={a} onChange={load} />
            ) : (
              <ErpCard key={a.name} account={a} onChange={load} />
            ),
          )}
        </div>
      </Section>

      <Section id="voice" title="Voice">
        <VoiceCard />
      </Section>

      <Section
        id="activity"
        title="Recent actions"
        description={
          <>
            Every external action the assistant attempted, with your decision.{" "}
            <Link href="/activity/" className="text-cyan underline">
              Open the full activity log
            </Link>{" "}
            to search, export and verify it.
          </>
        }
      >
        <ActivityCard />
      </Section>
    </main>
  );
}

export default function Settings() {
  return <AuthGate>{() => <SettingsPage />}</AuthGate>;
}
