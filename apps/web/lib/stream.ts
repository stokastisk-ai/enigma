/**
 * Reassembles a job's reply from its stored event batches. Events are applied strictly in sequence order, each exactly once, whatever order
 * or how often they arrive (a listener re-delivers everything after a reconnect); a `reset` discards the text of an abandoned attempt.
 */
import type { JobEvent } from "./types";

export type Assembly = { seq: number; text: string; chunks: number; waiting: Map<number, JobEvent> };

export const newAssembly = (): Assembly => ({ seq: 0, text: "", chunks: 0, waiting: new Map() });

/** Applies what can be applied. True if the reply advanced. */
export function applyEvents(a: Assembly, events: readonly JobEvent[]): boolean {
  for (const e of events) if (e.seq > a.seq) a.waiting.set(e.seq, e);
  let advanced = false;
  for (let next = a.waiting.get(a.seq + 1); next; next = a.waiting.get(a.seq + 1)) {
    a.waiting.delete(next.seq);
    a.seq = next.seq;
    if (next.kind === "reset") { a.text = ""; a.chunks = 0; }
    else if (next.kind === "delta" && next.text) { a.text += next.text; a.chunks += 1; }
    advanced = true;
  }
  return advanced;
}

/** Everything the job says it stored has been applied. The job document and its events arrive on separate listeners, in either order. */
export const isComplete = (a: Assembly, lastEventSeq: number): boolean => a.waiting.size === 0 && a.seq >= lastEventSeq;
