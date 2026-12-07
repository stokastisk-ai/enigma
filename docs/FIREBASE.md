# Enigma on Firebase Spark

## Architecture
```
Browser (static Next.js on Firebase Hosting)
   │  Firebase Auth (email/password, Google, GitHub; public sign-up) ┌────────────────────────────────────────────┐
   └─ Firestore Web SDK (user ID token) ───────────────────────► │ Cloud Firestore (Standard, nam5)           │
                                                                │   firestore.rules = the authorisation layer │
Kaggle 2×T4 notebook                                            │   (membership, roles, runtime scope, job   │
   Stokastisk build 7 (vLLM 0.25.1, 127.0.0.1 only)             │    state machine, lease fencing, ordering, │
   enigma_connector (FirebaseApi)                               │    payload bounds, append-only audit)       │
   │  Identity Toolkit REST: runtime identity sign-in/refresh   └────────────────────────────────────────────┘
   └─ Firestore REST (runtime ID token; rules apply) ─────────────────────────────▲
Owner workstation: scripts/firebase_admin.py (owner `firebase login`; bypasses rules by design)
```
No Cloud Functions, App Hosting, Cloud Run, Cloud Storage or Realtime Database: none are needed and the first three require Blaze.

## What replaced the FastAPI server
| Former server capability | Firebase Spark replacement |
|---|---|
| user auth (former self-hosted auth) | Firebase Authentication (email/password, Google, GitHub). A verified person bootstraps its own restricted `/users/{uid}` and one personal workspace; existing workspaces need a membership granted by the admin CLI |
| tenancy checks in FastAPI | Security Rules (`hasRole(ws, role)` on every path) |
| `enigma_submit_job` | one atomic batch: job (id = idempotency key) + user message + conversation touch + per-user admission counter (≥ 2 s gap, ≤ `maxJobsPerDay` per UTC day) |
| `enigma_claim_job` (`FOR UPDATE SKIP LOCKED`) | connector query + commit with `updateTime` precondition; rules: addressed runtime only, `attempt` = old+1 (fencing token), bounded lease |
| `enigma_append_events` | one immutable event-batch doc (id = firstSeq) + job update in one commit; rules: firstSeq = lastEventSeq+1, count matches, ≤64 events, lease held |
| `enigma_complete_job` (server re-hash) | assistant message `a_<job>` + job `succeeded` in one commit; rules verify `sha256(content)` = `result.textSha256` and `finalSeq` = `lastEventSeq` |
| fail / requeue / ack-cancel / request-cancel / expiry | explicit rule transitions; deadline = `createdAt + 10 min` derived in rules; terminal states immutable |
| runtime tokens (`enig_rt_*`, sha256 stored) | per-runtime Firebase Auth users bound by `/runtimeIdentities/{uid}`; revocation checked on every request |
| telemetry ingest | bounded batch docs (≤600 GPU / ≤120 vLLM rows) per 30 s, id = runtime_batch (idempotent) |
| dashboards (`series.py`) | same maths in the browser (`apps/web/lib/firebase/series.ts`) over live listeners |
| daily prune cron | `scripts/firebase_admin.py prune` (owner, dry run by default); Spark has no managed TTL |
| backups | `scripts/firebase_admin.py backup` (local JSON); managed export/PITR need billing |

**Unavailable / local-only (no trusted server on Spark):** active-jobs-per-runtime caps (replaced by per-user admission control: ≥ 2 s between submissions and a per-UTC-day cap, plus per-job event caps), server-side verification that the final text equals the concatenated stream events (see *Trusted-runtime boundary* in SECURITY.md), membership of existing workspaces and limit increases (admin CLI only), Auth-user disable/delete (admin CLI).

## Public sign-up and onboarding
1. Sign up at `/sign-up` with email/password (verification email sent), Google, or GitHub. Firebase Auth runs with *one account per email
   address*: a second provider for an existing address is **linked** after the person signs in with the original method; it never becomes a
   second identity. Unverified addresses (e.g. many GitHub sign-ins) must be verified before any data access.
2. `/onboarding` writes the caller's own profile (`selfService: true`, `maxWorkspaces 1`, `maxRuntimes 3`, `maxJobsPerDay 100`; the rules
   accept exactly this shape, only for `request.auth.uid`, only for verified `password`/`google.com`/`github.com` sign-ins that are not runtime
   identities), then one atomic batch: workspace + owner membership + slug + default project + counter. Re-running it returns the existing workspace.
3. A new account can reach nothing else: memberships of existing workspaces, higher limits and re-activation are admin-CLI operations
   (`set-member`, `set-limits`, `disable-user` / `enable-user`).

## Sign-in providers (Firebase console, no billing)
* **Email/Password**: enabled; email-enumeration protection on; email-link sign-in off.
* **Google**: enabled with the project's auto-created web OAuth client; support email set on the consent screen.
* **GitHub**: OAuth App owned by the owner — Homepage `https://engima-60fb0.web.app`, Authorization callback
  `https://engima-60fb0.firebaseapp.com/__/auth/handler` (the handler on the configured `authDomain`). The client secret is entered only in the
  Firebase console; it is never in this repository, a `NEXT_PUBLIC_` variable or a notebook.
* The web build must declare its providers: `NEXT_PUBLIC_FIREBASE_AUTH_PROVIDERS=password,google.com,github.com`. `next.config.ts` fails a
  production build if the list is missing or invalid, and refuses `NEXT_PUBLIC_FIREBASE_EMULATORS=1` unless the project id starts with `demo-`.
* Pop-up sign-in is primary; a blocked pop-up falls back to redirect sign-in. Phone/SMS and Identity Platform upgrades are not used.

## Firestore schema (all workspace data under `workspaces/{ws}`)
`users/{uid}` · `slugs/{slug}` · `runtimeIdentities/{authUid}` · `workspaces/{ws}` → `members/{uid}`, `projects/{p}`, `runtimes/{rt}`, `runs/{run}`,
`conversations/{c}/messages/{m}`, `jobs/{j}/events/{firstSeq}`, `telemetry/{rt}_{batch}`, `diagnostics/{attempt}_{seq}`, `audit/{id}`.
Composite indexes: `firebase/firestore.indexes.json` (job claim, lease reclaim, telemetry by project/run, conversations, runs, identities).

**Single source of truth.** `firestore.rules` and `firestore.indexes.json` are owned by the repository
`stokastisk-ai/firebase`; `firebase/` here holds byte-identical copies pinned by `firebase/config-lock.json` (checked by
`tests/test_firebase_config_lock.py`; the Firebase repository's CI checks the other direction). Hosting is still deployed from here.

**Query → index coverage.** `scripts/audit_firestore_indexes.py` catalogues every Firestore query shape in `apps/web/lib/firebase/router.ts`
and `connector/enigma_connector/firebase.py` and derives the composite index each needs; CI runs it statically, and
`--live` (owner workstation) proves every required index is READY in production. Note: `limitToLast()` runs with every order direction
reversed, so the dashboard's telemetry window needs `telemetry (projectId ASC, lastAt DESC)`; its absence caused the 2026-11-30
"The query requires an index" errors on /app, /app/gpus and /app/inference.

**Runtime identity.** Runtime names are not unique. The console treats the document id as authoritative, shows the first 8 characters of
the runtime, project and workspace ids, forgets a persisted runtime that is not in the current project, and shows a banner with a switch
button when a runtime is online in another project of the workspace. The connector verifies its registration by reading the runtime and
run documents back with its own identity and marks its run `ended` on a clean stop.

**Playground acceptance (live connector).** A job counts only if it was claimed, generated on the local vLLM (generated-token counter rose),
streamed, completed, and then **read back**: job `succeeded` for this runtime / lease / attempt with the committed SHA-256, and the stored events
reassembling to that hash. The rules only permit that job state together with the matching assistant message, so no rule change or extra read
access is needed. A lost `/complete` response is retried (idempotent); only Firestore decides the outcome. A failed startup stops the child;
the child also exits if the notebook kernel dies. States: `CONNECTOR_STARTING | HEALTHY | STOPPED | FAILED`; verdicts:
`PLAYGROUND_PASS | PARTIAL | IN_PROGRESS | NOT_TESTED | FAIL`.

**Notebook 03 session modes.** `FINITE_ACCEPTANCE` (default) keeps cell 03-7b waiting up to `WAIT_MINUTES` (20, plus 180 s grace for a job
still generating) for `REQUIRED_DISTINCT_JOBS` (2), then 03-8 shuts down, so "Run All" cannot stop the connector before prompts are sent.
`INTERACTIVE_PLAYGROUND` reports once and 03-8 raises `SHUTDOWN_HELD` (connector and vLLM keep running) until `STOP_CONNECTOR_NOW = True`
or the pass is reached. `NO_PROMPT_TEST = True` is a deliberate run without prompts. `STOP_CONNECTOR_NOW` is always honoured.

**Tokens, layout and freshness.** A job result carries `prompt_tokens`, `completion_tokens`, `total_tokens` and
`token_usage_source = vllm_stream_usage` only when the server sent a consistent per-request `usage` object; otherwise the console shows
"not reported". Stream chunks are not tokens. A connector may declare `parallelism {tp, pp, world_size, assigned_gpus}`; the console keeps
assigned GPUs apart from detected ones. Heartbeat age and telemetry sample age are judged separately (samples arrive in 30 s batches: live up
to 45 s, stale after 120 s). A run that was never closed is labelled stale for display only.

## Notebook 04: Gemma 3 1B IT on Stokastisk (2×T4)
Original `google/gemma-3-1b-it` safetensors at a pinned revision, loaded as **float32**: the T4 has no native BF16 and the engine refuses FP16
for Gemma 3. No quantized or substitute model is used. The notebooks install the published Stokastisk **wheel build 7**, which carries the attention change this model needs on a T4 (without it
global FP32 attention asks for 81920 bytes of shared memory; the limit is 65536). TP1, TP2 and PP2 passed on Kaggle on 2026-12-04 and
2026-12-06, including browser Playground jobs, with the candidate `7rc1`, which differs from build 7 only in the build tag and file
manifest. Build 7's own bytes and the regenerated notebooks have not been run on Kaggle.

| Mode | Layout | Proof required for PASS |
|---|---|---|
| TP1 | TP=1, PP=1, GPU 0 | worker report, server rank line, generation, token counter, benchmark, verified shutdown |
| TP2 | TP=2, PP=1, GPUs 0,1 | two distinct GPUs, every layer on both, parameters smaller than the TP1 worker's |
| PP2 | TP=1, PP=2, GPUs 0,1 (experimental) | two distinct GPUs, disjoint layer sets covering the model, every held layer executed |
| TP=2 with PP=2 | needs 4 GPUs; SDK world-size limit is 2 | gate only: `BLOCKED_INSUFFICIENT_GPUS` on 2×T4 |

Running it (owner, manually; settings are in cell 04-0, one new session each):
1. Accept the Gemma license at https://huggingface.co/google/gemma-3-1b-it; create a **read** token.
2. Upload the notebook; Accelerator **GPU T4 x2**; Internet on; attach Secrets `HF_TOKEN` and `ENIGMA_RUNTIME_TOKEN`. Set
   `ACKNOWLEDGE_PYDANTIC_SETTINGS_DOWNGRADE = True` if you accept the documented downgrade.
3. Kernel validation: `SELECTED_MODES="KERNEL_CHECK_ONLY"`. Run All. Stop here unless 04-5b is PASS.
4. `SELECTED_MODES="TP1"`, then `"TP2"`, then `"PP2"`. Download the evidence ZIP after each.
5. Playground, one mode per session: `SELECTED_MODES="TP2"`, `LIVE_MODE="TP2"` (same for PP2). The mode is served only after its offline
   proof, serving check and shutdown passed in that session. When 04-13 prints `ACCEPTANCE WINDOW OPEN`, send two different prompts.
6. Always download the executed notebook and the evidence ZIP. If the run stopped early, run 04-15 (or 04-16) by hand first.

A deterministic failure (kernel shared memory, model configuration refusal) is remembered on the VM for that exact artifact, model,
configuration and GPUs and not re-run unless `RETRY_FAILED=True`; a PASS is never reused.

## Notebooks 05-07 (stepped TP1 / TP2 / PP2)
05 is the unattended Qwen2.5 regression of build 7 (no secrets). 06 (finite acceptance windows) and 07 (timed interactive serving) serve Gemma 3
one layout at a time; no variable is edited. All three passed on Kaggle 2×T4 on 2026-12-06 with connector `2b94aff` ([TEST_REPORT](TEST_REPORT.md)).

**Notebook 03 closeout (2026-12-03).** `END_TO_END_PASS` with five browser jobs; production re-checked read-only on 2026-12-04. Details:
[TEST_REPORT](TEST_REPORT.md).

## Quota budget (Spark: 50k reads, 20k writes, 20k deletes per day; 1 GiB)
Connector defaults on Firebase: heartbeat 60 s (1 write), telemetry batch 30 s (1 write), claim poll 3 s hot / 15 s idle (1 read per empty query),
stream flush 1 s (2 writes per flush). A 12 h Kaggle session ≈ 720 heartbeats + 1,440 telemetry writes + ~3–14k poll reads. Browsers use shared
`onSnapshot` listeners, so a poll is a memory read and only changed documents are billed. App-side numbers are estimates; the Firebase usage
dashboard is authoritative. `RESOURCE_EXHAUSTED` is surfaced as "free daily quota used up"; billing is never enabled as a recovery.

Public accounts: sign-up costs ~4 reads + 6 writes (profile, workspace batch); each prompt costs 1 extra read (admission counter) and its batch
of 4 writes plus the runtime's stream writes. The per-user cap (default 100 prompts/day) and the 3-runtime cap bound one account's write volume;
a flood of accounts is bounded by Firebase Auth's own sign-up limits and email verification; cutting one off needs `disable-user`,
which also revokes the runtime identities it issued. Telemetry, diagnostic and audit writes are not rate-limited by rules. When a
daily quota is exhausted, writes fail until 00:00 Pacific; the app shows the quota message and nothing is retried in a loop.
Firebase App Check is **not enforced**: the Python Kaggle connector has no supported attestation provider, and enforcing it would block
runtimes. App Check would complement, not replace, Auth + Security Rules.

## What the console's numbers are
Measured: GPU readings (NVML), running/waiting requests, KV-cache use and token counters (vLLM `/metrics`), per-job TTFT and total time
(connector clock). Derived: tokens per second (counter differences), dashboard latency quantiles (histogram interpolation), runtime state
(heartbeat age and run status). Declared by the connector, not detected: TP, PP, assigned GPUs. Not reported: dtype and why a reply ended, so a
reply cut off at `max_tokens` looks completed. Software identity is self-reported and is not attestation. Unavailable values show as N/A.
