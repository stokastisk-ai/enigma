/**
 * Categorised, bounded error presentation. Firestore error messages can embed a ~400-character index-creation URL; shown raw, it overflowed the
 * dashboard. Pure (no Firebase import) so it is unit-tested with `node --test`.
 */
export type ErrorCategory =
  | "missing_index" | "permission_denied" | "unauthenticated" | "quota_exhausted" | "network_unavailable" | "runtime_not_found" | "runtime_offline" | "other";

export type Classified = { status: number; code: string; message: string; extra: { category: ErrorCategory; detail?: string; index_url?: string } };

const INDEX_URL = /https:\/\/console\.firebase\.google\.com\/[^\s"'<>)]+/;
const MAX_DETAIL = 600;

/** Drop credentials that should never be in an error message anyway (defence in depth) and bound the length. */
export function sanitizeDetail(s: string): string {
  return s
    .replace(/efb1\.[A-Za-z0-9_-]{8,}/g, "<redacted>")
    .replace(/\beyJ[A-Za-z0-9_-]{6,}\.[A-Za-z0-9_-]{6,}\.[A-Za-z0-9_-]{6,}/g, "<redacted>")
    .replace(/(?:bearer)\s+[A-Za-z0-9._~+/=-]{8,}/gi, "Bearer <redacted>")
    .slice(0, MAX_DETAIL);
}

/** Firestore client error code (e.g. "failed-precondition") + message -> category, a short user-facing message and safe technical details. */
export function classifyFirestoreError(code: string, rawMessage: string): Classified {
  const msg = String(rawMessage ?? "");
  const detail = sanitizeDetail(msg);
  if (/requires an index|index is currently building/i.test(msg)) {
    const url = msg.match(INDEX_URL)?.[0];
    return { status: 503, code: "missing_index", message: "Firestore query unavailable. A required database index is missing or still building.",
      extra: { category: "missing_index", detail, ...(url ? { index_url: url } : {}) } };
  }
  switch (code) {
    case "permission-denied":
      return { status: 403, code: "forbidden", message: "You do not have access to this (or your session has no workspace role).", extra: { category: "permission_denied", detail } };
    case "unauthenticated":
      return { status: 401, code: "unauthorized", message: "Your session has expired. Sign in again.", extra: { category: "unauthenticated", detail } };
    case "resource-exhausted":
      return { status: 429, code: "quota_exhausted", message: "Enigma's free Firebase daily quota is used up. It resets at midnight Pacific time.", extra: { category: "quota_exhausted", detail } };
    case "unavailable": case "deadline-exceeded":
      return { status: 503, code: "unavailable", message: "Firebase is temporarily unreachable. Retrying…", extra: { category: "network_unavailable", detail } };
    case "not-found":
      return { status: 404, code: "not_found", message: "not found", extra: { category: "other", detail } };
    default:
      return { status: 500, code: code || "error", message: "The request failed. See the technical details.", extra: { category: "other", detail } };
  }
}

/** Category for an error the router raised itself (no Firestore code). */
export function categoryOf(code: string, extra: Record<string, unknown> | undefined): ErrorCategory {
  const c = extra?.category;
  if (typeof c === "string") return c as ErrorCategory;
  if (code === "runtime_not_found") return "runtime_not_found";
  if (code === "runtime_offline") return "runtime_offline";
  if (code === "network_error") return "network_unavailable";
  if (code === "unauthorized") return "unauthenticated";
  if (code === "forbidden") return "permission_denied";
  return "other";
}
