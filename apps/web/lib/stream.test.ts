import assert from "node:assert/strict";
import { test } from "node:test";
import { applyEvents, isComplete, newAssembly } from "./stream.ts";
import { buildExport, buildSample, clearSamples, getSamples, percentile, pseudonym, record, setScope, summarize, toCsv, type Marks } from "./latency.ts";

const d = (seq: number, text: string) => ({ seq, kind: "delta" as const, text });

test("events apply once, in order, whatever order and how often they arrive", () => {
  const a = newAssembly();
  assert.equal(applyEvents(a, [d(2, "b")]), false);
  assert.equal(isComplete(a, 2), false);
  assert.equal(applyEvents(a, [d(1, "a"), d(2, "b"), d(2, "b")]), true);
  assert.equal(applyEvents(a, [d(1, "a"), d(2, "b")]), false);                   // a listener re-delivers after a reconnect
  assert.deepEqual([a.text, a.chunks, a.seq], ["ab", 2, 2]);
  assert.equal(isComplete(a, 2), true);
  assert.equal(isComplete(a, 3), false);
});

test("a reset drops the abandoned attempt's text and a status event only advances the cursor", () => {
  const a = newAssembly();
  applyEvents(a, [d(1, "old"), { seq: 2, kind: "reset", text: null }, d(3, "new"), { seq: 4, kind: "status", text: null }]);
  assert.deepEqual([a.text, a.chunks, a.seq], ["new", 1, 4]);
});

const marks = (o: Partial<Marks> = {}): Marks => ({ submit: 100, ack: 180, firstVisible: 900, done: 2100, updates: [880, 1130, 1900], ...o });
const server = { created_at: "2026-12-09T10:00:00.000Z", claimed_at: "2026-12-09T10:00:00.400Z", first_token_at: "2026-12-09T10:00:00.900Z", finished_at: "2026-12-09T10:00:02.000Z" };

test("each clock is subtracted only from itself and a missing value stays null", () => {
  const s = buildSample("j1", "succeeded", marks(), server, { ttft_ms: 120, timing: { first_commit_ms: 90 } }).values;
  assert.deepEqual(s, { submit_ack: 80, queue_wait: 400, claim_to_stored: 500, model_first: 120, first_store: 90, first_received: 780, ttft: 800, max_gap: 770, stream: 1100, complete: 2000 });
  const empty = buildSample("j2", "cancelled", marks({ firstVisible: null, updates: [] }), { ...server, first_token_at: null }, null).values;
  assert.deepEqual([empty.ttft, empty.max_gap, empty.claim_to_stored, empty.model_first], [null, null, null, null]);
});

test("percentiles are nearest-rank over successful requests only, and the store is bounded", () => {
  assert.equal(percentile([], 50), null);
  assert.deepEqual([percentile([5, 1, 3, 2, 4], 50), percentile([5, 1, 3, 2, 4], 95)], [3, 5]);
  clearSamples();
  for (let i = 0; i < 130; i++) record(buildSample(`j${i}`, i % 2 ? "failed" : "succeeded", marks(), server, null));
  assert.equal(getSamples().length, 100);
  const ttft = summarize(getSamples()).find((r) => r.key === "ttft")!;
  assert.deepEqual([ttft.n, ttft.p50, ttft.last], [50, 800, 800]);
  clearSamples();
});

test("the export carries no job id or text, keeps unknown values empty, and works for results from an older connector", async () => {
  const secret = "3f0c2a52-job-id-that-must-not-appear";
  const sample = buildSample(secret, "succeeded", marks({ firstVisible: null }), server, { model: "=cmd,evil", tp: 1 });   // no timing: older connector
  const e = await buildExport([sample], new Date("2026-12-09T10:00:00Z"));
  const [s] = e.samples;
  assert.equal(JSON.stringify(e).includes(secret), false);
  assert.equal(s.job, await pseudonym(secret));
  assert.equal(await pseudonym("job-1"), "026ab639c21d");                       // must equal the connector's latencyrun.pseudonym
  assert.deepEqual([e.schema, e.schema_version, e.units, e.sample_count], ["enigma-latency-export", 1, "ms", 1]);
  assert.deepEqual([s.profile, s.connector_version, s.values.ttft, s.values.first_received, s.values.first_store], [null, null, null, 780, null]);
  const [head, row] = toCsv(e).trim().split("\r\n");
  assert.ok(head.includes("ttft_ms_browser") && head.includes("queue_wait_ms_server"));
  assert.ok(row.includes(`"'=cmd,evil"`), row);                                 // neutralised and quoted
});

test("re-recording a job replaces it, and a change of account or workspace discards everything", () => {
  clearSamples();
  setScope("u1:w1");
  record(buildSample("a", "running", marks(), server, null));
  record(buildSample("a", "succeeded", marks(), server, null));
  setScope("u1:w1");
  assert.equal(getSamples().length, 1);
  setScope("u1:w2");
  assert.equal(getSamples().length, 0);
});
