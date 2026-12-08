"use client";
/**
 * Shared real-time listener cache. The console's polling hooks call api() every few seconds; here each distinct query is ONE
 * onSnapshot listener whose latest value is returned from memory, so a poll costs zero Firestore reads and only changed documents are
 * billed (Spark: 50k reads/day). Listeners not asked for during IDLE_MS are closed.
 */
import type { Unsubscribe } from "firebase/firestore";

type Entry = { value: unknown; ready: boolean; error: unknown; waiters: { ok: (v: unknown) => void; bad: (e: unknown) => void }[]; unsub: Unsubscribe | null; touched: number };
const cache = new Map<string, Entry>();
const IDLE_MS = 90_000;

export function live<T>(key: string, subscribe: (emit: (v: T) => void, fail: (e: unknown) => void) => Unsubscribe): Promise<T> {
  let e = cache.get(key);
  const now = Date.now();
  if (!e) {
    const entry: Entry = { value: undefined, ready: false, error: null, waiters: [], unsub: null, touched: now };
    cache.set(key, entry);
    e = entry;
    entry.unsub = subscribe(
      (v) => { entry.value = v; entry.ready = true; entry.error = null; entry.waiters.splice(0).forEach((w) => w.ok(v)); },
      (err) => { entry.error = err; entry.waiters.splice(0).forEach((w) => w.bad(err)); entry.unsub?.(); cache.delete(key); },
    );
  }
  e.touched = now;
  if (e.ready) return Promise.resolve(e.value as T);
  const entry = e;
  return new Promise<T>((ok, bad) => entry.waiters.push({ ok: ok as (v: unknown) => void, bad }));
}

const dropped = new Set<() => void>();
/** Run `f` whenever everything is dropped (sign-out): for caches kept next to the listeners. */
export function onDrop(f: () => void): void { dropped.add(f); }

export function dropLive(prefix = ""): void {
  if (!prefix) dropped.forEach((f) => f());
  for (const [k, e] of cache) if (k.startsWith(prefix)) { e.unsub?.(); cache.delete(k); }
}

if (typeof window !== "undefined") {
  setInterval(() => {
    const now = Date.now();
    for (const [k, e] of cache) if (e.ready && now - e.touched > IDLE_MS) { e.unsub?.(); cache.delete(k); }
  }, 30_000);
}
