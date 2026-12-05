/**
 * Runtime state, decoded from a Firestore runtime document. Pure functions (no Firebase import) so they are unit-tested with `node --test`.
 *
 * The connector heartbeats every 60 s on Firebase (Spark quota budget), so a runtime is "online" for 2.5 heartbeat intervals and "stale" until
 * 10 minutes. A job is only claimed by a connector that is running, and pending jobs expire after JOB_DEADLINE_S, so accepting prompts for a
 * "stale" runtime is bounded: the prompt either runs when the connector's next poll arrives or expires with a visible "deadline" error.
 */
export const ONLINE_S = 150;
export const STALE_S = 600;

export type RuntimeStatus = "online" | "stale" | "stopped" | "disconnected" | "offline" | "never_connected" | "disabled";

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

/**
 * ``activeRun`` is the run document named by the runtime's activeRunId, when the caller could read it. A connector that stops cleanly marks
 * that run "ended" but leaves its last heartbeat behind: without the run the runtime would look online for another ONLINE_S seconds.
 *   stopped      - the run was closed by the connector itself (clean stop); no prompt can be claimed any more.
 *   disconnected - the heartbeat has run out (or the run was aborted) although the connector never closed the run cleanly.
 * Without the run document only the heartbeat is judged. Idle is not a state: it cannot be told from "online" without reading the jobs.
 */
export function runtimeStatus(d: Record<string, unknown>, now = Date.now(), activeRun?: { status?: unknown } | null):
  { status: RuntimeStatus; heartbeat_age_s: number | null } {
  const hb = toDate(d.lastHeartbeatAt);
  const age = hb ? Math.round(Math.max((now - hb.getTime()) / 1000, 0) * 10) / 10 : null;
  if (d.disabled === true) return { status: "disabled", heartbeat_age_s: age };
  // A runtime that registered once but has no readable heartbeat is OFFLINE, never "never connected": that label only means "no connector ever ran".
  if (age == null) return { status: toDate(d.registeredAt) ? "offline" : "never_connected", heartbeat_age_s: null };
  const beat: RuntimeStatus = age <= ONLINE_S ? "online" : age <= STALE_S ? "stale" : "offline";
  if (activeRun?.status === "ended") return { status: "stopped", heartbeat_age_s: age };
  if (activeRun?.status === "aborted" || (activeRun?.status === "active" && beat === "offline")) return { status: "disconnected", heartbeat_age_s: age };
  return { status: beat, heartbeat_age_s: age };
}

export const isLiveStatus = (s: RuntimeStatus | null | undefined) => s === "online" || s === "stale";

type Pickable = { id: string; status: RuntimeStatus; is_mock: boolean };
const RANK: Record<RuntimeStatus, number> = { online: 0, stale: 1, disconnected: 2, stopped: 2, offline: 2, never_connected: 3, disabled: 4 };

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

/**
 * Freshness of an observation, judged against the cadence that produces it (not against the browser's poll interval).
 * Samples: the connector samples every second but publishes one batch every 30 s (Spark write budget), so the newest sample a healthy runtime
 * can show is up to ~30 s old plus upload and poll delay. Heartbeats: every 60 s, so they use the runtime-status thresholds above.
 * "skew": the timestamp lies well in the future, i.e. the runtime's and this browser's clocks disagree and no age can be trusted.
 */
export const SAMPLE_LIVE_S = 45;
export const SAMPLE_STALE_S = 120;
export const SKEW_S = 30;
export type FreshnessKind = "none" | "live" | "stale" | "old" | "skew";
export function freshnessKind(ageS: number | null | undefined, source: "sample" | "heartbeat" = "sample"): FreshnessKind {
  if (ageS == null) return "none";
  if (ageS < -SKEW_S) return "skew";
  const [live, stale] = source === "heartbeat" ? [ONLINE_S, STALE_S] : [SAMPLE_LIVE_S, SAMPLE_STALE_S];
  return ageS <= live ? "live" : ageS <= stale ? "stale" : "old";
}

/**
 * A run still marked "active" that no connector can be writing to. Display only: nothing is changed in Firestore (a connector that is killed
 * cannot close its run; the next registration of that runtime marks it "aborted"). Unknown runtimes are left unlabelled.
 */
export function staleRunReason(run: { id: string; runtime_id: string; status: string },
  runtimes: readonly { id: string; status: RuntimeStatus; active_run_id: string | null }[]): string | null {
  if (run.status !== "active") return null;
  const rt = runtimes.find((r) => r.id === run.runtime_id);
  if (!rt) return null;
  if (rt.active_run_id !== run.id) return "superseded by a later session";
  return rt.status === "offline" || rt.status === "disconnected" || rt.status === "never_connected" ? "runtime offline, run never closed" : null;
}

/** Physical GPU indices the connector declared for the model server; null when it declared none (detected devices are not assumed to be used). */
export function assignedGpus(capabilities: Record<string, unknown> | null | undefined): number[] | null {
  const a = (capabilities?.parallelism as { assigned_gpus?: unknown } | undefined)?.assigned_gpus;
  return Array.isArray(a) && a.length > 0 && a.every((x) => Number.isInteger(x) && (x as number) >= 0) ? (a as number[]) : null;
}
