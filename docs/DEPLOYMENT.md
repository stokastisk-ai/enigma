# Deployment (Firebase Spark, project `engima-60fb0`)

Prerequisites: Firebase CLI pinned (`firebase-tools@15.36.0`), `firebase login` as the project owner, Spark plan confirmed in the console.
`.firebaserc` pins `engima-60fb0`; always pass `--project engima-60fb0` explicitly.

```bash
# 1. tests (emulators use project demo-enigma: they can never touch production)
firebase emulators:exec --only auth,firestore --project demo-enigma "npm --prefix firebase run test:rules && python3.13 -m pytest -q tests/firebase_emulator"
# 2. static web build with the PUBLIC web config (apps/web/.env.production.local, see .env.example)
cd apps/web && npm ci && npm run typecheck && npm run lint && npm run test:unit && npx next build && cd ../..
# 3. rules + indexes + hosting only (never an unrestricted `firebase deploy`)
firebase deploy --only firestore:rules,firestore:indexes,hosting --project engima-60fb0
```
Hosting serves `apps/web/out` with security headers (CSP, HSTS, frame-ancestors none) from `firebase.json`. There are no rewrites to Cloud Run,
Functions or App Hosting.

## Console steps that the CLI cannot do on Spark
1. **Authentication → Get started**; enable **Email/Password** (and optionally **Google**). Do not enable phone/SMS. Do not upgrade to Identity Platform.
2. **Authentication → Settings → Authorized domains**: keep `engima-60fb0.web.app` and `engima-60fb0.firebaseapp.com`.
3. **Usage and billing**: confirm the plan is **Spark** and no billing account is linked.

## Operating
* Approve a beta user: `python3.13 scripts/firebase_admin.py approve-user EMAIL [--workspace WS --role member]`
* Runtime keys: Enigma → Runtimes → New runtime / Rotate / Revoke (immediate). `scripts/firebase_admin.py revoke-runtime UID` also disables the Auth user.
* Retention: `scripts/firebase_admin.py prune` (dry run) then `--apply`. Backups: `scripts/firebase_admin.py backup DIR`.
* Kaggle: notebooks in `docs/kaggle/diagnostics/` (secret `ENIGMA_RUNTIME_TOKEN`).
