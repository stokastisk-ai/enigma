# Request latency: how a prompt travels, what can be tuned, and what it costs

## The path

```
browser  --(1) one batch: job + prompt-->  Firestore  <--(2) claim poll--  connector (GPU host)
                                                                             |  (3) local SSE from vLLM
browser  <--(5) listeners: job + event batches--  Firestore  <--(4) one commit per text batch
```

Firestore is the only channel and the only authority. The connector makes outbound HTTPS calls; nothing listens on the GPU host.
The model stays loaded between prompts. This is about delivery delay, not about how fast the GPU generates.

## Connector 0.1.0 with the transport changes

The connector version is 0.1.0. Commits `ed0d284` to `353caa6` briefly labelled these changes 0.2.0, and the benchmark files of
2026-12-09 keep that label; builds are told apart by commit, not by version.


| Change | Effect |
|---|---|
| Reused HTTPS connections (`httpx`; `ENIGMA_HTTP=urllib` to disable; stdlib if `httpx` is absent) | no new TCP + TLS set-up per call |
| A text batch is one commit; no read before it | one round trip less per batch, including the first |
| Expired-lease recovery every 10 s, not on every poll | fewer queries; an abandoned job can be reclaimed up to 10 s later (lease: 30 s) |
| Waiting text is sent when its window closes | no extra wait when the model pauses |
| `finish_reason` stored | the page says when a reply was cut off at the token limit |
| Quota errors | polling pauses 60 s, rising to 300 s; the interactive profile ends |

The console follows a job with Firestore listeners (before: a 400 ms loop over a cached snapshot) and reads what it needs to
submit a prompt in parallel.

## Profiles and settings

Precedence: an explicit `ENIGMA_*` value, then the profile, then the defaults.

| Setting | Default (`conservative`) | `ENIGMA_PROFILE=interactive` |
|---|---|---|
| `ENIGMA_CLAIM_POLL_S` (active) | 3 | 0.5 |
| `ENIGMA_CLAIM_POLL_IDLE_S` (after `ENIGMA_CLAIM_HOT_WINDOW_S` = 120) | 15 | 2 |
| `ENIGMA_FLUSH_S` (text batch window) | 1 | 0.25 |
| `ENIGMA_TIMING` (latency summary in each job result) | 0 | 1 |
| Ends | never | after `ENIGMA_INTERACTIVE_MINUTES` (30, at most 60), or when the quota is exhausted |
| `ENIGMA_HEARTBEAT_S`, `ENIGMA_UPLOAD_S` | 60, 30 | unchanged |

The interactive profile is for short sessions you watch. It is never selected automatically.

## What it costs on Spark

Free quota: 50,000 reads and 20,000 writes per day for the whole project, reset around midnight US Pacific time. A query that
returns nothing still costs one read. Security Rules lookups can add up to two reads per request. These are estimates; the
Firebase usage page is authoritative, and browser listeners and telemetry come on top.

| Connector state | Queries per hour (about) | Reads per hour |
|---|---|---|
| conservative, idle | 480 | 480 to 1,400 |
| conservative, active | 1,500 | 1,500 to 4,500 |
| interactive, idle | 2,200 | 2,200 to 6,500 |
| interactive, active | 6,800 | 6,800 to 20,000 |

**Writes are the tighter limit for interactive use.** Each text batch is two writes. A reply that generates for 10 s is about
20 writes with 1 s batches and about 80 with 0.25 s batches, so 20,000 writes is a few hundred such replies per day.

Client-side pacing protects your own usage only. Any signed-in user can use up the project's quota; there is no per-tenant limit.

## Seeing where the time goes

Playground, **Latency** panel: switch on "Record timings in this tab". Nothing is written to Firestore and no prompt or reply
text is kept. Each phase is measured by one clock: this browser, Firestore server timestamps, or the connector. Clocks are never
subtracted from each other, phases overlap, and percentiles need at least 20 requests before p95 means much. Connector phases
need `ENIGMA_TIMING=1`.

**Download JSON / Download CSV** save what the tab recorded (at most 100 requests) to a file: durations in milliseconds, each with
its clock, plus status, profile, connector version, model and layout when reported, and a short hash of the job id. No prompt,
reply, account or job id. Empty means not observed. Samples are discarded on reload, sign-out and workspace change. *First text
received* is when the listener delivered it; *on screen* is the animation frame after it was committed to the page; *finished* is
when the finished job and all its text had arrived.

| Symptom | Look at | Likely cause |
|---|---|---|
| Slow first token | Waiting for the runtime | polling cadence; use the interactive profile for the session |
| | Model to first text | model or prompt: prefill, queued requests, a cold runtime |
| | First text to stored | network between the GPU host and Firestore |
| Slow reply once started | tokens per second in vLLM metrics | decoding, not transport |
| Text arrives in bursts | Longest pause between updates | batch window, network, or the model itself pausing |
| "reconnecting…" | | the browser lost Firestore; the reply resumes from where it was |
| Quota message | connector log | daily quota used up; wait for the reset. Billing is never enabled |

## Measured so far

TEST_ONLY: the real connector against the Firebase emulator, a fake model and an assumed 80 ms per request; 20 trials each. Raw
files and how to run them again: `docs/benchmarks/2026-12-09-emulator-transport/`. **No GPU or production measurement of
this connector exists yet**; Kaggle notebook 08 is how to make one.

## Decisions

### Realtime Database wake-up signal: not built (blocked by the architecture)

A wake-up hint would remove the polling wait. Realtime Database rules cannot read Cloud Firestore, so they cannot know who is a
member of a workspace or whether a runtime key was revoked. On Spark there is no trusted server to copy that into Realtime
Database; a copy written by browsers or runtimes would be authorization data written by the parties it authorizes. Without it,
any signed-in user could signal any runtime, and revocation would not apply. No instance was created.

### Firestore listener in the connector: not built yet

Firestore's `Listen` stream accepts the runtime's own ID token and stays under the Security Rules, so it needs no new database.
It would replace polling. Not built because it needs the gRPC client libraries on the GPU host (their effect on the pinned vLLM
environment is untested), and because how quickly an open stream stops after a key is revoked must be tested first: job
documents carry prompts.

### Streaming reply text over a second channel: not built

Generated text is private to its workspace, so it needs the same authorization the first decision could not provide.
