/**
 * Browser data client. Production has no server: calls are answered by lib/firebase/router.ts directly against Cloud Firestore with the
 * signed-in user's Firebase credentials, and every access is enforced by firebase/firestore.rules. The (path, options) signature is the one
 * the former same-origin BFF used, so pages and hooks are unchanged.
 */
export class ApiFailure extends Error {
  constructor(public status: number, public code: string, message: string, public correlationId?: string, public extra: Record<string, unknown> = {}) {
    super(message);
  }
  get isOfflineish() { return this.status === 0 || this.status === 502 || this.status === 503 || this.status === 504; }
}

export async function api<T>(path: string, opts: { method?: "GET" | "POST"; body?: unknown; headers?: Record<string, string>; signal?: AbortSignal } = {}): Promise<T> {
  if (opts.signal?.aborted) throw new DOMException("aborted", "AbortError");
  const { route, RouteError } = await import("./firebase/router");
  try {
    return (await route(opts.method ?? "GET", path, opts.body as Record<string, unknown> | undefined, opts.headers)) as T;
  } catch (e) {
    if (e instanceof RouteError) throw new ApiFailure(e.status, e.code, e.message, undefined, e.extra);
    if ((e as Error)?.name === "AbortError") throw e;
    throw new ApiFailure(0, "network_error", "Cannot reach Firebase. Check your connection.");
  }
}

export const newKey = () => (typeof crypto !== "undefined" && "randomUUID" in crypto ? crypto.randomUUID() : `k-${Date.now()}-${Math.random().toString(36).slice(2)}`);
