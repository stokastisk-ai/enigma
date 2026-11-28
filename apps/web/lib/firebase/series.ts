/**
 * Pure time-series maths for dashboards (port of apps/api/enigma_api/series.py, now evaluated in the browser).
 * Rules: a missing value stays null (never 0); counters are only differenced inside one counter_epoch and a negative delta is a reset;
 * histogram quantiles follow Prometheus' histogram_quantile.
 */
export const GPU_FIELDS = ["util_gpu_pct", "util_mem_pct", "mem_used_mib", "mem_total_mib", "temp_c", "power_w", "power_limit_w",
  "sm_clock_mhz", "mem_clock_mhz", "pcie_rx_kib_s", "pcie_tx_kib_s"] as const;
export type Hist = { le: number[]; cum: number[]; sum: number; count: number };
type Row = Record<string, unknown> & { captured_at: Date };
const num = (v: unknown): number | null => (typeof v === "number" && Number.isFinite(v) ? v : null);

export function histogramQuantile(q: number, le: number[], cum: number[]): number | null {
  if (!(q >= 0 && q <= 1) || cum.length !== le.length + 1 || !cum.length) return null;
  const total = cum[cum.length - 1];
  if (total <= 0) return null;
  const rank = q * total;
  let i = cum.findIndex((c) => c >= rank);
  if (i < 0) i = cum.length - 1;
  if (i === cum.length - 1) return le.length ? le[le.length - 1] : null;
  const prev = i > 0 ? cum[i - 1] : 0;
  const start = i > 0 ? le[i - 1] : 0;
  const inBucket = cum[i] - prev;
  if (inBucket <= 0) return le[i];
  return start + ((le[i] - start) * (rank - prev)) / inBucket;
}

export function histDelta(a: Hist | null | undefined, b: Hist | null | undefined): Hist | null {
  if (!a || !b || JSON.stringify(a.le) !== JSON.stringify(b.le)) return null;
  const cum = a.cum.map((x, k) => b.cum[k] - x);
  if (cum.some((c) => c < 0) || b.count < a.count) return null;
  return { le: b.le, cum, sum: b.sum - a.sum, count: b.count - a.count };
}

export function bucketGpu(rows: Row[], since: Date, until: Date, maxPoints: number) {
  const span = Math.max((until.getTime() - since.getTime()) / 1000, 1);
  const width = Math.max(span / Math.max(maxPoints, 1), 1);
  const out = new Map<number, Map<number, { n: number; sum: Record<string, number>; cnt: Record<string, number>; t0: Date; uuid: unknown }>>();
  for (const r of rows) {
    const k = Math.floor((r.captured_at.getTime() - since.getTime()) / 1000 / width);
    const g = Number(r.gpu_index);
    if (!out.has(g)) out.set(g, new Map());
    const cells = out.get(g)!;
    if (!cells.has(k)) cells.set(k, { n: 0, sum: {}, cnt: {}, t0: r.captured_at, uuid: r.gpu_uuid ?? null });
    const c = cells.get(k)!;
    c.n += 1;
    for (const f of GPU_FIELDS) { const v = num(r[f]); if (v !== null) { c.sum[f] = (c.sum[f] ?? 0) + v; c.cnt[f] = (c.cnt[f] ?? 0) + 1; } }
  }
  const series: Record<string, Record<string, unknown>[]> = {};
  for (const [g, cells] of out) {
    series[String(g)] = [...cells.keys()].sort((a, b) => a - b).map((k) => {
      const c = cells.get(k)!;
      const pt: Record<string, unknown> = { t: c.t0.toISOString(), samples: c.n, gpu_uuid: c.uuid };
      for (const f of GPU_FIELDS) pt[f] = c.cnt[f] ? c.sum[f] / c.cnt[f] : null;
      return pt;
    });
  }
  return series;
}

export function vllmPoints(rows: Row[]) {
  const pts: Record<string, unknown>[] = [];
  let prev: Row | null = null;
  for (const r of rows) {
    const pt: Record<string, unknown> = { t: r.captured_at.toISOString(), num_requests_running: num(r.num_requests_running), num_requests_waiting: num(r.num_requests_waiting),
      kv_cache_usage_perc: num(r.kv_cache_usage_perc), prompt_tokens_per_s: null, generation_tokens_per_s: null, preemptions_in_interval: null,
      ttft_p50_s: null, ttft_p95_s: null, e2e_p50_s: null, e2e_p95_s: null, itl_p50_s: null, itl_p95_s: null, requests_in_interval: null, counter_reset: false };
    if (prev) {
      const dt = (r.captured_at.getTime() - prev.captured_at.getTime()) / 1000;
      if ((r.counter_epoch ?? 0) !== (prev.counter_epoch ?? 0)) pt.counter_reset = true;
      else if (dt > 0) {
        for (const [src, dst] of [["prompt_tokens_total", "prompt_tokens_per_s"], ["generation_tokens_total", "generation_tokens_per_s"]] as const) {
          const a = num(prev[src]), b = num(r[src]);
          if (a !== null && b !== null) { if (b >= a) pt[dst] = (b - a) / dt; else pt.counter_reset = true; }
        }
        const a = num(prev.preemptions_total), b = num(r.preemptions_total);
        if (a !== null && b !== null && b >= a) pt.preemptions_in_interval = b - a;
        for (const name of ["ttft", "e2e", "itl"]) {
          const d = histDelta(prev[`${name}_hist`] as Hist, r[`${name}_hist`] as Hist);
          if (d && d.count > 0) {
            pt[`${name}_p50_s`] = histogramQuantile(0.5, d.le, d.cum);
            pt[`${name}_p95_s`] = histogramQuantile(0.95, d.le, d.cum);
            if (name === "e2e") pt.requests_in_interval = d.count;
          }
        }
      }
    }
    pts.push(pt);
    prev = r;
  }
  return pts;
}

export function downsample<T>(points: T[], maxPoints: number): T[] {
  if (points.length <= maxPoints) return points;
  const step = points.length / maxPoints;
  return Array.from({ length: maxPoints }, (_, i) => points[Math.floor(i * step)]);
}

function accumulateHist(rows: Row[], name: string): Hist | null {
  let total: Hist | null = null; let prev: Row | null = null;
  for (const r of rows) {
    if (prev && (prev.counter_epoch ?? 0) === (r.counter_epoch ?? 0)) {
      const d = histDelta(prev[`${name}_hist`] as Hist, r[`${name}_hist`] as Hist);
      if (d) total = !total ? d : JSON.stringify(total.le) === JSON.stringify(d.le) ? { le: d.le, cum: total.cum.map((a, k) => a + d.cum[k]), sum: total.sum + d.sum, count: total.count + d.count } : total;
    }
    prev = r;
  }
  return total;
}

function counterTotal(rows: Row[], field: string): number | null {
  let total = 0, seen = false; let prev: [unknown, number] | null = null;
  for (const r of rows) {
    const v = num(r[field]);
    if (v === null) continue;
    const ep = r.counter_epoch ?? 0;
    if (prev && prev[0] === ep && v >= prev[1]) { total += v - prev[1]; seen = true; } else if (!prev) seen = true;
    prev = [ep, v];
  }
  return seen ? total : null;
}

export function runSummary(gpuRows: Row[], vllmRows: Row[]) {
  const per = new Map<number, Record<string, number[]>>();
  for (const r of gpuRows) {
    const g = Number(r.gpu_index);
    if (!per.has(g)) per.set(g, { util_gpu_pct: [], mem_used_mib: [], mem_total_mib: [], temp_c: [], power_w: [] });
    const x = per.get(g)!;
    for (const f of Object.keys(x)) { const v = num(r[f]); if (v !== null) x[f].push(v); }
  }
  const avg = (xs: number[]) => (xs.length ? xs.reduce((a, b) => a + b, 0) / xs.length : null);
  const max = (xs: number[]) => (xs.length ? Math.max(...xs) : null);
  const gpus: Record<string, unknown> = {};
  for (const g of [...per.keys()].sort((a, b) => a - b)) {
    const x = per.get(g)!;
    gpus[String(g)] = { util_gpu_avg_pct: avg(x.util_gpu_pct), util_gpu_max_pct: max(x.util_gpu_pct), mem_used_max_mib: max(x.mem_used_mib), mem_total_mib: max(x.mem_total_mib),
      temp_max_c: max(x.temp_c), power_avg_w: avg(x.power_w), power_max_w: max(x.power_w), samples: x.util_gpu_pct.length };
  }
  const out: Record<string, unknown> = { gpus, gpu_samples: gpuRows.length, vllm_samples: vllmRows.length };
  for (const name of ["ttft", "e2e", "itl"]) {
    const h = accumulateHist(vllmRows, name);
    out[`${name}_p50_s`] = h && h.count > 0 ? histogramQuantile(0.5, h.le, h.cum) : null;
    out[`${name}_p95_s`] = h && h.count > 0 ? histogramQuantile(0.95, h.le, h.cum) : null;
    out[`${name}_observations`] = h ? h.count : null;
  }
  out.prompt_tokens = counterTotal(vllmRows, "prompt_tokens_total");
  out.generation_tokens = counterTotal(vllmRows, "generation_tokens_total");
  out.preemptions = counterTotal(vllmRows, "preemptions_total");
  const kv = vllmRows.map((r) => num(r.kv_cache_usage_perc)).filter((v): v is number => v !== null);
  out.kv_cache_max_perc = kv.length ? Math.max(...kv) * 100 : null;
  if (vllmRows.length >= 2 && out.generation_tokens !== null) {
    const dt = (vllmRows[vllmRows.length - 1].captured_at.getTime() - vllmRows[0].captured_at.getTime()) / 1000;
    out.generation_tokens_per_s_avg = dt > 0 ? (out.generation_tokens as number) / dt : null;
  } else out.generation_tokens_per_s_avg = null;
  return out;
}
