// Firebase Hosting predeploy guard: refuses to deploy apps/web/out unless it is a production build for the expected project.
// Catches an emulator/test bundle, a missing provider list, or a bundle that references retired clouds (Railway/Neon/AWS/OCI/Clerk).
import { readdirSync, readFileSync, statSync } from "node:fs";
import { join } from "node:path";
const OUT = new URL("../apps/web/out/", import.meta.url).pathname;
const PROJECT = process.env.ENIGMA_FIREBASE_PROJECT || "engima-60fb0";
const files = [];
(function walk(d) { for (const n of readdirSync(d)) { const p = join(d, n); statSync(p).isDirectory() ? walk(p) : /\.(js|html)$/.test(n) && files.push(p); } })(OUT);
const text = files.map((f) => readFileSync(f, "utf8")).join("\n");
const problems = [];
if (!files.length) problems.push("apps/web/out is empty: run `npm --prefix apps/web run build` first");
if (!text.includes(`"${PROJECT}"`) && !text.includes(PROJECT)) problems.push(`bundle is not configured for ${PROJECT}`);
if (/demo-enigma|demo-api-key/.test(text)) problems.push("bundle was built for the emulators (demo-enigma)");
if (!/password,google\.com,github\.com|password,github\.com|password,google\.com/.test(text)) problems.push("sign-in provider list missing from the bundle");
const legacy = text.match(/[a-z0-9.-]*(railway\.app|neon\.tech|amazonaws\.com|lambda-url|oraclecloud|clerk\.accounts)[a-z0-9./-]*/gi);
if (legacy) problems.push(`legacy endpoints referenced: ${[...new Set(legacy)].slice(0, 5).join(", ")}`);
if (problems.length) { console.error("Hosting predeploy check FAILED:\n - " + problems.join("\n - ")); process.exit(1); }
console.log(`Hosting predeploy check passed: ${files.length} files, project ${PROJECT}`);
