/**
 * HTTP client: one place that knows about keys, errors, and JSON.
 *
 * The API key lives in `sessionStorage`, not `localStorage`. It is a credential for
 * a war room, and the difference matters: session storage dies with the tab, so an
 * operator who closes the browser on a shared machine does not leave a live key
 * behind. The honest caveat is that any XSS on this origin can read either store —
 * which is why the key is never rendered back into the page.
 */

const KEY_STORAGE = "ie.apiKey";

export class ApiError extends Error {
  readonly status: number;

  constructor(status: number, message: string) {
    super(message);
    this.name = "ApiError";
    this.status = status;
  }

  get isUnauthorized(): boolean {
    return this.status === 401 || this.status === 403;
  }

  get isNotFound(): boolean {
    return this.status === 404;
  }
}

export function getApiKey(): string | null {
  try {
    return sessionStorage.getItem(KEY_STORAGE);
  } catch {
    // Private-mode browsers can throw on storage access. Degrade to "no key"
    // rather than breaking the whole page.
    return null;
  }
}

export function setApiKey(key: string | null): void {
  try {
    if (key === null || key.trim() === "") {
      sessionStorage.removeItem(KEY_STORAGE);
    } else {
      sessionStorage.setItem(KEY_STORAGE, key.trim());
    }
  } catch {
    // Ignored: the caller's UI state is the source of truth for this session.
  }
}

export function hasApiKey(): boolean {
  return getApiKey() !== null;
}

interface RequestOptions {
  method?: "GET" | "POST" | "PATCH" | "DELETE";
  body?: unknown;
  signal?: AbortSignal;
  /** Send the API key. Only requests that need it should ask for it. */
  auth?: boolean;
}

/** Pull a useful message out of FastAPI's error shapes. */
function describeError(payload: unknown, status: number): string {
  if (typeof payload === "string" && payload.trim()) return payload;
  if (payload && typeof payload === "object" && "detail" in payload) {
    const detail = (payload as { detail: unknown }).detail;
    if (typeof detail === "string") return detail;
    // A 422 from Pydantic is a list of {loc, msg, type}.
    if (Array.isArray(detail)) {
      const parts = detail
        .map((item) => {
          if (item && typeof item === "object" && "msg" in item) {
            const loc = "loc" in item && Array.isArray(item.loc) ? item.loc.join(".") : "";
            return loc ? `${loc}: ${String(item.msg)}` : String(item.msg);
          }
          return typeof item === "string" ? item : null;
        })
        .filter((part): part is string => Boolean(part));
      if (parts.length) return parts.join("; ");
    }
  }
  return `Request failed with status ${status}`;
}

export async function request<T>(path: string, options: RequestOptions = {}): Promise<T> {
  const { method = "GET", body, signal, auth = false } = options;
  const headers: Record<string, string> = { Accept: "application/json" };

  if (body !== undefined) headers["Content-Type"] = "application/json";
  if (auth) {
    const key = getApiKey();
    if (!key) throw new ApiError(401, "No API key. Add one in Admin → Connect.");
    headers["X-API-Key"] = key;
  }

  let response: Response;
  try {
    response = await fetch(path, {
      method,
      headers,
      body: body === undefined ? undefined : JSON.stringify(body),
      ...(signal ? { signal } : {}),
    });
  } catch (error) {
    if (error instanceof DOMException && error.name === "AbortError") throw error;
    throw new ApiError(0, "Cannot reach the API. Is it running?");
  }

  if (response.status === 204) return undefined as T;

  const text = await response.text();
  let parsed: unknown = null;
  if (text) {
    try {
      parsed = JSON.parse(text);
    } catch {
      parsed = text;
    }
  }

  if (!response.ok) {
    throw new ApiError(response.status, describeError(parsed, response.status));
  }
  return parsed as T;
}