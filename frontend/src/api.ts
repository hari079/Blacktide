// Typed client for the AquaTrace /api/v1 surface. Types come from contracts/api-types.ts (generated).
import type { components } from "@contracts/api-types";

export type S = components["schemas"];
export type Meta = S["services__api__v1__common__Meta"];
export interface Envelope<T> { data: T; meta: Meta }
export interface Page<T> { data: T[]; next_cursor: string | null; meta: Meta }

const BASE = (import.meta.env.VITE_API_BASE_URL as string | undefined) ?? "";
const KEY = "aquatrace.tokens";

export interface Tokens { access_token: string; refresh_token: string; role: string; username: string }

export const tokenStore = {
  get(): Tokens | null {
    try { return JSON.parse(localStorage.getItem(KEY) ?? "null"); } catch { return null; }
  },
  set(t: Tokens | null) {
    try { t ? localStorage.setItem(KEY, JSON.stringify(t)) : localStorage.removeItem(KEY); } catch { /* private mode */ }
  },
};

/** Readable text for an API error body: a string detail, or FastAPI's [{loc, msg}] list. */
function describe(code: string, detail: unknown): string {
  if (typeof detail === "string") return detail;
  if (Array.isArray(detail)) {
    const parts = detail.map((d: { loc?: unknown[]; msg?: string }) => {
      const where = (d.loc ?? []).filter((x) => x !== "body").join(".");
      return where ? `${where}: ${d.msg ?? "invalid"}` : d.msg ?? "invalid";
    });
    if (parts.length) return parts.join("; ");
  }
  return code;
}

export class ApiError extends Error {
  constructor(public status: number, public code: string, public detail: unknown) {
    super(describe(code, detail));
  }
}

let refreshing: Promise<boolean> | null = null;

async function refresh(): Promise<boolean> {
  const t = tokenStore.get();
  if (!t) return false;
  const r = await fetch(`${BASE}/api/v1/auth/refresh`, {
    method: "POST", headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ refresh_token: t.refresh_token }),
  });
  if (!r.ok) { tokenStore.set(null); return false; }
  const n = await r.json();
  tokenStore.set({ ...t, access_token: n.access_token, refresh_token: n.refresh_token, role: n.role });
  return true;
}

export async function api<T>(path: string, init: RequestInit & { query?: Record<string, unknown> } = {}): Promise<T> {
  const url = new URL(`${BASE}/api/v1${path}`, window.location.origin);
  for (const [k, v] of Object.entries(init.query ?? {})) {
    if (v === undefined || v === null || v === "") continue;
    (Array.isArray(v) ? v : [v]).forEach((x) => url.searchParams.append(k, String(x)));
  }
  const go = () => fetch(url, {
    ...init,
    headers: {
      ...(init.body ? { "Content-Type": "application/json" } : {}),
      ...(tokenStore.get() ? { Authorization: `Bearer ${tokenStore.get()!.access_token}` } : {}),
      ...init.headers,
    },
  });
  let r = await go();
  if (r.status === 401 && tokenStore.get()) {
    refreshing ??= refresh().finally(() => { refreshing = null; });
    if (await refreshing) r = await go();
  }
  if (!r.ok) {
    let body: { error?: string; detail?: unknown } = {};
    try { body = await r.json(); } catch { /* non-JSON */ }
    if (r.status === 401) window.dispatchEvent(new Event("aquatrace:logout"));
    throw new ApiError(r.status, body.error ?? String(r.status), body.detail ?? r.statusText);
  }
  const ct = r.headers.get("content-type") ?? "";
  return (ct.includes("json") ? r.json() : r.blob()) as Promise<T>;
}

export async function login(username: string, password: string): Promise<Tokens> {
  const r = await fetch(`${BASE}/api/v1/auth/token`, {
    method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ username, password }),
  });
  if (!r.ok) throw new ApiError(r.status, "unauthorized", "Invalid username or password");
  const t = await r.json();
  const tokens = { access_token: t.access_token, refresh_token: t.refresh_token, role: t.role, username };
  tokenStore.set(tokens);
  return tokens;
}

export function wsUrl(): string {
  const explicit = import.meta.env.VITE_WS_URL as string | undefined;
  if (explicit) return explicit;
  const proto = window.location.protocol === "https:" ? "wss" : "ws";
  return `${proto}://${window.location.host}/ws/v1/stream`;
}

// -- formatting --------------------------------------------------------------------------------
export const fmt = {
  int: (n: number | null | undefined) => (n == null ? "—" : Math.round(n).toLocaleString("en-GB")),
  num: (n: number | null | undefined, d = 1) => (n == null ? "—" : n.toLocaleString("en-GB", { maximumFractionDigits: d })),
  pct: (n: number | null | undefined, d = 0) => (n == null ? "—" : `${(n * 100).toFixed(d)}%`),
  ago: (iso: string | null | undefined) => {
    if (!iso) return "—";
    const s = (Date.now() - new Date(iso).getTime()) / 1000;
    if (s < 60) return `${Math.max(0, Math.round(s))}s ago`;
    if (s < 3600) return `${Math.round(s / 60)}m ago`;
    if (s < 86400) return `${Math.round(s / 3600)}h ago`;
    return `${Math.round(s / 86400)}d ago`;
  },
  time: (iso: string | null | undefined) =>
    iso ? new Date(iso).toLocaleString("en-GB", { day: "2-digit", month: "short", hour: "2-digit", minute: "2-digit" }) : "—",
  label: (s: string | null | undefined) => (s ? s.replace(/_/g, " ") : "unknown"),
};
