/**
 * API client for the session-authenticated app. The CSRF header is sent on
 * unsafe methods because Django's middleware requires it.
 */
const BASE = import.meta.env.VITE_API_BASE ?? "";

function csrfToken(): string | null {
  const match = document.cookie.match(/(?:^|; )csrftoken=([^;]+)/);
  return match ? decodeURIComponent(match[1]) : null;
}

export class ApiError extends Error {
  readonly status: number;
  readonly detail: string;
  readonly body: unknown;

  constructor(status: number, detail: string, body?: unknown) {
    super(detail);
    this.status = status;
    this.detail = detail;
    this.body = body;
  }
}

async function request<T>(path: string, init: RequestInit = {}): Promise<T> {
  const headers = new Headers(init.headers);
  headers.set("Accept", "application/json");
  const method = (init.method ?? "GET").toUpperCase();
  if (init.body && !headers.has("Content-Type")) {
    headers.set("Content-Type", "application/json");
  }
  if (!["GET", "HEAD", "OPTIONS", "TRACE"].includes(method)) {
    const csrf = csrfToken();
    if (csrf) headers.set("X-CSRFToken", csrf);
  }

  const response = await fetch(`${BASE}${path}`, {
    ...init,
    headers,
    credentials: "include",
  });

  if (response.status === 204) return undefined as T;
  const contentType = response.headers.get("content-type") ?? "";
  const body = contentType.includes("application/json")
    ? await response.json().catch(() => ({}))
    : await response.text();

  if (!response.ok) {
    const detail =
      typeof body === "object" && body && "detail" in body
        ? String((body as { detail: unknown }).detail)
        : typeof body === "object" && body
          ? Object.entries(body).map(([field, errors]) => `${field}: ${Array.isArray(errors) ? errors.join(" ") : String(errors)}`).join(" · ") || `Request failed (${response.status})`
          : `Request failed (${response.status})`;
    throw new ApiError(response.status, detail, body);
  }
  return body as T;
}

export const api = {
  get: <T>(path: string, signal?: AbortSignal) => request<T>(path, { signal }),
  post: <T>(path: string, body?: unknown) =>
    request<T>(path, { method: "POST", body: body ? JSON.stringify(body) : undefined }),
  patch: <T>(path: string, body?: unknown) =>
    request<T>(path, { method: "PATCH", body: body ? JSON.stringify(body) : undefined }),
  del: <T>(path: string, body?: unknown) =>
    request<T>(path, { method: "DELETE", body: body ? JSON.stringify(body) : undefined }),
};

export interface Envelope {
  as_of: string;
  methodology_version: number;
  coverage: {
    complete_sweep: boolean;
    swept_at?: string;
    ads_covered?: number;
    deepest_rank?: number;
    stale?: boolean;
    age_hours?: number;
    reason?: string;
    /** bama.ir is refusing our requests, so nothing below is being refreshed. */
    source_blocked?: boolean;
    /** Coverage has holes, so a listing shown as active may already be sold. */
    removal_detection_paused?: boolean;
  };
  available?: boolean;
  reason?: string;
}

export interface Paginated<T> {
  count: number;
  next: string | null;
  previous: string | null;
  results: T[];
  /** Why this page was not listed, ready to show; `count` is null with it. */
  detail?: string;
}

/** A catalogue brand, as `/api/brands/` returns it. */
export interface Brand {
  slug: string;
  name_fa: string;
  ad_count: number;
}

export interface City {
  id: number;
  name_fa: string;
  province: string;
  ad_count: number;
}

/** One trim of a model, as `/api/models/<id>/variants/` returns it. */
export interface Variant {
  id: number;
  name_fa: string;
}
