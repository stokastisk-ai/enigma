import { test } from "node:test";
import assert from "node:assert/strict";
import { assignedGpus, freshnessKind, pickRuntime, runtimeStatus, shortId, staleRunReason, toDate } from "./runtime-state.ts";
import { classifyFirestoreError, categoryOf } from "../errors.ts";

const NOW = Date.parse("2026-11-30T20:20:00Z");
const ts = (iso: string) => ({ toDate: () => new Date(iso) });            // Firestore Timestamp shape

test("toDate decodes Timestamp, {seconds,nanoseconds}, Date and ISO; rejects garbage", () => {
  assert.equal(toDate(ts("2026-11-30T20:19:00Z"))?.toISOString(), "2026-11-30T20:19:00.000Z");
  assert.equal(toDate({ seconds: 1796069940, nanoseconds: 500_000_000 })?.toISOString(), "2026-11-30T20:19:00.500Z");
  assert.equal(toDate(new Date(NOW))?.getTime(), NOW);
  assert.equal(toDate("2026-11-30T20:19:00Z")?.getTime(), Date.parse("2026-11-30T20:19:00Z"));
  for (const bad of [null, undefined, "not a date", 42, {}, { seconds: "x" }]) assert.equal(toDate(bad), null);
});

test("runtimeStatus thresholds and states", () => {
  assert.equal(runtimeStatus({ lastHeartbeatAt: ts("2026-11-30T20:19:00Z") }, NOW).status, "online");
  assert.equal(runtimeStatus({ lastHeartbeatAt: ts("2026-11-30T20:15:00Z") }, NOW).status, "stale");
  assert.equal(runtimeStatus({ lastHeartbeatAt: ts("2026-11-30T19:00:00Z") }, NOW).status, "offline");
  assert.equal(runtimeStatus({ lastHeartbeatAt: null, registeredAt: null }, NOW).status, "never_connected");
  // registered once, heartbeat unreadable: offline, never hidden as "never connected"
  assert.equal(runtimeStatus({ lastHeartbeatAt: "garbage", registeredAt: ts("2026-11-30T20:00:00Z") }, NOW).status, "offline");
  assert.equal(runtimeStatus({ disabled: true, lastHeartbeatAt: ts("2026-11-30T20:19:00Z") }, NOW).status, "disabled");
  assert.equal(runtimeStatus({ lastHeartbeatAt: ts("2026-11-30T20:19:00Z") }, NOW).heartbeat_age_s, 60);
});

test("pickRuntime: document id is authoritative; otherwise live real runtime first (the 2026-11-30 duplicate-name case)", () => {
  const rts = [
    { id: "b139ff77-mock", name: "p1-kaggle-stokastisk", status: "never_connected" as const, is_mock: true },
    { id: "c2b513fa-real", name: "p1-kaggle-stokastisk", status: "online" as const, is_mock: false },
    { id: "25d2b743-old", name: "p2", status: "offline" as const, is_mock: false },
  ];
  assert.equal(pickRuntime(rts, null)?.id, "c2b513fa-real");
  assert.equal(pickRuntime(rts, "b139ff77-mock")?.id, "b139ff77-mock");              // explicit user choice is kept
  assert.equal(pickRuntime(rts, "0315ff87-other-project")?.id, "c2b513fa-real");     // a persisted id from ANOTHER project is ignored
  assert.equal(pickRuntime([], "x"), null);
  assert.equal(shortId("c2b513fa-cfb8-4147-9b9b-22ffe2ef4b60"), "c2b513fa");
});

test("missing-index errors are categorised, bounded and keep the console link", () => {
  const url = "https://console.firebase.google.com/v1/r/project/engima-60fb0/firestore/indexes?create_composite=" + "A".repeat(400);
  const c = classifyFirestoreError("failed-precondition", `The query requires an index. You can create it here: ${url}`);
  assert.equal(c.code, "missing_index");
  assert.equal(c.extra.category, "missing_index");
  assert.equal(c.extra.index_url, url);
  assert.ok(!c.message.includes("https://"));
  assert.ok((c.extra.detail ?? "").length <= 600);
  assert.equal(classifyFirestoreError("failed-precondition", "The query requires an index. That index is currently building").code, "missing_index");
});

test("other categories and secret scrubbing", () => {
  assert.equal(classifyFirestoreError("permission-denied", "").extra.category, "permission_denied");
  assert.equal(classifyFirestoreError("unauthenticated", "").extra.category, "unauthenticated");
  assert.equal(classifyFirestoreError("resource-exhausted", "").extra.category, "quota_exhausted");
  assert.equal(classifyFirestoreError("unavailable", "").extra.category, "network_unavailable");
  const leaked = classifyFirestoreError("internal", "boom efb1.eyJrIjoiQUl6YSIsInAiOiJ4In0abcdef Bearer abc.def.ghi12345");
  assert.ok(!leaked.extra.detail?.includes("efb1.eyJ"));
  assert.ok(!leaked.extra.detail?.includes("abc.def.ghi12345"));
  assert.equal(categoryOf("runtime_offline", {}), "runtime_offline");
  assert.equal(categoryOf("runtime_not_found", undefined), "runtime_not_found");
  assert.equal(categoryOf("x", { category: "missing_index" }), "missing_index");
});

test("sample freshness follows the 30 s publish cadence; heartbeats follow the 60 s heartbeat cadence", () => {
  assert.equal(freshnessKind(null), "none");
  for (const age of [0, 17, 39, 45]) assert.equal(freshnessKind(age), "live");           // ages a healthy Firebase runtime really shows
  assert.equal(freshnessKind(46), "stale"); assert.equal(freshnessKind(120), "stale"); assert.equal(freshnessKind(121), "old");
  assert.equal(freshnessKind(100, "heartbeat"), "live"); assert.equal(freshnessKind(151, "heartbeat"), "stale"); assert.equal(freshnessKind(601, "heartbeat"), "old");
  assert.equal(freshnessKind(-5), "live"); assert.equal(freshnessKind(-31), "skew");
});

test("an active run nobody can be writing is labelled; a live or unknown one is not", () => {
  const rt = (status: "online" | "offline", active: string | null) => [{ id: "a", status, active_run_id: active }];
  const run = { id: "r1", runtime_id: "a", status: "active" };
  assert.equal(staleRunReason(run, rt("online", "r1")), null);
  assert.equal(staleRunReason(run, rt("offline", "r1")), "runtime offline, run never closed");
  assert.equal(staleRunReason(run, rt("online", "r2")), "superseded by a later session");
  assert.equal(staleRunReason(run, []), null);
  assert.equal(staleRunReason({ ...run, status: "ended" }, rt("offline", null)), null);
});

test("assigned GPUs are only what the connector declared", () => {
  assert.deepEqual(assignedGpus({ gpus: [{ index: 0 }, { index: 1 }], parallelism: { assigned_gpus: [0] } }), [0]);
  assert.equal(assignedGpus({ gpus: [{ index: 0 }] }), null);
  assert.equal(assignedGpus({ parallelism: { assigned_gpus: ["0"] } }), null);
  assert.equal(assignedGpus(undefined), null);
});

test("the active run tells a clean stop from a disconnect; a recent heartbeat never keeps a stopped runtime online", () => {
  const fresh = { lastHeartbeatAt: ts("2026-11-30T20:19:30Z") };
  const dead = { lastHeartbeatAt: ts("2026-11-30T19:00:00Z") };
  assert.equal(runtimeStatus(fresh, NOW, { status: "ended" }).status, "stopped");
  assert.equal(runtimeStatus(dead, NOW, { status: "ended" }).status, "stopped");
  assert.equal(runtimeStatus(fresh, NOW, { status: "active" }).status, "online");
  assert.equal(runtimeStatus(dead, NOW, { status: "active" }).status, "disconnected");
  assert.equal(runtimeStatus(fresh, NOW, { status: "aborted" }).status, "disconnected");
  assert.equal(runtimeStatus(dead, NOW, null).status, "offline");
  assert.equal(runtimeStatus({ ...fresh, disabled: true }, NOW, { status: "ended" }).status, "disabled");
});
