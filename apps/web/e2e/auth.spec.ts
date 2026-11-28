import AxeBuilder from "@axe-core/playwright";
import { expect, test, type Page } from "@playwright/test";
import {
  authUsers, emulatorIdp, idToken, fsGet, fsList, membersOf, newVerifiedUserWithWorkspace, oobCodes, PASSWORD, resetEmulators, setDisabled, signIn, signUpWithEmail,
  uniqueEmail, verifyEmail,
} from "./helpers";

// Emulated identities only (project demo-enigma). OAuth below is the Auth emulator's fake IdP, not live Google/GitHub.
test.beforeEach(async () => { await resetEmulators(); });

/**
 * The Auth emulator's fake IdP always asserts email_verified=true (firebase-tools widget_ui.js), i.e. it behaves like a provider that vouches
 * for the address and Firebase auto-links. Real GitHub sign-ins usually carry an UNVERIFIED email, which makes Firebase demand proof of control
 * (account-exists-with-different-credential). `unverifiedEmail` patches the widget's claim so the test exercises that production path.
 */
async function oauth(page: Page, which: "google" | "github", email: string | null, { unverifiedEmail = false } = {}) {
  if (unverifiedEmail) {
    await page.context().route("http://127.0.0.1:9099/emulator/auth/handler**", async (route) => {
      const r = await route.fetch();
      const body = (await r.text()).replace("email_verified: true", "email_verified: false");
      expect(body).toContain("email_verified: false");
      await route.fulfill({ response: r, body });
    });
  }
  const [popup] = await Promise.all([page.waitForEvent("popup"), page.getByTestId(`oauth-${which}`).click()]);
  await emulatorIdp(popup, { email });
  await popup.waitForEvent("close").catch(() => {});
}

test("homepage links to sign-in and account creation; every public route loads directly", async ({ page }) => {
  await page.goto("/");
  await expect(page.getByRole("link", { name: "Create account" })).toBeVisible();
  await expect(page.getByRole("link", { name: "Sign in" }).first()).toBeVisible();
  await expect(page.getByText(/private beta/i)).toHaveCount(0);
  for (const path of ["/", "/sign-in", "/sign-up", "/onboarding", "/app", "/app/gpus", "/app/inference", "/app/runs", "/app/playground", "/app/runtimes",
    "/app/projects", "/app/settings/api-keys", "/app/settings/account"]) {
    const r = await page.goto(path);
    expect(r?.status(), path).toBe(200);
  }
  await page.goto("/sign-up");
  await expect(page.getByTestId("oauth-google")).toBeVisible();
  await expect(page.getByTestId("oauth-github")).toBeVisible();
  await page.goto("/sign-in");
  await expect(page.getByTestId("oauth-google")).toBeVisible();
  await expect(page.getByTestId("oauth-github")).toBeVisible();
});

test("email sign-up -> verification -> isolated personal workspace; reload keeps the session; sign-out ends it", async ({ page }) => {
  const email = uniqueEmail("alice");
  const uid = await newVerifiedUserWithWorkspace(page, email, "Alice Lab");
  const prof = await fsGet(`users/${uid}`);
  expect(prof?.selfService).toEqual({ booleanValue: true });
  expect(prof?.maxWorkspaces).toEqual({ integerValue: "1" });
  expect(await membersOf(uid)).toHaveLength(1);
  await page.reload();
  await expect(page.getByTestId("crumb")).toContainText("Alice Lab");
  await page.goto("/app/settings/account");
  await expect(page.getByTestId("linked-providers")).toContainText("Email and password");
  await page.getByTestId("sign-out").click();
  await page.waitForURL((u) => u.pathname === "/");
  await page.goto("/app");
  await page.waitForURL("**/sign-in");
});

test("onboarding is idempotent: repeating it never creates a second workspace", async ({ page }) => {
  const email = uniqueEmail("dup");
  const uid = await newVerifiedUserWithWorkspace(page, email, "Only One");
  await page.goto("/onboarding");
  await page.getByLabel("Workspace name").fill("Second Try");
  await page.getByRole("button", { name: "Create workspace" }).click();
  await page.waitForURL(/\/app$/);
  expect(await membersOf(uid)).toHaveLength(1);
  expect(await fsList("workspaces")).toHaveLength(1);
});

test("unverified accounts stay on the verification screen and cannot reach the console", async ({ page }) => {
  const email = uniqueEmail("unv");
  await signUpWithEmail(page, email);
  expect((await oobCodes(email, "VERIFY_EMAIL")).length).toBe(1);
  await page.getByTestId("verified-recheck").click();
  await expect(page.getByTestId("auth-error")).toContainText("Still not verified");
  await page.goto("/app");
  await page.waitForURL("**/sign-in");
  const u = (await authUsers()).find((x) => x.email === email)!;
  expect(await fsGet(`users/${u.localId}`)).toBeNull();                   // no profile, no workspace before verification
});

test("sign-in errors do not reveal whether an account exists; password reset answers identically", async ({ page }) => {
  const email = uniqueEmail("enum");
  await signUpWithEmail(page, email);
  await page.getByRole("button", { name: "Use a different account" }).click();
  await signIn(page, email, "wrong password 123");
  const wrong = await page.getByTestId("auth-error").innerText();
  await signIn(page, uniqueEmail("nobody"), "wrong password 123");
  expect(await page.getByTestId("auth-error").innerText()).toBe(wrong);
  for (const addr of [email, uniqueEmail("ghost")]) {
    await page.goto("/sign-in");
    await page.getByLabel("Email").fill(addr);
    await page.getByTestId("reset-password").click();
    await expect(page.getByTestId("auth-notice")).toContainText("If an account exists");
  }
  expect((await oobCodes(email, "PASSWORD_RESET")).length).toBe(1);
});

test("duplicate email sign-up shows a neutral message", async ({ page }) => {
  const email = uniqueEmail("twice");
  await signUpWithEmail(page, email);
  await page.getByRole("button", { name: "Use a different account" }).click();
  await page.goto("/sign-up");
  await page.getByLabel("Email").fill(email);
  await page.getByLabel("Password", { exact: true }).fill(PASSWORD);
  await page.getByLabel("Confirm password").fill(PASSWORD);
  await page.getByTestId("auth-submit").click();
  await expect(page.getByTestId("auth-error")).toContainText("could not create an account");
  expect((await authUsers()).filter((u) => u.email === email)).toHaveLength(1);
});

test("Google sign-in (emulated IdP) onboards a new account", async ({ page }) => {
  const email = uniqueEmail("gina");
  await page.goto("/sign-up");
  await oauth(page, "google", email);
  // the emulator IdP does not vouch for the address, so the app falls back to its own verification email
  const verify = page.getByRole("heading", { name: "Verify your email" });
  if (await verify.isVisible().catch(() => false) || (await page.waitForURL(/\/(onboarding|app)$/, { timeout: 5000 }).then(() => false).catch(() => true))) {
    await verifyEmail(email);
    await page.getByTestId("verified-recheck").click();
  }
  await page.waitForURL("**/onboarding");
  await page.getByLabel("Workspace name").fill("Gina Lab");
  await page.getByRole("button", { name: "Create workspace" }).click();
  await page.waitForURL(/\/app$/);
  const u = (await authUsers()).find((x) => x.email === email)!;
  expect(u.providerUserInfo?.map((p) => p.providerId)).toEqual(["google.com"]);
});

// Provider-agnostic confirm-then-link path. Driven with Google because the Auth emulator rejects GitHub credential linking
// ("the-auth-emulator-does-not-support-github.com-sign-in-with-credentials"); GitHub linking is verified live (docs/TEST_REPORT.md).
test("OAuth sign-in for an email that already has a password account links only after proving control (no duplicate identity)", async ({ page }) => {
  const email = uniqueEmail("linker");
  const uid = await newVerifiedUserWithWorkspace(page, email, "Linker Lab");
  await page.getByTestId("sign-out").click();
  await page.waitForURL((u) => u.pathname === "/");
  await page.goto("/sign-in");
  await oauth(page, "google", email, { unverifiedEmail: true });
  await expect(page.getByTestId("auth-error")).toContainText("already uses this email address");
  await expect(page.getByTestId("link-pending")).toBeVisible();
  expect((await authUsers()).filter((u) => u.email === email)).toHaveLength(1);           // no second account was created
  await page.getByLabel("Password", { exact: true }).fill(PASSWORD);                        // email was prefilled from the OAuth error
  await page.getByTestId("auth-submit").click();
  await page.waitForURL(/\/app$/);
  const u = (await authUsers()).find((x) => x.email === email)!;
  expect(u.localId).toBe(uid);                                                                  // same identity, same workspace ownership
  expect(u.providerUserInfo?.map((p) => p.providerId).sort()).toEqual(["google.com", "password"]);
  expect(await membersOf(uid)).toHaveLength(1);
});

test("a provider that vouches for the email (emulator default) links into the SAME identity, never a duplicate", async ({ page }) => {
  const email = uniqueEmail("trusted");
  const uid = await newVerifiedUserWithWorkspace(page, email, "Trusted Lab");
  await page.getByTestId("sign-out").click();
  await page.waitForURL((u) => u.pathname === "/");
  await page.goto("/sign-in");
  await oauth(page, "github", email);
  await page.waitForURL(/\/app$/);
  await expect(page.getByTestId("crumb")).toContainText("Trusted Lab");
  const users = (await authUsers()).filter((u) => u.email === email);
  expect(users).toHaveLength(1);
  expect(users[0].localId).toBe(uid);
});

test("linking GitHub from Account settings attaches it to the signed-in identity", async ({ page }) => {
  const email = uniqueEmail("acct");
  const uid = await newVerifiedUserWithWorkspace(page, email, "Acct Lab");
  await page.goto("/app/settings/account");
  const [popup] = await Promise.all([page.waitForEvent("popup"), page.getByTestId("link-github").click()]);
  await emulatorIdp(popup, { email });
  await expect(page.getByTestId("linked-providers")).toContainText("GitHub linked.");
  const u = (await authUsers()).find((x) => x.localId === uid)!;
  expect(u.providerUserInfo?.map((p) => p.providerId).sort()).toEqual(["github.com", "password"]);
});

test("disabled accounts cannot sign in", async ({ page }) => {
  const email = uniqueEmail("banned");
  const uid = await newVerifiedUserWithWorkspace(page, email, "Banned Lab");
  await page.getByTestId("sign-out").click();
  await setDisabled(uid, true);
  await signIn(page, email);
  await expect(page.getByTestId("auth-error")).toContainText("disabled");
});

test("tenants are isolated: B's own ID token cannot read A's workspace or jobs", async ({ page, browser }) => {
  const uidA = await newVerifiedUserWithWorkspace(page, uniqueEmail("tenant-a"), "Tenant A Lab");
  const ctx = await browser.newContext();
  const pb = await ctx.newPage();
  const emailB = uniqueEmail("tenant-b");
  await newVerifiedUserWithWorkspace(pb, emailB, "Tenant B Lab");
  await expect(pb.getByTestId("crumb")).not.toContainText("Tenant A");
  const [wsA] = await membersOf(uidA);
  const tokenB = await idToken(emailB);
  for (const path of [`workspaces/${wsA}`, `workspaces/${wsA}/projects`, `workspaces/${wsA}/jobs`, `users/${uidA}`]) {
    const r = await fetch(`http://127.0.0.1:8080/v1/projects/demo-enigma/databases/(default)/documents/${path}`, { headers: { Authorization: `Bearer ${tokenB}` } });
    expect(r.status, path).toBe(403);
  }
  await ctx.close();
});

test("a new owner can create a runtime in their own workspace and receives a one-time runtime key", async ({ page }) => {
  const uid = await newVerifiedUserWithWorkspace(page, uniqueEmail("rtowner"), "Runtime Lab");
  await page.goto("/app/runtimes");
  await page.getByTestId("new-runtime").click();
  await page.locator("#rname").fill("kaggle-t4x2");
  await page.getByRole("dialog").getByRole("button", { name: /create/i }).click();
  await expect(page.getByText(/efb1\./).first()).toBeVisible();
  const prof = await fsGet(`users/${uid}`);
  expect(prof?.runtimesCreated).toEqual({ integerValue: "1" });
});

test("no serious accessibility violations on the public auth pages (dark and light)", async ({ page }) => {
  for (const scheme of ["dark", "light"] as const) {
    await page.emulateMedia({ colorScheme: scheme });
    for (const path of ["/", "/sign-in", "/sign-up"]) {
      await page.goto(path);
      await page.waitForLoadState("networkidle");
      const res = await new AxeBuilder({ page }).withTags(["wcag2a", "wcag2aa"]).analyze();
      const bad = res.violations.filter((v) => v.impact === "serious" || v.impact === "critical");
      expect(bad.map((v) => `${scheme} ${path}: ${v.id} ${v.nodes[0]?.target}`)).toEqual([]);
    }
  }
});

test("mobile: sign-up has no horizontal scroll", async ({ browser }) => {
  const ctx = await browser.newContext({ viewport: { width: 360, height: 780 }, isMobile: true });
  const p = await ctx.newPage();
  for (const path of ["/", "/sign-up", "/sign-in"]) {
    await p.goto(path);
    expect(await p.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth), path).toBeLessThanOrEqual(1);
  }
  await ctx.close();
});
