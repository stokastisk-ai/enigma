# Enigma web (Next.js 16 / React 19)

Static console (`output: 'export'`) served by Firebase Hosting. The browser signs in with Firebase Authentication (email/password, Google,
GitHub) and reads/writes Cloud Firestore directly; Firestore Security Rules are the authorisation layer (`../../firebase/firestore.rules`).
There is no server and no BFF.

```bash
npm ci
npm run typecheck && npm run lint && npm run test:unit
npx next build                       # -> out/ ; needs NEXT_PUBLIC_FIREBASE_* incl. NEXT_PUBLIC_FIREBASE_AUTH_PROVIDERS (see ../../.env.example)
npm run build:e2e                    # emulator-wired export in .next-e2e (never deployed)
# browser suite on the Firebase emulators, from the repo root:
#   firebase emulators:exec --only auth,firestore --project demo-enigma "npm --prefix apps/web run test:e2e"
```

Deployment: [../../docs/DEPLOYMENT.md](../../docs/DEPLOYMENT.md).
