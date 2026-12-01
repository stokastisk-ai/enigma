/**
 * Runtime state, decoded from a Firestore runtime document. Pure functions (no Firebase import) so they are unit-tested with `node --test`.
 *
 * The connector heartbeats every 60 s on Firebase (Spark quota budget), so a runtime is "online" for 2.5 heartbeat intervals and "stale" until
 * 10 minutes. A job is only claimed by a connector that is running, and pending jobs expire after JOB_DEADLINE_S, so accepting prompts for a
 * "stale" runtime is bounded: the prompt either runs when the connector's next poll arrives or expires with a visible "deadline" error.
 */
export const ONLINE_S = 150;
export const STALE_S = 600;

export type RuntimeStatus = "online" | "stale" | "offline" | "never_connected" | "disabled";

/** Firestore Timestamp (anything with toDate()), {seconds, nanoseconds}, Date or ISO string -> Date. Invalid or absent -> null. */
export function toDate(v: unknown): Date | null {
  if (v == null) return null;
  let d: Date | null = null;
  if (v instanceof Date) d = v;
  else if (typeof (v as { toDate?: unknown }).toDate === "function") d = (v as { toDate: () => Date }).toDate();
  else if (typeof v === "object" && typeof (v as { seconds?: unknown }).seconds === "number") {
    const o = v as { seconds: number; nanoseconds?: number };
    d = new Date(o.seconds * 1000 + Math.floor((o.nanoseconds ?? 0) / 1e6));
  } else if (typeof v === "string") d = new Date(v);
  return d && Number.isFinite(d.getTime()) ? d : null;
}

export function runtimeStatus(d: Record<string, unknown>, now = Date.now()): { status: RuntimeStatus; heartbeat_age_s: number | null } {
  const hb = toDate(d.lastHeartbeatAt);
  const age = hb ? Math.round(Math.max((now - hb.getTime()) / 1000, 0) * 10) / 10 : null;
  if (d.disabled === true) return { status: "disabled", heartbeat_age_s: age };
  // A runtime that registered once but has no readable heartbeat is OFFLINE, never "never connected": that label only means "no connector ever ran".
  if (age == null) return { status: toDate(d.registeredAt) ? "offline" : "never_connected", heartbeat_age_s: null };
  return { status: age <= ONLINE_S ? "online" : age <= STALE_S ? "stale" : "offline", heartbeat_age_s: age };
}

export const isLiveStatus = (s: RuntimeStatus | null | undefined) => s === "online" || s === "stale";

type Pickable = { id: string; status: RuntimeStatus; is_mock: boolean };
const RANK: Record<RuntimeStatus, number> = { online: 0, stale: 1, offline: 2, never_connected: 3, disabled: 4 };

/**
 * The runtime the console shows. The DOCUMENT ID is authoritative: a persisted id is honoured only if it is in this project's list (names are not
 * unique; three runtimes in one workspace were all called "p1-kaggle-stokastisk"). Otherwise: live before dead, real before mock.
 */
export function pickRuntime<T extends Pickable>(runtimes: readonly T[], persistedId: string | null | undefined): T | null {
  if (persistedId) {
    const hit = runtimes.find((r) => r.id === persistedId);
    if (hit) return hit;
  }
  return [...runtimes].sort((a, b) => RANK[a.status] - RANK[b.status] || Number(a.is_mock) - Number(b.is_mock))[0] ?? null;
}

/** First 8 characters of a document id, for display next to (non-unique) names. */
export const shortId = (id: string | null | undefined) => (id ? id.slice(0, 8) : "—");
