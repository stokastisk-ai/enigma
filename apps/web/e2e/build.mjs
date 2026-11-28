// Builds the static export against the Firebase EMULATORS (project demo-enigma). With a custom distDir, `next build` writes the export into
// that dir (.next-e2e/), so the production export in out/ is never touched. Every NEXT_PUBLIC_FIREBASE_* value is set explicitly so the
// real project's public config (.env.production.local) cannot leak into the test bundle, and the emulator switch cannot leak into out/.
import { execFileSync } from "node:child_process";
const env = { ...process.env, ENIGMA_DIST_DIR: ".next-e2e", NEXT_PUBLIC_FIREBASE_EMULATORS: "1", NEXT_PUBLIC_FIREBASE_API_KEY: "demo-api-key",
  NEXT_PUBLIC_FIREBASE_AUTH_DOMAIN: "demo-enigma.firebaseapp.com", NEXT_PUBLIC_FIREBASE_PROJECT_ID: "demo-enigma", NEXT_PUBLIC_FIREBASE_APP_ID: "1:0:web:demo",
  NEXT_PUBLIC_FIREBASE_MESSAGING_SENDER_ID: "0", NEXT_PUBLIC_FIREBASE_AUTH_PROVIDERS: "password,google.com,github.com" };
execFileSync("npx", ["next", "build"], { stdio: "inherit", env });
