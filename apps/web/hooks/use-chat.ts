"use client";
import { useCallback, useEffect, useRef, useState } from "react";
import { api, ApiFailure, newKey } from "@/lib/api";
import { buildSample, record, type Marks } from "@/lib/latency";
import { applyEvents, isComplete, newAssembly } from "@/lib/stream";
import { TERMINAL, type JobView, type Message } from "@/lib/types";
import type { JobState } from "@/lib/firebase/watch";

export type Transport = "idle" | "live";
export type Live = {
  jobId: string; status: JobView["status"]; text: string; chunks: number; startedAt: number; firstTokenAt: number | null; attempt: number;
  result: JobView["result"]; errorCode: string | null; errorMessage: string | null; reconnecting: boolean; transport: Transport;
};
export type SendParams = { runtimeId: string; content: string; maxTokens: number; temperature: number };

const watchers = () => import("@/lib/firebase/watch");
const failure = (e: { status: number; code: string; message: string; extra?: Record<string, unknown> }) => new ApiFailure(e.status, e.code, e.message, undefined, e.extra ?? {});

/**
 * Streaming chat for one conversation.
 *  - The job document and its event batches are Firestore listeners; deltas are applied strictly in sequence order and de-duplicated.
 *  - The message list is its own listener, so history is reconciled without touching the streamed text.
 *  - A listener that fails for a transient reason is reopened with back-off; the sequence cursor survives, so nothing is repeated.
 *  - The persisted assistant message replaces the live bubble once it arrives.
 */
export function useChat(conversationId: string | null, recordLatency = false) {
  const [stored, setStored] = useState<Message[]>([]);
  const [pending, setPending] = useState<Message[]>([]);
  const [live, setLive] = useState<Live | null>(null);
  const [error, setError] = useState<ApiFailure | null>(null);
  const [sending, setSending] = useState(false);
  const [loadingMsgs, setLoadingMsgs] = useState(false);

  const stopRef = useRef<() => void>(() => {});
  const lastSend = useRef<SendParams | null>(null);
  const convRef = useRef(conversationId);
  const marksRef = useRef<{ jobId: string; marks: Marks } | null>(null);
  const [hasLastSend, setHasLastSend] = useState(false);
  const [prevId, setPrevId] = useState(conversationId);
  // Reset per-conversation state while rendering (React's recommended pattern) instead of in an effect.
  if (prevId !== conversationId) { setPrevId(conversationId); setLive(null); setError(null); setStored([]); setPending([]); setLoadingMsgs(!!conversationId); }
  useEffect(() => { convRef.current = conversationId; }, [conversationId]);

  useEffect(() => {
    if (!conversationId) return;
    let closed = false;
    let stop: () => void = () => {};
    let retry: ReturnType<typeof setTimeout> | undefined;
    let failures = 0;
    const open = () => void watchers().then((w) => {
      if (closed) return;
      stop = w.watchMessages(conversationId, (items) => {
        failures = 0;
        setStored(items); setLoadingMsgs(false);
        setPending((p) => p.filter((x) => !items.some((m) => m.id === x.id)));
      }, (e) => {
        setError(failure(e)); setLoadingMsgs(false);
        if (e.status === 401 || e.status === 403 || e.status === 404) return;
        stop();                                                          // a failed listener never resumes by itself
        failures += 1;
        retry = setTimeout(open, e.status === 429 ? 60_000 : Math.min(30_000, 500 * 2 ** failures));
      });
    });
    open();
    return () => { closed = true; clearTimeout(retry); stop(); stopRef.current(); };   // leaving a conversation stops following its job
  }, [conversationId]);

  const follow = useCallback((jobId: string, marks: Marks | null) => {
    stopRef.current();
    const reply = newAssembly();
    const startedAt = Date.now();
    let firstTokenAt: number | null = null;
    let job: JobState | null = null;
    let stopped = false;
    let offline = false;
    let failures = 0;
    let unsubscribe: () => void = () => {};
    let retry: ReturnType<typeof setTimeout> | undefined;
    let catchUp: ReturnType<typeof setTimeout> | undefined;
    marksRef.current = marks ? { jobId, marks } : null;

    const close = () => { clearTimeout(retry); clearTimeout(catchUp); unsubscribe(); unsubscribe = () => {}; };
    const publish = () => {
      if (stopped || !job) return;
      if (reply.text && firstTokenAt === null) firstTokenAt = Date.now();
      const finished = TERMINAL.includes(job.status) && isComplete(reply, job.last_event_seq);
      setLive({ jobId, status: job.status, text: reply.text, chunks: reply.chunks, startedAt, firstTokenAt, attempt: job.attempt, result: job.result,
        errorCode: job.error_code, errorMessage: job.error_message, reconnecting: offline, transport: finished ? "idle" : "live" });
      if (finished) {
        stopped = true;
        close();
        if (marks) record(buildSample(jobId, job.status, { ...marks, done: performance.now() }, job, job.result));
      } else if (TERMINAL.includes(job.status) && !catchUp) {
        // the job says it is over but batches are missing: read them once from the server
        catchUp = setTimeout(() => { void watchers().then((w) => w.readJobEvents(jobId)).then((e) => { applyEvents(reply, e); publish(); }).catch(() => {}); }, 2000);
      }
    };

    const open = async () => {
      const w = await watchers();
      if (stopped) return;
      unsubscribe = w.watchJob(jobId, {
        job: (j, isOffline) => { job = j; offline = isOffline && failures === 0 && typeof navigator !== "undefined" && !navigator.onLine; if (!isOffline) failures = 0; publish(); },
        events: (events) => { if (applyEvents(reply, events) && reply.text) marks?.updates.push(performance.now()); publish(); },
        error: (e) => {
          if (stopped) return;
          close();
          if (e.status === 401 || e.status === 403 || e.status === 404) { stopped = true; setError(failure(e)); setLive((l) => (l ? { ...l, transport: "idle", reconnecting: false } : l)); return; }
          failures += 1;
          offline = true;
          if (e.status === 429) setError(failure(e));                      // quota: say why, and wait long before trying again
          setLive((l) => (l ? { ...l, reconnecting: true } : l));
          retry = setTimeout(() => { void open(); }, e.status === 429 ? 60_000 : Math.min(30_000, 500 * 2 ** failures));
        },
      });
    };

    setLive({ jobId, status: "pending", text: "", chunks: 0, startedAt, firstTokenAt: null, attempt: 0, result: null, errorCode: null, errorMessage: null, reconnecting: false, transport: "live" });
    void open();
    stopRef.current = () => { stopped = true; close(); };
  }, []);

  useEffect(() => () => stopRef.current(), []);

  // "On screen" means painted: take the mark in the frame after React committed the first text.
  const visible = !!live?.text;
  useEffect(() => {
    const m = marksRef.current;
    if (!visible || !m || m.jobId !== live?.jobId || m.marks.firstVisible !== null) return;
    const frame = requestAnimationFrame(() => { m.marks.firstVisible = performance.now(); });
    return () => cancelAnimationFrame(frame);
  }, [visible, live?.jobId]);

  const send = useCallback(async (p: SendParams): Promise<boolean> => {
    if (!conversationId || sending) return false;
    setSending(true); setError(null); lastSend.current = p; setHasLastSend(true);
    const key = newKey();
    const marks: Marks | null = recordLatency ? { submit: performance.now(), ack: null, firstVisible: null, done: null, updates: [] } : null;
    setPending((m) => [...m, { id: `u_${key}`, role: "user", content: p.content, job_id: key, created_at: new Date().toISOString(), meta: {} }]);
    try {
      const r = await api<{ job_id: string }>(`conversations/${conversationId}/jobs`, {
        method: "POST", headers: { "Idempotency-Key": key },
        body: { runtime_id: p.runtimeId, content: p.content, max_tokens: p.maxTokens, temperature: p.temperature },
      });
      if (marks) marks.ack = performance.now();
      if (convRef.current === conversationId) follow(r.job_id, marks);
      return true;
    } catch (e) {
      setPending((m) => m.filter((x) => x.id !== `u_${key}`));      // the prompt was not accepted: do not leave a phantom turn
      setError(e as ApiFailure);
      return false;
    } finally { setSending(false); }
  }, [conversationId, sending, follow, recordLatency]);

  const cancel = useCallback(async () => {
    if (!live) return;
    try { await api(`jobs/${live.jobId}/cancel`, { method: "POST" }); setLive((l) => (l && !TERMINAL.includes(l.status) ? { ...l, status: "cancel_requested" } : l)); }
    catch (e) { setError(e as ApiFailure); }
  }, [live]);

  const retry = useCallback(() => (lastSend.current ? send(lastSend.current) : Promise.resolve(false)), [send]);
  const messages = pending.length ? [...stored, ...pending.filter((p) => !stored.some((m) => m.id === p.id))] : stored;
  const running = !!live && (!TERMINAL.includes(live.status) || live.transport === "live");
  return { messages, live, running, error, sending, loadingMsgs, send, cancel, retry, canRetry: hasLastSend && !!live && !running && live.status !== "succeeded", clearError: () => setError(null) };
}
