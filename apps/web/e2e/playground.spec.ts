import { spawn, type ChildProcess } from "node:child_process";
import { expect, test } from "@playwright/test";
import { readFileSync } from "node:fs";
import { fsList, membersOf, newVerifiedUserWithWorkspace, PROJECT, uniqueEmail } from "./helpers";

/**
 * The whole request path in the emulators: browser submit -> rules -> the real Python connector claims, streams and completes -> the page
 * follows it with listeners. The model is a scripted fake (e2e/test_runtime.py): nothing here measures a GPU.
 */
const FS = `http://127.0.0.1:8080/v1/projects/${PROJECT}/databases/(default)/documents`;
const OWNER = { Authorization: "Bearer owner", "Content-Type": "application/json" };
const enc = (v: unknown): object => v === null ? { nullValue: null } : v instanceof Date ? { timestampValue: v.toISOString() } : typeof v === "boolean" ? { booleanValue: v }
  : typeof v === "string" ? { stringValue: v } : { mapValue: { fields: {} } };
async function put(path: string, fields: Record<string, unknown>) {
  const r = await fetch(`${FS}/${path}`, { method: "PATCH", headers: OWNER, body: JSON.stringify({ fields: Object.fromEntries(Object.entries(fields).map(([k, v]) => [k, enc(v)])) }) });
  expect(r.ok, `seed ${path}`).toBeTruthy();
}

let runtime: ChildProcess | undefined;
test.afterEach(() => { runtime?.kill("SIGTERM"); runtime = undefined; });

async function startRuntime(ws: string, project: string, uid: string) {
  const rt = "e2e-runtime-0001";
  const now = new Date();
  const email = `rt-${Date.now().toString(36)}@runtimes.invalid`;
  const password = "runtime-secret-for-the-emulator";
  const signUp = await (await fetch("http://127.0.0.1:9099/identitytoolkit.googleapis.com/v1/accounts:signUp?key=demo-api-key", { method: "POST",
    headers: { "Content-Type": "application/json" }, body: JSON.stringify({ email, password, returnSecureToken: true }) })).json();
  await put(`workspaces/${ws}/runtimes/${rt}`, { projectId: project, name: "e2e", isMock: true, servedModel: null, tp: null, pp: null, maxModelLen: null,
    capabilities: {}, binaryIdentity: {}, lastHeartbeatAt: null, registeredAt: null, disabled: false, activeRunId: null, createdBy: uid, createdAt: now });
  await put(`runtimeIdentities/${signUp.localId}`, { workspaceId: ws, projectId: project, runtimeId: rt, isMock: true, label: "e2e", createdBy: uid, createdAt: now,
    expiresAt: new Date(Date.now() + 86400e3), revoked: false, revokedAt: null });
  const token = "efb1." + Buffer.from(JSON.stringify({ k: "demo-api-key", p: PROJECT, e: email, s: password, w: ws, j: project, r: rt })).toString("base64url");
  runtime = spawn(process.env.PYTHON ?? "python3.13", ["e2e/test_runtime.py"], { env: { ...process.env, ENIGMA_RUNTIME_TOKEN: token, ENIGMA_INSTANCE: "e2e",
    ENIGMA_MODE: "mock", ENIGMA_SERVED_MODEL: "scripted-test-model", ENIGMA_PROFILE: "interactive" }, stdio: ["ignore", "pipe", "inherit"] });
  await new Promise<void>((ok, bad) => { runtime!.stdout!.on("data", (d) => { if (String(d).includes("READY")) ok(); }); runtime!.on("exit", (c) => bad(new Error(`runtime exited ${c}`))); });
}

test("a prompt streams to the page, a cut-off reply says so, Stop works, and latency is recorded only when asked", async ({ page }) => {
  const uid = await newVerifiedUserWithWorkspace(page, uniqueEmail("play"), "playground");
  const ws = (await membersOf(uid))[0];
  await startRuntime(ws, (await fsList(`workspaces/${ws}/projects`))[0], uid);
  await page.goto("/app/playground");
  await expect(page.getByTestId("runtime-status").first()).toHaveAttribute("data-status", "online");
  const prompt = page.getByTestId("prompt-input");
  const replies = page.getByTestId("msg-assistant");

  await expect(page.getByTestId("latency-panel")).toContainText("Nothing is recorded");
  await prompt.fill("hello there");
  await page.getByTestId("send-button").click();
  await expect(replies).toHaveCount(1);
  await expect(replies.first()).toContainText("word0 word1");
  await expect(replies.first()).toContainText("word11");
  await expect(page.getByTestId("cut-off")).toHaveCount(0);
  await expect(page.getByTestId("latency-count")).toHaveCount(0);

  await page.getByTestId("latency-toggle").click();
  await page.waitForTimeout(2100);                                              // the rules require 2 s between prompts
  await prompt.fill("a long one");
  await page.getByTestId("send-button").click();
  await expect(page.getByTestId("msg-live")).toContainText("word0");           // visible while still generating
  await expect(replies).toHaveCount(2);
  await expect(page.getByTestId("cut-off")).toHaveCount(1);
  await expect(page.getByTestId("msg-live")).toHaveCount(0);
  await expect(page.getByTestId("msg-user")).toHaveCount(2);                    // the optimistic prompt was replaced, not duplicated
  await expect(page.getByTestId("latency-count")).toContainText("1 successful request");
  for (const phase of ["ttft", "queue_wait", "first_store", "complete"]) await expect(page.getByTestId(`latency-${phase}`)).toContainText(/\d (ms|s)/);

  const download = page.waitForEvent("download");
  await page.getByTestId("latency-export-json").click();
  const text = readFileSync(await (await download).path(), "utf8");
  const exported = JSON.parse(text);
  expect([exported.schema, exported.sample_count, exported.samples[0].profile, exported.samples[0].connector_version]).toEqual(["enigma-latency-export", 1, "interactive", "0.1.0"]);
  expect(exported.samples[0].job).toMatch(/^[0-9a-f]{12}$/);
  expect(text).not.toContain("a long one");
  expect(text).not.toContain("word0");

  await page.waitForTimeout(2100);
  await prompt.fill("slow please");
  await page.getByTestId("send-button").click();
  await expect(page.getByTestId("msg-live")).toContainText("word1");
  await page.getByTestId("cancel-button").click();
  await expect(page.getByTestId("msg-assistant")).toHaveCount(3);
  await expect(page.getByTestId("msg-assistant").last()).toContainText("Stopped early");
  await expect(page.getByTestId("send-button")).toBeVisible();
});
