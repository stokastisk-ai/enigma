# Deployment (Firebase Spark, project `engima-60fb0`)

Prerequisites: Firebase CLI pinned (`firebase-tools@15.36.0`), `firebase login` as the project owner, Spark plan confirmed in the console.
`.firebaserc` pins `engima-60fb0`; always pass `--project engima-60fb0` explicitly.

```bash
# 1. tests (emulators use project demo-enigma: they can never touch production)
npm --prefix apps/web run build:e2e      # emulator-wired export in apps/web/.next-e2e (never deployed)
firebase emulators:exec --only auth,firestore --project demo-enigma \
  "npm --prefix firebase run test:rules && python3.13 -m pytest -q tests/firebase_emulator && npm --prefix apps/web run test:e2e"
# 2. static web build with the PUBLIC web config (apps/web/.env.production.local, see .env.example)
cd apps/web && npm ci && npm run typecheck && npm run lint && npm run test:unit && npx next build && cd ../..
# 3. rules + indexes + hosting only (never an unrestricted `firebase deploy`). Rules deploy before hosting in the same command.
#    The hosting predeploy hook (scripts/check_hosting_bundle.mjs) refuses emulator bundles, missing provider lists and legacy endpoints.
firebase deploy --only firestore:rules,firestore:indexes,hosting --project engima-60fb0
```
CI (`.github/workflows/ci.yml`) runs every test above but does **not** deploy: deploying from Actions would need a service-account key (refused)
or Workload Identity Federation (an IAM change the owner has not approved). The owner's authenticated Firebase CLI is the deploy path.

Rollback: `firebase hosting:clone engima-60fb0@<previous-version-id> engima-60fb0:live` (version ids in the Hosting console release history),
and `git checkout <previous-commit> -- firebase/firestore.rules` + `firebase deploy --only firestore:rules`.

Hosting serves `apps/web/out` with security headers (CSP, HSTS, frame-ancestors none) from `firebase.json`. There are no rewrites to Cloud Run,
Functions or App Hosting.

## Console steps that the CLI cannot do on Spark
1. **Authentication → Sign-in method**: Email/Password, Google, GitHub enabled (see FIREBASE.md for the GitHub OAuth App values). Do not enable
   phone/SMS. Do not upgrade to Identity Platform. Keep *one account per email address* (default).
2. **Authentication → Settings → Authorized domains**: `engima-60fb0.web.app`, `engima-60fb0.firebaseapp.com` (and `localhost` for development).
3. **Usage and billing**: confirm the plan is **Spark** and no billing account is linked.

## Operating
* Sign-up is self-service. Grant access to an existing workspace: `scripts/firebase_admin.py set-member WS EMAIL member`;
  raise limits: `set-limits EMAIL --workspaces 2 --runtimes 5 --jobs-per-day 300`; block abuse: `disable-user EMAIL` (Auth + profile, immediate).
* Runtime keys: Enigma → Runtimes → New runtime / Rotate / Revoke (immediate). `scripts/firebase_admin.py revoke-runtime UID` also disables the Auth user.
* Retention: `scripts/firebase_admin.py prune` (dry run) then `--apply`. Backups: `scripts/firebase_admin.py backup DIR`.
* Kaggle: notebooks in `docs/kaggle/diagnostics/` (secret `ENIGMA_RUNTIME_TOKEN`).
