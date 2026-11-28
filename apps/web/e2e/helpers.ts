import { expect, type Page } from "@playwright/test";

/** Firebase Emulator Suite admin endpoints (project demo-enigma). `Bearer owner` is the emulators' admin bypass; never valid in production. */
export const PROJECT = "demo-enigma";
const AUTH = "http://127.0.0.1:9099";
const FS = "http://127.0.0.1:8080";
const OWNER = { Authorization: "Bearer owner", "Content-Type": "application/json" };

export async function resetEmulators() {
  await fetch(`${AUTH}/emulator/v1/projects/${PROJECT}/accounts`, { method: "DELETE" });
  await fetch(`${FS}/emulator/v1/projects/${PROJECT}/databases/(default)/documents`, { method: "DELETE" });
}
type Oob = { email: string; requestType: string; oobLink: string };
export async function oobCodes(email: string, type?: string): Promise<Oob[]> {
  const r = await (await fetch(`${AUTH}/emulator/v1/projects/${PROJECT}/oobCodes`)).json();
  return (r.oobCodes as Oob[]).filter((o) => o.email === email && (!type || o.requestType === type));
}
/** Opens the latest verification link server-side (what clicking it in the inbox does). */
export async function verifyEmail(email: string) {
  const codes = await oobCodes(email, "VERIFY_EMAIL");
  expect(codes.length, `verification email for ${email}`).toBeGreaterThan(0);
  const r = await fetch(codes[codes.length - 1].oobLink.replace("&continueUrl", "&x"));
  expect(r.ok).toBeTruthy();
}
export async function authUsers(): Promise<{ localId: string; email?: string; emailVerified?: boolean; providerUserInfo?: { providerId: string }[] }[]> {
  const r = await (await fetch(`${AUTH}/identitytoolkit.googleapis.com/v1/projects/${PROJECT}/accounts:query`, { method: "POST", headers: OWNER, body: JSON.stringify({ returnUserInfo: true }) })).json();
  return r.userInfo ?? [];
}
export async function setDisabled(localId: string, disabled: boolean) {
  const r = await fetch(`${AUTH}/identitytoolkit.googleapis.com/v1/projects/${PROJECT}/accounts:update`, { method: "POST", headers: OWNER, body: JSON.stringify({ localId, disableUser: disabled }) });
  expect(r.ok).toBeTruthy();
}
/** Admin (rules-bypassing) Firestore read for assertions. */
export async function fsGet(path: string): Promise<Record<string, unknown> | null> {
  const r = await fetch(`${FS}/v1/projects/${PROJECT}/databases/(default)/documents/${path}`, { headers: OWNER });
  if (r.status === 404) return null;
  return (await r.json()).fields ?? {};
}
export async function fsList(path: string): Promise<string[]> {
  const r = await (await fetch(`${FS}/v1/projects/${PROJECT}/databases/(default)/documents/${path}?pageSize=100`, { headers: OWNER })).json();
  return (r.documents ?? []).map((d: { name: string }) => d.name.split("/").pop());
}
export async function membersOf(uid: string): Promise<string[]> {
  const r = await (await fetch(`${FS}/v1/projects/${PROJECT}/databases/(default)/documents:runQuery`, { method: "POST", headers: OWNER,
    body: JSON.stringify({ structuredQuery: { from: [{ collectionId: "members", allDescendants: true }], where: { fieldFilter: { field: { fieldPath: "uid" }, op: "EQUAL", value: { stringValue: uid } } } } }) })).json();
  return r.filter((x: { document?: { name: string } }) => x.document).map((x: { document: { name: string } }) => x.document.name.split("/").slice(-3)[0]);
}

export const uniqueEmail = (tag: string) => `${tag}-${Date.now().toString(36)}${Math.random().toString(36).slice(2, 6)}@example.test`;
export const PASSWORD = "correct horse battery 9";

export async function signUpWithEmail(page: Page, email: string, password = PASSWORD) {
  await page.goto("/sign-up");
  await page.getByLabel("Email").fill(email);
  await page.getByLabel("Password", { exact: true }).fill(password);
  await page.getByLabel("Confirm password").fill(password);
  await page.getByTestId("auth-submit").click();
  await expect(page.getByRole("heading", { name: "Verify your email" })).toBeVisible();
}
export async function signIn(page: Page, email: string, password = PASSWORD) {
  await page.goto("/sign-in");
  await page.getByLabel("Email").fill(email);
  await page.getByLabel("Password", { exact: true }).fill(password);
  await page.getByTestId("auth-submit").click();
}
/** Full public path: sign up, verify, onboard. Returns the Auth uid. */
export async function newVerifiedUserWithWorkspace(page: Page, email: string, wsName: string): Promise<string> {
  await signUpWithEmail(page, email);
  await verifyEmail(email);
  await page.getByTestId("verified-recheck").click();
  await page.waitForURL("**/onboarding");
  await page.getByLabel("Workspace name").fill(wsName);
  await page.getByRole("button", { name: "Create workspace" }).click();
  await page.waitForURL(/\/app$/);
  await expect(page.getByTestId("crumb")).toContainText(wsName);
  const u = (await authUsers()).find((x) => x.email === email);
  return u!.localId;
}

/** Completes the Auth emulator's fake OAuth IdP pop-up with a new identity. */
export async function emulatorIdp(popup: Page, { email, name = "Test Person" }: { email: string | null; name?: string }) {
  await popup.waitForLoadState();
  await popup.getByText("Add new account").click();
  if (email !== null) await popup.locator("#email-input").fill(email);
  await popup.locator("#display-name-input").fill(name);
  await popup.locator("#sign-in").click();
}

/** A real emulator ID token for a password user (used to prove the rules deny cross-tenant REST reads). */
export async function idToken(email: string, password = PASSWORD): Promise<string> {
  const r = await (await fetch(`${AUTH}/identitytoolkit.googleapis.com/v1/accounts:signInWithPassword?key=demo-api-key`, { method: "POST",
    headers: { "Content-Type": "application/json" }, body: JSON.stringify({ email, password, returnSecureToken: true }) })).json();
  return r.idToken;
}
