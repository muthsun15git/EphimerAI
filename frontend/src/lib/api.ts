// In production the UI is served from the same origin as the API.
// During `next dev` (port 3000) set NEXT_PUBLIC_BACKEND_URL=http://localhost:8000.
export const BACKEND_URL = (process.env.NEXT_PUBLIC_BACKEND_URL ?? "").replace(/\/$/, "");

export function wsUrl(path: string): string {
  const base = BACKEND_URL || window.location.origin;
  return base.replace(/^http/, "ws") + path;
}

export class ApiError extends Error {
  constructor(
    public status: number,
    message: string,
  ) {
    super(message);
  }
}

export async function api<T>(path: string, init: RequestInit = {}): Promise<T> {
  const res = await fetch(BACKEND_URL + path, {
    credentials: "include",
    ...init,
    headers: {
      ...(init.body && !(init.body instanceof FormData) ? { "Content-Type": "application/json" } : {}),
      ...init.headers,
    },
  });
  if (!res.ok) {
    let message = res.statusText;
    try {
      const body = await res.json();
      message = typeof body.detail === "string" ? body.detail : message;
    } catch {
      /* non-JSON error body */
    }
    throw new ApiError(res.status, message);
  }
  return (res.status === 204 ? undefined : await res.json()) as T;
}

export type Me = {
  user_id: string;
  display_name: string;
  /** false: a guest who still has to set up an account (they only see the onboarding). */
  registered: boolean;
  email_hint: string | null;
  phone: string | null;
  photo: boolean;
  /** whether this server can email access keys */
  mail_enabled: boolean;
  /** organisation role: owner | admin | member (null for a guest) */
  role?: "owner" | "admin" | "member" | null;
  department?: string;
};

export type HelpArticle = {
  id: string;
  title: string;
  summary: string;
  examples: string[];
  status: "ready" | "setup";
  setup: { needs: string[]; href: string } | null;
  body?: string;
};

export type HelpResponse = { articles: HelpArticle[]; suggestions: string[] };

export const fetchHelp = (q = "") => api<HelpResponse>(`/api/help${q ? `?q=${encodeURIComponent(q)}` : ""}`);
