// Minimal typed fetch helper. Throws on non-2xx so TanStack Query can handle
// errors; includes credentials so the session cookie rides along.

import { API_BASE } from "@/config";

export class ApiError extends Error {
  constructor(
    public status: number,
    public detail: string,
  ) {
    super(`${status} ${detail}`);
    this.name = "ApiError";
  }
}

/**
 * Read the reason out of an error answer's body. FastAPI sends `detail` as a
 * string, or for a validation error as a list of `{loc, msg}`.
 */
function errorDetail(body: string, statusText: string): string {
  // HTTP/2 has no status text.
  const fallback = statusText || "request failed";
  try {
    const detail: unknown = JSON.parse(body)?.detail;
    if (typeof detail === "string") return detail || fallback;
    if (Array.isArray(detail)) {
      const messages = detail
        .filter((item) => typeof item?.msg === "string")
        .map((item) => {
          // loc starts with where the value was sent: "body", "query", …
          const field = Array.isArray(item.loc) ? item.loc.slice(1).join(".") : "";
          return field ? `${field}: ${item.msg}` : item.msg;
        });
      return messages.join("; ") || fallback;
    }
  } catch {
    // Body wasn't JSON.
  }
  return fallback;
}

type Method = "GET" | "POST" | "PUT" | "PATCH" | "DELETE";

interface RequestOptions {
  method?: Method;
  body?: unknown;
  signal?: AbortSignal;
  headers?: Record<string, string>;
}

export async function api<T>(
  path: string,
  options: RequestOptions = {},
): Promise<T> {
  const url = path.startsWith("http") ? path : `${API_BASE}${path}`;
  const init: RequestInit = {
    method: options.method ?? "GET",
    credentials: "include",
    signal: options.signal,
    headers: {
      Accept: "application/json",
      ...(options.body !== undefined ? { "Content-Type": "application/json" } : {}),
      ...options.headers,
    },
  };
  if (options.body !== undefined) {
    init.body = JSON.stringify(options.body);
  }

  const response = await fetch(url, init);

  if (!response.ok) {
    const body = await response.text().catch(() => "");
    throw new ApiError(response.status, errorDetail(body, response.statusText));
  }

  if (response.status === 204) return undefined as T;
  return (await response.json()) as T;
}

export interface UploadProgress {
  loaded: number;
  total: number;
}

export interface UploadOptions {
  onProgress?: (progress: UploadProgress) => void;
  signal?: AbortSignal;
}

/**
 * POST a form like `api()` does, reporting how much of it has been sent,
 * which fetch can't. Fails as `api()` does: ApiError for an error answer,
 * TypeError without an answer, the signal's reason when aborted. Resolves
 * with the status and the parsed body, undefined if that isn't JSON.
 */
export function uploadForm(
  path: string,
  form: FormData,
  { onProgress, signal }: UploadOptions = {},
): Promise<{ status: number; body: unknown }> {
  return new Promise((resolve, reject) => {
    signal?.throwIfAborted();

    const xhr = new XMLHttpRequest();
    xhr.open("POST", `${API_BASE}${path}`);
    xhr.withCredentials = true;
    xhr.setRequestHeader("Accept", "application/json");

    xhr.upload.addEventListener("progress", (e) => {
      if (e.lengthComputable) onProgress?.({ loaded: e.loaded, total: e.total });
    });
    xhr.addEventListener("load", () => {
      if (xhr.status < 200 || xhr.status >= 300) {
        reject(new ApiError(xhr.status, errorDetail(xhr.responseText, xhr.statusText)));
        return;
      }
      let body: unknown;
      try {
        body = JSON.parse(xhr.responseText);
      } catch {
        // Left undefined for the caller to judge.
      }
      resolve({ status: xhr.status, body });
    });
    xhr.addEventListener("error", () => reject(new TypeError("network error")));
    xhr.addEventListener("abort", () =>
      reject(signal?.reason ?? new DOMException("upload aborted", "AbortError")),
    );

    const abort = () => xhr.abort();
    signal?.addEventListener("abort", abort);
    xhr.addEventListener("loadend", () => signal?.removeEventListener("abort", abort));

    xhr.send(form);
  });
}
