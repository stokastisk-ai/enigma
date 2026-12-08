/**
 * Opt-in request latency records, kept in this browser tab only (nothing is written to Firestore, nothing contains prompt or reply text).
 * Three clocks are involved and are never subtracted from one another: this browser (performance.now), Firestore server timestamps, and the
 * connector's own monotonic clock. A value that was not observed stays null, never zero.
 */
export type Source = "browser" | "server" | "connector";
export type Marks = { submit: number; ack: number | null; firstVisible: number | null; done: number | null; updates: number[] };
export type ServerTimes = { created_at: string | null; claimed_at: string | null; first_token_at: string | null; finished_at: string | null };
export type ConnectorTiming = { schema?: number; claim_ms?: number; first_content_ms?: number; first_commit_ms?: number; commits?: number; commit_p50_ms?: number; commit_max_ms?: number; send_retries?: number; flush_interval_ms?: number; profile?: string; http?: string; connector_version?: string };

export const PHASES = [
  { key: "submit_ack", label: "Submit to stored", source: "browser" },
  { key: "queue_wait", label: "Waiting for the runtime", source: "server" },
  { key: "claim_to_stored", label: "Claimed to first text stored", source: "server" },
  { key: "model_first", label: "Model to first text", source: "connector" },
  { key: "first_store", label: "First text to stored", source: "connector" },
  { key: "first_received", label: "Submit to first text received", source: "browser" },
  { key: "ttft", label: "Submit to first text on screen", source: "browser" },
  { key: "max_gap", label: "Longest pause between updates", source: "browser" },
  { key: "stream", label: "First stored to finished", source: "server" },
  { key: "complete", label: "Submit to finished on screen", source: "browser" },
] as const satisfies readonly { key: string; label: string; source: Source }[];

export type PhaseKey = (typeof PHASES)[number]["key"];
export type Sample = { jobId: string; status: string; at: number; values: Record<PhaseKey, number | null>; timing: ConnectorTiming | null;
  model: string | null; tp: number | null; pp: number | null; finishReason: string | null; gaps: number[] };
export type ResultInfo = { ttft_ms?: number; timing?: ConnectorTiming; model?: string; tp?: number; pp?: number; finish_reason?: string };

const between = (a: number | null, b: number | null): number | null => (a === null || b === null || b < a ? null : b - a);
const ms = (s: string | null): number | null => (s ? Date.parse(s) : null);

export function buildSample(jobId: string, status: string, marks: Marks, server: ServerTimes, result: ResultInfo | null, at = Date.now()): Sample {
  const timing = result?.timing ?? null;
  const gaps = marks.updates.slice(1).map((t, i) => t - marks.updates[i]);
  return {
    jobId, status, at, timing, model: result?.model ?? null, tp: result?.tp ?? null, pp: result?.pp ?? null, finishReason: result?.finish_reason ?? null, gaps,
    values: {
      submit_ack: between(marks.submit, marks.ack),
      queue_wait: between(ms(server.created_at), ms(server.claimed_at)),
      claim_to_stored: between(ms(server.claimed_at), ms(server.first_token_at)),
      model_first: result?.ttft_ms ?? null,
      first_store: timing?.first_commit_ms ?? null,
      first_received: between(marks.submit, marks.updates[0] ?? null),
      ttft: between(marks.submit, marks.firstVisible),
      max_gap: gaps.length ? Math.max(...gaps) : null,
      stream: between(ms(server.first_token_at), ms(server.finished_at)),
      complete: between(marks.submit, marks.done),
    },
  };
}

/** Nearest-rank percentile; null without data. */
export function percentile(values: readonly number[], q: number): number | null {
  if (!values.length) return null;
  const s = [...values].sort((a, b) => a - b);
  return s[Math.max(0, Math.ceil((q / 100) * s.length) - 1)];
}

export type Summary = { key: PhaseKey; label: string; source: Source; last: number | null; n: number; p50: number | null; p95: number | null; p99: number | null };

/** Percentiles over successful requests only; `last` is the newest request whatever its outcome. */
export function summarize(samples: readonly Sample[]): Summary[] {
  const ok = samples.filter((s) => s.status === "succeeded");
  const newest = samples[samples.length - 1];
  return PHASES.map((p) => {
    const v = ok.map((s) => s.values[p.key]).filter((x): x is number => x !== null);
    return { ...p, last: newest?.values[p.key] ?? null, n: v.length, p50: percentile(v, 50), p95: percentile(v, 95), p99: percentile(v, 99) };
  });
}

// ------------------------------------------------------------------ export (explicit download only; no prompt, reply, account or job id)
export type ExportSample = { job: string; status: string; recorded_at: string; profile: string | null; connector_version: string | null; http: string | null;
  model: string | null; tp: number | null; pp: number | null; finish_reason: string | null; values: Record<PhaseKey, number | null>; update_gaps_ms: number[] };
export type Export = { schema: "enigma-latency-export"; schema_version: 1; units: "ms"; exported_at: string; sample_count: number;
  method: Record<string, string>; sources: Record<PhaseKey, Source>; samples: ExportSample[] };

/** The same short hash as the connector's latencyrun.pseudonym, so a notebook can match samples without seeing job ids. */
export async function pseudonym(jobId: string): Promise<string> {
  const digest = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(jobId));
  return Array.from(new Uint8Array(digest).slice(0, 6), (b) => b.toString(16).padStart(2, "0")).join("");
}

const round = (x: number | null): number | null => (x === null ? null : Math.round(x * 10) / 10);

export async function buildExport(list: readonly Sample[], now = new Date()): Promise<Export> {
  const out = await Promise.all(list.map(async (s): Promise<ExportSample> => ({
    job: await pseudonym(s.jobId), status: s.status, recorded_at: new Date(s.at).toISOString(), profile: s.timing?.profile ?? null,
    connector_version: s.timing?.connector_version ?? null, http: s.timing?.http ?? null, model: s.model, tp: s.tp, pp: s.pp, finish_reason: s.finishReason,
    values: Object.fromEntries(PHASES.map((p) => [p.key, round(s.values[p.key])])) as Record<PhaseKey, number | null>, update_gaps_ms: s.gaps.map((g) => round(g)!),
  })));
  return {
    schema: "enigma-latency-export", schema_version: 1, units: "ms", exported_at: now.toISOString(), sample_count: out.length,
    method: {
      browser: "performance.now in this tab, from the Send action",
      first_received: "the Firestore listener delivered the first reply text",
      ttft: "the animation frame after React committed the first reply text",
      complete: "the listener delivered the finished job and all its text batches",
      server: "differences of Firestore server timestamps",
      connector: "the connector's monotonic clock",
      clocks: "never subtracted across sources",
    },
    sources: Object.fromEntries(PHASES.map((p) => [p.key, p.source])) as Record<PhaseKey, Source>, samples: out,
  };
}

const cell = (v: string | number | null): string => {
  if (v === null) return "";
  const t = String(v);
  const safe = /^[=+\-@\t\r]/.test(t) ? `'${t}` : t;                         // never a spreadsheet formula
  return /[",\n\r]/.test(safe) ? `"${safe.replace(/"/g, '""')}"` : safe;
};

export function toCsv(e: Export): string {
  const head = ["job", "status", "recorded_at", "profile", "connector_version", "http", "model", "tp", "pp", "finish_reason", ...PHASES.map((p) => `${p.key}_ms_${p.source}`), "update_gaps_ms_browser"];
  const rows = e.samples.map((s) => [s.job, s.status, s.recorded_at, s.profile, s.connector_version, s.http, s.model, s.tp, s.pp, s.finish_reason,
    ...PHASES.map((p) => s.values[p.key]), s.update_gaps_ms.join(" ")].map(cell).join(","));
  return [head.join(","), ...rows].join("\r\n") + "\r\n";
}

// ------------------------------------------------------------------ bounded in-memory store
const LIMIT = 100;
let samples: Sample[] = [];
const listeners = new Set<() => void>();
export const getSamples = (): Sample[] => samples;
export function record(s: Sample): void { samples = [...samples.filter((x) => x.jobId !== s.jobId), s].slice(-LIMIT); listeners.forEach((f) => f()); }
export function clearSamples(): void { samples = []; listeners.forEach((f) => f()); }
let scope: string | null = null;
/** Samples belong to one account and workspace: a change of either discards them. */
export function setScope(next: string): void { if (scope !== null && scope !== next) clearSamples(); scope = next; }
export function subscribeSamples(f: () => void): () => void { listeners.add(f); return () => { listeners.delete(f); }; }
