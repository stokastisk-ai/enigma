import { expect, test } from "@playwright/test";
import { fsList, membersOf, newVerifiedUserWithWorkspace, PROJECT, uniqueEmail } from "./helpers";

/**
 * Reproduces the 2026-11-30 production situation in the emulators: three runtimes share the display name "p1-kaggle-stokastisk"; the real,
 * connected one is in project "Default", and the browser had persisted a NEW project and its never-connected runtime. Seed data is written with
 * the emulator admin bypass and is synthetic (no inference, no telemetry is claimed).
 */
const FS = `http://127.0.0.1:8080/v1/projects/${PROJECT}/databases/(default)/documents`;
const OWNER = { Authorization: "Bearer owner", "Content-Type": "application/json" };
type V = string | number | boolean | null | Date;
const enc = (v: V) => (v === null ? { nullValue: null } : v instanceof Date ? { timestampValue: v.toISOString() } : typeof v === "boolean" ? { booleanValue: v }
  : typeof v === "number" ? { integerValue: String(v) } : { stringValue: v });
async function put(path: string, fields: Record<string, V | Record<string, never>>) {
  const f = Object.fromEntries(Object.entries(fields).map(([k, v]) => [k, typeof v === "object" && v !== null && !(v instanceof Date) ? { mapValue: { fields: {} } } : enc(v as V)]));
  const r = await fetch(`${FS}/${path}`, { method: "PATCH", headers: OWNER, body: JSON.stringify({ fields: f }) });
  expect(r.ok, `seed ${path}`).toBeTruthy();
}
const NAME = "p1-kaggle-stokastisk";
const runtime = (project: string, extra: Record<string, V>) => ({ projectId: project, name: NAME, isMock: false, servedModel: null, tp: null, pp: null, maxModelLen: null,
  capabilities: {}, binaryIdentity: {}, lastHeartbeatAt: null, registeredAt: null, disabled: false, activeRunId: null, createdBy: "seed", createdAt: new Date(), ...extra });

async function seed(page: import("@playwright/test").Page) {
  const email = uniqueEmail("rtid");
  const uid = await newVerifiedUserWithWorkspace(page, email, "p1-stokastisk");
  const ws = (await membersOf(uid))[0];
  const def = (await fsList(`workspaces/${ws}/projects`))[0];
  const other = "e2e-project-2";
  const now = new Date();
  await put(`workspaces/${ws}/projects/${other}`, { name: NAME, createdBy: uid, createdAt: now, archivedAt: null });
  await put(`workspaces/${ws}/runtimes/c2b513fa-e2e-real`, runtime(def, { servedModel: "Qwen/Qwen2.5-0.5B-Instruct", tp: 1, pp: 1, maxModelLen: 2048, lastHeartbeatAt: now, registeredAt: now, activeRunId: "run-e2e" }));
  await put(`workspaces/${ws}/runtimes/b139ff77-e2e-mock`, runtime(def, { isMock: true }));
  await put(`workspaces/${ws}/runtimes/0315ff87-e2e-new`, runtime(other, {}));
  return { ws, def, other };
}

test("duplicate runtime names: the console finds the connected runtime in another project and switches to it by id", async ({ page }) => {
  const { def, other } = await seed(page);
  // the browser state of 2026-11-30: the new project and its never-connected runtime were persisted
  await page.evaluate(([p, r]) => { localStorage.setItem("enigma.project", p); localStorage.setItem("enigma.runtime", r); }, [other, "0315ff87-e2e-new"]);
  await page.goto("/app/playground");
  const banner = page.getByTestId("live-elsewhere");
  await expect(banner).toBeVisible();
  await expect(banner).toContainText("(c2b513fa)");
  await expect(banner).toContainText("online in project");
  await page.getByTestId("switch-to-live").click();
  await expect(page.getByTestId("crumb")).toContainText("Default");
  await expect(page.getByTestId("runtime-status").first()).toHaveAttribute("data-status", "online");
  await expect(page.getByTestId("offline-banner")).toHaveCount(0);
  await expect(page.getByTestId("live-elsewhere")).toHaveCount(0);
  expect(await page.evaluate(() => [localStorage.getItem("enigma.project"), localStorage.getItem("enigma.runtime")])).toEqual([def, "c2b513fa-e2e-real"]);
  // names are not unique: every runtime is identified by its short id
  await page.goto("/app/runtimes");
  const cards = page.getByTestId(`runtime-${NAME}`);
  await expect(cards).toHaveCount(2);                                          // real + mock in Default; the other project's runtime is not listed
  await expect(page.locator('[data-runtime-id="c2b513fa-e2e-real"]')).toContainText("c2b513fa");
  await expect(page.locator('[data-runtime-id="b139ff77-e2e-mock"]')).toContainText("Never connected");
});

test("a persisted runtime from another project is not resurrected; the live real runtime is preferred over a mock", async ({ page }) => {
  const { def } = await seed(page);
  await page.evaluate(([p]) => { localStorage.setItem("enigma.project", p); localStorage.setItem("enigma.runtime", "0315ff87-e2e-new"); }, [def]);
  await page.goto("/app/playground");
  await expect(page.getByTestId("runtime-status").first()).toHaveAttribute("data-status", "online");
  await expect.poll(() => page.evaluate(() => localStorage.getItem("enigma.runtime"))).toBeNull();
});

test("a cleanly stopped runtime is not shown as online while its last heartbeat is still fresh; a silent one reads Disconnected", async ({ page }) => {
  const { ws, def } = await seed(page);
  const run = (status: string) => put(`workspaces/${ws}/runs/run-e2e`, { projectId: def, runtimeId: "c2b513fa-e2e-real", status, isMock: false, startedAt: new Date(), endedAt: null });
  const card = page.locator('[data-runtime-id="c2b513fa-e2e-real"]').getByTestId("runtime-status");
  await run("ended");
  await page.evaluate(([p]) => localStorage.setItem("enigma.project", p), [def]);
  await page.goto("/app/runtimes");
  await expect(card).toHaveAttribute("data-status", "stopped");
  await run("aborted");
  await page.reload();
  await expect(card).toHaveAttribute("data-status", "disconnected");
});

test("mobile: runtime cards with long ids and the console header never scroll horizontally", async ({ browser }) => {
  const ctx = await browser.newContext({ viewport: { width: 390, height: 844 } });
  const page = await ctx.newPage();
  await seed(page);
  for (const path of ["/app/runtimes", "/app/playground", "/app"]) {
    await page.goto(path);
    await expect(page.getByTestId("crumb")).toContainText("p1-stokastisk");
    await expect(page.getByTestId("runtime-status").first()).toBeVisible();
    const [sw, cw] = await page.evaluate(() => [document.documentElement.scrollWidth, document.documentElement.clientWidth]);
    expect(sw, `${path} horizontal overflow`).toBeLessThanOrEqual(cw);
  }
  await ctx.close();
});
