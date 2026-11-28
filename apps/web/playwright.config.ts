import { defineConfig, devices } from "@playwright/test";

/**
 * Browser integration tests: the static export built against the Firebase Auth + Firestore EMULATORS (project `demo-enigma`, which the
 * emulators cannot connect to any real project) and served like Firebase Hosting. OAuth here is the Auth emulator's fake IdP: it proves the
 * app's Google/GitHub flows and linking logic, NOT live provider configuration (that is a separate, manual live check).
 * Run from the repo root:  firebase emulators:exec --only auth,firestore --project demo-enigma "npm --prefix apps/web run test:e2e"
 */
export default defineConfig({
  testDir: "./e2e",
  timeout: 90_000,
  expect: { timeout: 15_000 },
  fullyParallel: false,
  workers: 1,
  retries: 0,
  reporter: [["list"]],
  use: { baseURL: "http://127.0.0.1:3100", channel: "chrome", trace: "retain-on-failure", screenshot: "only-on-failure" },
  projects: [{ name: "desktop", use: { ...devices["Desktop Chrome"], channel: "chrome" } }],
  webServer: { command: "node e2e/serve.mjs", url: "http://127.0.0.1:3100/", reuseExistingServer: false, env: { PORT: "3100" } },
});
