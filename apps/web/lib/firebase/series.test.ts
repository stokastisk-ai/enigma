import { test } from "node:test";
import assert from "node:assert/strict";
import { bucketGpu, histDelta, histogramQuantile, runSummary, vllmPoints } from "./series.ts";

test("histogram_quantile matches Prometheus semantics", () => {
  assert.equal(histogramQuantile(0.5, [0.1, 0.5, 1], [0, 0, 0, 0]), null);
  assert.equal(histogramQuantile(0.5, [1, 2], [2, 4, 4]), 1);
  assert.equal(histogramQuantile(0.99, [1, 2], [1, 1, 10]), 2);                       // +Inf bucket -> highest finite bound
  assert.ok(Math.abs((histogramQuantile(0.75, [1, 2], [2, 4, 4]) as number) - 1.5) < 1e-9);
});

test("histDelta rejects resets and layout changes", () => {
  const a = { le: [1], cum: [2, 3], sum: 1, count: 3 };
  assert.deepEqual(histDelta(a, { le: [1], cum: [3, 5], sum: 2, count: 5 }), { le: [1], cum: [1, 2], sum: 1, count: 2 });
  assert.equal(histDelta(a, { le: [1], cum: [1, 1], sum: 0, count: 1 }), null);
  assert.equal(histDelta(a, { le: [2], cum: [3, 5], sum: 2, count: 5 }), null);
});

test("missing values stay null, counters reset across epochs", () => {
  const t0 = new Date("2026-01-01T00:00:00Z"), t1 = new Date("2026-01-01T00:00:10Z");
  const s = bucketGpu([{ captured_at: t0, gpu_index: 0, util_gpu_pct: 50, power_w: null }], t0, t1, 10);
  assert.equal(s["0"][0].util_gpu_pct, 50); assert.equal(s["0"][0].power_w, null);
  const pts = vllmPoints([{ captured_at: t0, counter_epoch: 0, generation_tokens_total: 100 }, { captured_at: t1, counter_epoch: 1, generation_tokens_total: 5 }]);
  assert.equal(pts[1].counter_reset, true); assert.equal(pts[1].generation_tokens_per_s, null);
  const pts2 = vllmPoints([{ captured_at: t0, generation_tokens_total: 100 }, { captured_at: t1, generation_tokens_total: 150 }]);
  assert.equal(pts2[1].generation_tokens_per_s, 5);
  assert.equal(runSummary([], []).generation_tokens, null);
});
