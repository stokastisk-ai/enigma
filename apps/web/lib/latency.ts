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
  { key: "ttft", label: "Submit to first text on screen", source: "browser" },
  { key: "max_gap", label: "Longest pause between updates", source: "browser" },
  { key: "stream", label: "First stored to finished", source: "server" },
  { key: "complete", label: "Submit to finished on screen", source: "browser" },
] as const satisfies readonly { key: string; label: string; source: Source }[];

export type PhaseKey = (typeof PHASES)[number]["key"];
export type Sample = { jobId: string; status: string; at: number; values: Record<PhaseKey, number | null>; timing: ConnectorTiming | null };

const between = (a: number | null, b: number | null): number | null => (a === null || b === null || b < a ? null : b - a);
const ms = (s: string | null): number | null => (s ? Date.parse(s) : null);

export function buildSample(jobId: string, status: string, marks: Marks, server: ServerTimes, result: { ttft_ms?: number; timing?: ConnectorTiming } | null, at = Date.now()): Sample {
  const timing = result?.timing ?? null;
  const gaps = marks.updates.slice(1).map((t, i) => t - marks.updates[i]);
  return {
    jobId, status, at, timing,
    values: {
      submit_ack: between(marks.submit, marks.ack),
      queue_wait: between(ms(server.created_at), ms(server.claimed_at)),
      claim_to_stored: between(ms(server.claimed_at), ms(server.first_token_at)),
      model_first: result?.ttft_ms ?? null,
      first_store: timing?.first_commit_ms ?? null,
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

// ------------------------------------------------------------------ bounded in-memory store
const LIMIT = 100;
let samples: Sample[] = [];
const listeners = new Set<() => void>();
export const getSamples = (): Sample[] => samples;
export function record(s: Sample): void { samples = [...samples.filter((x) => x.jobId !== s.jobId), s].slice(-LIMIT); listeners.forEach((f) => f()); }
export function clearSamples(): void { samples = []; listeners.forEach((f) => f()); }
export function subscribeSamples(f: () => void): () => void { listeners.add(f); return () => { listeners.delete(f); }; }
