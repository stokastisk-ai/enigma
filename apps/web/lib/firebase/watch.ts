"use client";
/**
 * Reactive reads for the Playground: Firestore listeners delivered straight to the caller, instead of polling a cached snapshot. Listeners
 * belong to the caller and close with it. Authorisation is done by the Security Rules, exactly as for every other read.
 */
import { collection, doc, getDocsFromServer, limitToLast, onSnapshot, orderBy, query, serverTimestamp, writeBatch, type DocumentData, type QueryDocumentSnapshot } from "firebase/firestore";
import { db } from "./client";
import { JOB_DEADLINE_S, messageView, toRouteError, wsOf, type RouteError } from "./router";
import { toDate } from "./runtime-state";
import type { JobEvent, JobStatus, JobView, Message } from "../types";

export type Stop = () => void;
export type JobState = Omit<JobView, "events" | "runtime_status" | "conversation_id"> & { created_at: string | null; claimed_at: string | null; first_token_at: string | null; finished_at: string | null };
export type JobHandlers = { job: (j: JobState, offline: boolean) => void; events: (e: JobEvent[]) => void; error: (e: RouteError) => void };

const iso = (v: unknown): string | null => toDate(v)?.toISOString() ?? null;
const batchEvents = (docs: QueryDocumentSnapshot<DocumentData>[]): JobEvent[] =>
  docs.flatMap((d) => (d.get("events") ?? []) as JobEvent[]).map((e) => ({ seq: e.seq, kind: e.kind, text: e.text ?? null }));

/** Runs `open` once the workspace of `id` is known; the returned function stops it at any point, also before it has opened. */
function lazily(kind: "conversations" | "jobs", id: string, open: (ws: string) => Stop[], fail: (e: RouteError) => void): Stop {
  let stopped = false;
  let stops: Stop[] = [];
  wsOf(kind, id).then((ws) => { if (!stopped) stops = open(ws); }).catch((e) => { if (!stopped) fail(toRouteError(e)); });
  return () => { stopped = true; stops.forEach((s) => s()); stops = []; };
}

export function watchMessages(conversationId: string, next: (items: Message[]) => void, fail: (e: RouteError) => void): Stop {
  return lazily("conversations", conversationId, (ws) => [onSnapshot(
    query(collection(db(), `workspaces/${ws}/conversations/${conversationId}/messages`), orderBy("createdAt"), limitToLast(200)),
    (s) => next(s.docs.map(messageView)), (e) => fail(toRouteError(e)))], fail);
}

export function watchJob(jobId: string, h: JobHandlers): Stop {
  return lazily("jobs", jobId, (ws) => {
    const ref = doc(db(), `workspaces/${ws}/jobs/${jobId}`);
    let expiry: ReturnType<typeof setTimeout> | undefined;
    const fail = (e: unknown) => h.error(toRouteError(e));
    const job = onSnapshot(ref, { includeMetadataChanges: true }, (s) => {
      const d = s.data({ serverTimestamps: "estimate" });
      if (!d) { if (!s.metadata.fromCache) h.error(toRouteError({ code: "not-found" })); return; }
      const real = s.data()!;                                            // timestamps the server has not set yet are null, not estimates
      clearTimeout(expiry);
      // housekeeping without a server: a pending job past its deadline is marked expired by whoever looks at it (rules check the clock)
      if (d.status === "pending" && toDate(d.createdAt)) {
        const wait = toDate(d.createdAt)!.getTime() + (JOB_DEADLINE_S + 5) * 1000 - Date.now();
        expiry = setTimeout(() => { void writeBatch(db()).update(ref, { status: "expired", finishedAt: serverTimestamp(), errorCode: "deadline", errorMessage: "job was not completed before its deadline" }).commit().catch(() => {}); }, Math.max(0, wait));
      }
      h.job({ job_id: jobId, status: d.status as JobStatus, runtime_id: d.runtimeId, attempt: d.attempt, last_event_seq: d.lastEventSeq,
        error_code: d.errorCode ?? null, error_message: d.errorMessage ?? null, result: d.result ? { ...d.result, text_sha256: d.result.textSha256 } : null,
        assistant_message_id: d.assistantMessageId ?? null, created_at: iso(real.createdAt), claimed_at: iso(real.claimedAt),
        first_token_at: iso(real.firstTokenAt), finished_at: iso(real.finishedAt) }, s.metadata.fromCache && !s.metadata.hasPendingWrites);
    }, fail);
    const events = onSnapshot(query(collection(db(), `workspaces/${ws}/jobs/${jobId}/events`), orderBy("firstSeq")),
      (s) => h.events(batchEvents(s.docChanges().filter((c) => c.type === "added").map((c) => c.doc))), fail);
    return [job, events, () => clearTimeout(expiry)];
  }, h.error);
}

/** One authoritative read of every stored batch: used if a finished job's events have not all arrived on the listener. */
export async function readJobEvents(jobId: string): Promise<JobEvent[]> {
  const ws = await wsOf("jobs", jobId);
  return batchEvents((await getDocsFromServer(query(collection(db(), `workspaces/${ws}/jobs/${jobId}/events`), orderBy("firstSeq")))).docs);
}
