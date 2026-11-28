# Test report — Firebase Spark migration (2026-11-29)

| Suite | Result | Where |
|---|---|---|
| Firestore Security Rules (Emulator Suite, `demo-enigma`) | **25/25 pass** | `firebase/tests/rules.test.mjs` |
| Connector ↔ Auth + Firestore emulators (production rules) | **8/8 pass** — register/claim/stream/complete with verified hash, 4-way concurrent claim (1 winner), stale-worker fencing (incl. raw rules attempt), gap/duplicate, cancel + partial text, duplicate telemetry, revocation, unbound identity | `tests/firebase_emulator/` |
| Python (local FastAPI, connector, SQL, notebooks) | **367 passed, 4 skipped** | `pytest --ignore=tests/firebase_emulator` |
| Web | typecheck ✔ · eslint ✔ · unit **8/8** · static export **15 routes** | `apps/web` |
| Live Hosting | 13 routes 200 on direct load, unknown → 404; CSP/HSTS/XFO/nosniff; pages `no-cache`, assets `immutable` | https://engima-60fb0.web.app |
| Live Firestore, unauthenticated | reads/list of workspaces, users, runtimeIdentities, slugs → **403** | REST with the public API key |
| Data migration | 60/60 documents verified, idempotent re-run identical | owner-only report |
| Stokastisk repo | 269 passed, 13 skipped, 2 xfailed; wheel 38,057,515 B / sha256 `fe80d7c3…0b3e` re-verified from Hugging Face | — |

**Not run yet (no claims made):** live sign-in / sign-out / verification / password reset (Firebase Auth not initialised in the console),
live authorised user reads/writes, browser end-to-end tests (the legacy BFF Playwright suite was removed; an emulator-based suite is pending),
Kaggle notebooks 01/02/03 (GPU acceptance requires a real Kaggle 2×T4 session run by the owner). Synthetic data appears only inside isolated tests.
