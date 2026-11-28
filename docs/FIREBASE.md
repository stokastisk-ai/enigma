# Enigma on Firebase Spark

## Architecture
```
Browser (static Next.js on Firebase Hosting)
   │  Firebase Auth (email/password; Google optional)            ┌────────────────────────────────────────────┐
   └─ Firestore Web SDK (user ID token) ───────────────────────► │ Cloud Firestore (Standard, nam5)           │
                                                                │   firestore.rules = the authorisation layer │
Kaggle 2×T4 notebook                                            │   (membership, roles, runtime scope, job   │
   Stokastisk build 5 (vLLM 0.25.1, 127.0.0.1 only)             │    state machine, lease fencing, ordering, │
   enigma_connector (FirebaseApi)                               │    payload bounds, append-only audit)       │
   │  Identity Toolkit REST: runtime identity sign-in/refresh   └────────────────────────────────────────────┘
   └─ Firestore REST (runtime ID token; rules apply) ─────────────────────────────▲
Owner workstation: scripts/firebase_admin.py, scripts/firebase_migrate_postgres.py (owner `firebase login`; bypasses rules by design)
```
No Cloud Functions, App Hosting, Cloud Run, Cloud Storage or Realtime Database: none are needed and the first three require Blaze.

## What replaced the FastAPI server
| Former server capability | Firebase Spark replacement |
|---|---|
| user auth (Better Auth / Neon) | Firebase Authentication; access additionally needs an admin-approved `/users/{uid}` (`betaApproved`) and a workspace membership |
| tenancy checks in FastAPI | Security Rules (`hasRole(ws, role)` on every path) |
| `enigma_submit_job` | one atomic batch: job (id = idempotency key) + user message + conversation touch + per-user 2 s throttle stamp |
| `enigma_claim_job` (`FOR UPDATE SKIP LOCKED`) | connector query + commit with `updateTime` precondition; rules: addressed runtime only, `attempt` = old+1 (fencing token), bounded lease |
| `enigma_append_events` | one immutable event-batch doc (id = firstSeq) + job update in one commit; rules: firstSeq = lastEventSeq+1, count matches, ≤64 events, lease held |
| `enigma_complete_job` (server re-hash) | assistant message `a_<job>` + job `succeeded` in one commit; rules verify `sha256(content)` = `result.textSha256` and `finalSeq` = `lastEventSeq` |
| fail / requeue / ack-cancel / request-cancel / expiry | explicit rule transitions; deadline = `createdAt + 10 min` derived in rules; terminal states immutable |
| runtime tokens (`enig_rt_*`, sha256 stored) | per-runtime Firebase Auth users bound by `/runtimeIdentities/{uid}`; revocation checked on every request |
| telemetry ingest | bounded batch docs (≤600 GPU / ≤120 vLLM rows) per 30 s, id = runtime_batch (idempotent) |
| dashboards (`series.py`) | same maths in the browser (`apps/web/lib/firebase/series.ts`) over live listeners |
| daily prune cron | `scripts/firebase_admin.py prune` (owner, dry run by default); Spark has no managed TTL |
| backups | `scripts/firebase_admin.py backup` (local JSON); managed export/PITR need billing |

**Unavailable / local-only (no trusted server on Spark):** active-jobs-per-runtime/user caps (replaced by a per-user 2 s submit throttle and the job/event caps), server-side verification that the final text equals the concatenated stream events (the runtime that produced the text writes it; rules verify the hash it declares), membership management and beta approval (admin CLI only), Auth-user disable/delete (admin CLI).

## Firestore schema (all workspace data under `workspaces/{ws}`)
`users/{uid}` · `slugs/{slug}` · `runtimeIdentities/{authUid}` · `workspaces/{ws}` → `members/{uid}`, `projects/{p}`, `runtimes/{rt}`, `runs/{run}`,
`conversations/{c}/messages/{m}`, `jobs/{j}/events/{firstSeq}`, `telemetry/{rt}_{batch}`, `diagnostics/{attempt}_{seq}`, `audit/{id}`.
Composite indexes: `firebase/firestore.indexes.json` (job claim, lease reclaim, telemetry by project/run, conversations, runs, identities).

## Quota budget (Spark: 50k reads, 20k writes, 20k deletes per day; 1 GiB)
Connector defaults on Firebase: heartbeat 60 s (1 write), telemetry batch 30 s (1 write), claim poll 3 s hot / 15 s idle (1 read per empty query),
stream flush 1 s (2 writes per flush). A 12 h Kaggle session ≈ 720 heartbeats + 1,440 telemetry writes + ~3–14k poll reads. Browsers use shared
`onSnapshot` listeners, so a poll is a memory read and only changed documents are billed. App-side numbers are estimates; the Firebase usage
dashboard is authoritative. `RESOURCE_EXHAUSTED` is surfaced as "free daily quota used up"; billing is never enabled as a recovery.
