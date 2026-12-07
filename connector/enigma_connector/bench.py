"""One fair measurement procedure for every parallel mode, against the already-running LOCAL server.

Same prompts, sampling (greedy), token limit and order for each mode; warm-up requests are issued first and excluded. Token counts are the
server's per-request ``usage``; stream chunks are reported separately. A value that could not be measured is None (shown as N/A), never 0.
PCIe throughput is recorded as the sensor reports it and is never presented as NCCL bandwidth."""
from __future__ import annotations

import os
import socket
import statistics
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable

from .sse import FinishReason, TokenUsage, stream_chat_with_usage

PROMPTS = ("Explain in two sentences what tensor parallelism is.",
           "List three differences between a CPU and a GPU.",
           "Write a short paragraph about why inference latency matters.",
           "What is a key-value cache in a transformer? Answer briefly.")
GPU_QUERY = ("index", "uuid", "memory.used", "utilization.gpu", "temperature.gpu", "power.draw", "clocks.sm", "clocks_throttle_reasons.active",
             "pcie.link.gen.current", "pcie.link.width.current")


def percentile(values: list[float], q: float) -> float | None:
    if not values:
        return None
    s = sorted(values)
    pos = q * (len(s) - 1)
    lo = int(pos)
    hi = min(lo + 1, len(s) - 1)
    return s[lo] + (s[hi] - s[lo]) * (pos - lo)


def timed_request(base_url: str, model: str, prompt: str, *, max_tokens: int, timeout: float = 120.0, clock: Callable[[], float] = time.monotonic,
                  stream: Callable[..., Any] = stream_chat_with_usage) -> dict[str, Any]:
    t0 = clock()
    stamps: list[float] = []
    chars = 0
    usage: TokenUsage | None = None
    for item in stream(base_url, model, [{"role": "user", "content": prompt}], max_tokens=max_tokens, temperature=0.0, timeout=timeout):
        if isinstance(item, TokenUsage):
            usage = item
        elif not isinstance(item, FinishReason):
            stamps.append(clock())
            chars += len(item)
    t1 = clock()
    ttft = stamps[0] - t0 if stamps else None
    out = {"ttft_s": ttft, "e2e_s": t1 - t0, "chunks": len(stamps), "text_chars": chars,
           "inter_chunk_s": statistics.fmean(b - a for a, b in zip(stamps, stamps[1:])) if len(stamps) > 1 else None,
           "prompt_tokens": None if usage is None else usage.prompt_tokens, "completion_tokens": None if usage is None else usage.completion_tokens,
           "output_tokens_per_s": None}
    if usage and ttft is not None and usage.completion_tokens > 1 and t1 - t0 > ttft:
        out["output_tokens_per_s"] = (usage.completion_tokens - 1) / (t1 - t0 - ttft)
    return out


def _summary(rows: list[dict], key: str) -> dict[str, float | None]:
    v = [r[key] for r in rows if r.get(key) is not None]
    return {"n": len(v), "mean": statistics.fmean(v) if v else None, "p50": percentile(v, 0.5), "p95": percentile(v, 0.95)}


def run_benchmark(base_url: str, model: str, *, prompts: tuple[str, ...] = PROMPTS, max_tokens: int = 64, warmup: int = 2, rounds: int = 2,
                  concurrency: int = 4, request: Callable[..., dict] = timed_request, clock: Callable[[], float] = time.monotonic) -> dict[str, Any]:
    for i in range(warmup):
        request(base_url, model, prompts[i % len(prompts)], max_tokens=max_tokens)
    sequential = [request(base_url, model, p, max_tokens=max_tokens) for _ in range(rounds) for p in prompts]
    batch = [prompts[i % len(prompts)] for i in range(concurrency)]
    t0 = clock()
    with ThreadPoolExecutor(max_workers=concurrency) as pool:
        concurrent = list(pool.map(lambda p: request(base_url, model, p, max_tokens=max_tokens), batch))
    wall = clock() - t0
    tokens = [r["completion_tokens"] for r in concurrent]
    return {"config": {"prompts": list(prompts), "max_tokens": max_tokens, "temperature": 0.0, "warmup_requests": warmup, "rounds": rounds,
                       "concurrency": concurrency},
            "sequential": {k: _summary(sequential, k) for k in ("ttft_s", "e2e_s", "inter_chunk_s", "output_tokens_per_s", "completion_tokens", "chunks")},
            "concurrent": {"wall_s": wall, "completion_tokens": None if any(t is None for t in tokens) else sum(tokens),
                           "aggregate_output_tokens_per_s": None if any(t is None for t in tokens) or wall <= 0 else sum(tokens) / wall},
            "requests": sequential + concurrent}


def server_itl_mean_s(before: dict[str, float], after: dict[str, float]) -> float | None:
    """Mean inter-token latency over a window, from the server's own histogram sum/count deltas (None if no token intervals were observed)."""
    def total(d: dict[str, float], suffix: str) -> float | None:
        v = [x for k, x in d.items() if k.startswith("vllm:inter_token_latency_seconds" + suffix)]
        return sum(v) if v else None
    s0, s1, c0, c1 = total(before, "_sum"), total(after, "_sum"), total(before, "_count"), total(after, "_count")
    if None in (s1, c1):
        return None
    ds, dc = s1 - (s0 or 0.0), c1 - (c0 or 0.0)
    return ds / dc if dc > 0 and ds >= 0 else None


def nvidia_smi_rows(run: Callable[..., Any] = subprocess.run) -> list[dict[str, Any]]:
    """One row per GPU from nvidia-smi in a separate process (the caller never initialises CUDA). Unsupported fields are None."""
    r = run(["nvidia-smi", f"--query-gpu={','.join(GPU_QUERY)}", "--format=csv,noheader,nounits"], capture_output=True, text=True, timeout=30)
    if r.returncode != 0:
        return []
    rows = []
    for line in r.stdout.strip().splitlines():
        row: dict[str, Any] = {}
        for key, raw in zip(GPU_QUERY, (x.strip() for x in line.split(","))):
            if key in ("uuid", "clocks_throttle_reasons.active"):
                row[key] = None if raw.startswith("[") or raw == "N/A" else raw
            else:
                try:
                    row[key] = float(raw)
                except ValueError:
                    row[key] = None
        rows.append(row)
    return rows


class GpuSampler:
    """Background nvidia-smi sampling around a measurement; ``stop()`` returns peak and steady (median) values per GPU."""

    def __init__(self, query: Callable[[], list[dict]] = nvidia_smi_rows, interval_s: float = 1.0):
        self.query, self.interval, self.samples = query, interval_s, []
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                self.samples.extend(self.query())
            except Exception:                                                  # noqa: BLE001 - a failed sample is a missing sample
                pass
            self._stop.wait(self.interval)

    def start(self) -> "GpuSampler":
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()
        return self

    def stop(self) -> dict[str, Any]:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=35)
        return summarize_gpu(self.samples)


def summarize_gpu(samples: list[dict]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for idx in sorted({int(s["index"]) for s in samples if s.get("index") is not None}):
        mine = [s for s in samples if s.get("index") == idx]
        col = lambda k: [s[k] for s in mine if s.get(k) is not None]          # noqa: E731
        out[str(idx)] = {"uuid": next(iter(col("uuid")), None), "samples": len(mine),
                         "mem_used_mib_peak": max(col("memory.used"), default=None), "mem_used_mib_steady": percentile(col("memory.used"), 0.5),
                         "util_pct_mean": statistics.fmean(col("utilization.gpu")) if col("utilization.gpu") else None,
                         "util_pct_max": max(col("utilization.gpu"), default=None), "temp_c_max": max(col("temperature.gpu"), default=None),
                         "power_w_mean": statistics.fmean(col("power.draw")) if col("power.draw") else None,
                         "sm_clock_mhz_p50": percentile(col("clocks.sm"), 0.5), "throttle_reasons": sorted(set(col("clocks_throttle_reasons.active"))),
                         "pcie_link_gen_max": max(col("pcie.link.gen.current"), default=None), "pcie_link_width": max(col("pcie.link.width.current"), default=None)}
    return out


def port_free(port: int, host: str = "127.0.0.1") -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            s.bind((host, port))
            return True
        except OSError:
            return False


def wait_released(baseline_mib: dict[int, float], *, port: int, pgid: int | None = None, timeout_s: float = 90.0, slack_mib: float = 300.0,
                  query: Callable[[], list[dict]] = nvidia_smi_rows, group_alive: Callable[[int], bool] | None = None,
                  is_port_free: Callable[[int], bool] = port_free, sleep: Callable[[float], None] = time.sleep,
                  clock: Callable[[], float] = time.monotonic) -> list[str]:
    """After a server stop: wait until its process group is gone, its port is free and GPU memory is back near ``baseline_mib``.
    Returns what is still held (empty = released). Only observes: nothing is killed."""
    def alive(g: int) -> bool:
        try:
            os.killpg(g, 0)
            return True
        except ProcessLookupError:
            return False
    group_alive = group_alive or alive
    t0 = clock()
    while True:
        held = []
        if pgid is not None and group_alive(pgid):
            held.append(f"process group {pgid} still has members")
        if not is_port_free(port):
            held.append(f"port {port} is still bound")
        rows = query()
        if not rows:
            held.append("GPU memory could not be read")
        for r in rows:
            i, used = int(r["index"]), r.get("memory.used")
            if used is None or used > baseline_mib.get(i, 0.0) + slack_mib:
                held.append(f"GPU {i} memory {used} MiB, baseline {baseline_mib.get(i, 0.0)} MiB")
        if not held or clock() - t0 >= timeout_s:
            return held
        sleep(3.0)
