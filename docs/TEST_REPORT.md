# Test report — notebooks 05-07 on Kaggle 2×T4 (runs of 2026-12-06)

> **2026-12-08:** the notebooks now install the published wheel **build 7**. It differs from the tested `7rc1` only in the build tag and file manifest.
> Everything below records runs of earlier artifacts and notebook revisions; build 7 and the regenerated notebooks have **NOT_RUN** on Kaggle.

Run by the owner; UTC dates. Connector `2b94aff33a2746e3c4b3000c28c53ff7125b4928`, experimental candidate `0.1.0-7rc1` derived from build 5.
Executed code cells equal the generated ones. Evidence archive manifests verified; no secret pattern found. Redacted records are in the
Stokastisk repository (`evidence/candidate-7rc1/`).

| Run | Result |
|---|---|
| 05, attempt `20261206T221221Z-5e21a5be`, Qwen2.5 FP16 | **PASS** 8/8 executed cases: 0.5B and 3B in TP1, TP2, PP2; Coder-7B in TP2, PP2 (TP1 blocked by memory) |
| 06, attempt `20261206T224305Z-e50a5ffe`, Gemma 3 1B IT FP32 | **PASS** TP1, TP2, PP2: offline, serving, benchmark, registration, heartbeat, telemetry, independent live health, shutdown; **`PLAYGROUND_PASS`** 6/6 jobs |
| 07, attempt `20261206T234135Z-5998bd38`, interactive | **PASS** same layouts; **`PLAYGROUND_PASS`** 17/17 jobs |
| TP2 with PP2 | `BLOCKED_INSUFFICIENT_GPUS` |

Connector sessions in 06 and 07: no failed heartbeat, rejected telemetry batch, failed job, missing-index error or OOM kill; every run closed.

Known and left as is:
* Stopping the TP2 server logs one vLLM `EngineDeadError` traceback after the shutdown signal. Exit code 0; port and GPU memory released.
* A reply that reaches *Max new tokens* (default 256) is stored as completed and the console does not mark it as cut off.
* Lockfile only: `websocket-driver` 0.8.2 → 0.8.3 and `cross-spawn` 7.0.6 → 7.1.2 in `apps/web` (published advisories). No project version change.
* `npm audit` still reports `@grpc/grpc-js` through the `firebase` package's Node build. The browser bundle uses the web transport; the only
  fix npm offers is a major downgrade of `firebase`.

# Test report — Notebook 03 closeout and Notebook 04 repairs (2026-12-04)

Local: `/usr/local/bin/python3.13` (3.13.15), Node 24.22.2; no virtual environment or container; no local GPU use.

| Suite | Result |
|---|---|
| Python (`pytest --ignore=tests/firebase_emulator`) | **551 passed, 4 skipped** |
| Connector + notebook cells ↔ Auth/Firestore emulators | **24/24** |
| Security Rules (emulator; rules unchanged) | **37/37** |
| Web | typecheck ✔ · lint ✔ · unit **24/24** · browser (emulators) **18/18** · static export ✔ |
| Notebook 03 on real Kaggle 2×T4, connector `4e2d3a06`, run by the owner 2026-12-03 (attempt `20261203T145640Z-088db3ae`) | **`END_TO_END_PASS`**, **`PLAYGROUND_PASS`** with 5 browser jobs, Qwen2.5-0.5B-Instruct, build 5, TP=1/PP=1; evidence manifest 19/19. The executed notebook's environment cell had been corrected by the owner (see below) |
| Read-only check of production for that run (2026-12-04, owner login, GET only) | 5/5 jobs `succeeded` on attempt 1; stored events gap-free and reassembling to the committed SHA-256; a committed assistant message for each; run `ended`; 9/9 composite indexes READY |
| Notebook 04 on real Kaggle 2×T4, 2026-12-03 (attempt `20261203T154047Z-0cab08cc`, owner-edited cells) | model access and 2-rank NCCL all-reduce **PASS**; FP16 **refused** by the engine; TP1 and PP2 offline and TP2 serving **FAIL**: attention kernel needs 81920 bytes of shared memory, T4 limit 65536; TP2 offline proof not run; Playground **NOT_TESTED** |
| Repaired Notebook 04 on Kaggle | **NOT_RUN**: CPU dry run against fakes only. GPU kernel check, candidate SDK, TP1, TP2, PP2 and Playground: **NOT_TESTED** |

Defects fixed here that the earlier fake-based dry run did not show: the shared environment cell passed `gpus=` twice (notebooks 02–04), and
notebook 04 passed `name=` to `mark()` three times; both are `TypeError`s on Kaggle. The dry run now uses the real signatures and a static
check covers all four notebooks. An engine that had already exited and held nothing was also recorded as a failed shutdown.

# Test report — token usage, TP/PP metadata and Notebook 04 (2026-12-03)

Local: `/usr/local/bin/python3.13` (3.13.15), Node 24.22.2; no virtual environment or container; no local GPU use.

| Suite | Result |
|---|---|
| Python (`pytest --ignore=tests/firebase_emulator`) | **532 passed, 4 skipped** |
| Connector + notebook cells ↔ Auth/Firestore emulators | **24/24** |
| Security Rules (emulator; rules unchanged) | **37/37** |
| Web | typecheck ✔ · lint ✔ · unit **24/24** · browser (emulators) **18/18** · static export ✔ |
| Notebook 03 on real Kaggle 2×T4, connector `4e2d3a06`, run by the owner 2026-12-02 | server, local inference, connector, registration, heartbeat, telemetry, shutdown **PASS**; browser-to-GPU Playground job **PASS for one job** (read back from Firestore); two-job acceptance **PARTIAL (1/2)**; overall **INCONCLUSIVE** |
| Notebook 04 | CPU dry run of its orchestration cells against fakes only. **Gemma access, TP1, TP2, PP2, serving and Playground on Kaggle: NOT_TESTED** |

# Test report — Playground acceptance window (2026-12-02)

Local: Ubuntu 24.04, `/usr/local/bin/python3.13` (3.13.15), Node 24.22.2, OpenJDK 21; no virtual environment or container.

| Suite | Result |
|---|---|
| Python (`pytest --ignore=tests/firebase_emulator`) | **447 passed, 4 skipped** (1 physical-GPU test, 3 documented zero-valued settings) |
| Connector + notebook cells ↔ Auth/Firestore emulators | **24/24** (3 new: generated cells 03-7b/03-8 against a real supervised connector with 2, 1 and 0 prompts) |
| Security Rules (emulator) | **37/37** |
| Web | typecheck ✔ · lint ✔ · unit **20/20** · browser (emulators) **18/18** · static export ✔ |
| Real Kaggle 2×T4, attempt `20261202T111343Z-d474942d`, connector `4e2d3a06` (run by the owner) | startup, registration, heartbeat, telemetry, shutdown **PASS**; **real Playground job completion NOT TESTED** (no job was created); overall `CONNECTOR_HEALTHY_PLAYGROUND_NOT_TESTED` |
| Notebook 03 with the new session modes on Kaggle | **NOT_RUN** |

# Test report — public sign-up on Firebase Spark (2026-11-29)

Classification: VERIFIED = observed in this run; NOT_RUN = not executed (no claim made).

| Suite | Result | Where |
|---|---|---|
| Firestore Security Rules (Emulator Suite, `demo-enigma`) | **VERIFIED 37/37** (25 existing + 12 adversarial public sign-up: privileged/malformed/oversized profiles, A→B profile writes, unverified / anonymous / custom-token / runtime identities signing up, duplicate onboarding, joining existing workspaces, cross-tenant reads + collection-group queries, shared-runtime job submission, runtime cap, daily job cap, stale tokens, lease takeover, disabled accounts) | `firebase/tests/rules.test.mjs` |
| Connector ↔ Auth + Firestore emulators (production rules) | **VERIFIED 8/8** | `tests/firebase_emulator/` |
| Browser (Chrome) ↔ Auth + Firestore emulators | **VERIFIED 15/15**: homepage links, direct loads of 13 routes, email sign-up → verification → onboarding → reload → sign-out, idempotent onboarding, unverified users blocked, no account enumeration (sign-in + reset), neutral duplicate sign-up, Google sign-up, confirm-then-link for an existing address, trusted-provider auto-link to the same uid, Account → link GitHub, disabled accounts, cross-tenant REST with a real ID token, runtime creation, axe (dark/light), mobile width | `apps/web/e2e/` |
| Python (local FastAPI, connector, SQL, notebooks) | **VERIFIED 367 passed, 4 skipped**. The earlier intermittent NVML-probe failures were test timing (iteration counts asserted inside a 120–150 ms wall-clock window); the tests now stop after a fixed number of samples and pass under 4-core CPU load. Probe code unchanged | `pytest --ignore=tests/firebase_emulator` |
| Web | typecheck ✔ · eslint ✔ · unit **15/15** · static export **16 routes** · build guards reject invalid provider lists and emulator mode outside `demo-*` | `apps/web` |
| Live production Security Rules (throwaway `*.invalid` accounts, deleted afterwards) | **VERIFIED 18/18**: unverified → 403; privileged/foreign profile → 403; self-service profile 200, duplicate 409; onboarding batch 200; second workspace 403; tenant B → A 403; new user → migrated workspace read/join 403; list users / runtimeIdentities 403; self-raise limits 403; uncounted runtime 403, counted runtime 200; unauthenticated 403 | owner-only script |
| Live Hosting | all routes 200 on direct load, unknown → 404; CSP/HSTS/XFO/COOP headers; Google and GitHub pop-ups reach the providers' sign-in pages for this app; browser contacts only Firebase/Google hosts | https://engima-60fb0.web.app |
| Legacy Auth import | **VERIFIED**: the legacy scrypt hashes (N=16384, r=16, p=1, dkLen=64, hex-string salt, NFKC) import as STANDARD_SCRYPT — proven live with throwaway users (right password accepted, wrong rejected); 3 users imported with their original UIDs, profiles and 2 owner memberships intact | owner-only report |

**Emulator limits (stated, not hidden):** the Auth emulator's fake IdP always asserts `email_verified: true` and rejects GitHub
credential linking, so the confirm-then-link path is driven with Google and an `email_verified: false` patch; email-less GitHub accounts
cannot be produced. Emulated OAuth proves the app logic, not the live provider configuration.

**NOT_RUN (needs the owner):** a real sign-in by each legacy user with their existing password; a real Google and GitHub sign-in and
link on production; delivery of verification / reset emails to a real inbox; Kaggle notebooks 01/02/03 on 2×T4 (GPU acceptance).
