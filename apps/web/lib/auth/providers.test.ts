import { test } from "node:test";
import assert from "node:assert/strict";
import { authMessage, enabledProviders, parseProviders, passwordProblem } from "./providers.ts";

test("provider list is validated strictly at build time", () => {
  assert.deepEqual(parseProviders("password,google.com,github.com"), ["password", "google.com", "github.com"]);
  assert.deepEqual(parseProviders(" password , github.com "), ["password", "github.com"]);
  assert.throws(() => parseProviders(undefined), /not set/);
  assert.throws(() => parseProviders(""), /not set/);
  assert.throws(() => parseProviders("password,phone"), /unsupported/);
  assert.throws(() => parseProviders("password,password"), /twice/);
  assert.deepEqual(enabledProviders("bogus"), []);
});

test("auth errors never reveal whether an account exists", () => {
  const generic = authMessage("auth/user-not-found");
  assert.equal(authMessage("auth/wrong-password"), generic);
  assert.equal(authMessage("auth/invalid-credential"), generic);
  assert.equal(authMessage("auth/invalid-email"), generic);
  assert.doesNotMatch(authMessage("auth/email-already-in-use"), /already (exists|registered|in use)/i);
  for (const c of ["auth/popup-blocked", "auth/unauthorized-domain", "auth/operation-not-allowed", "auth/user-disabled", "auth/quota-exceeded",
    "auth/network-request-failed", "auth/account-exists-with-different-credential", "auth/user-token-expired", "auth/missing-email"])
    assert.notEqual(authMessage(c), authMessage("auth/some-unknown"), c);
});

test("password rules", () => {
  assert.equal(passwordProblem("short"), "Use at least 8 characters.");
  assert.equal(passwordProblem("x".repeat(129))?.includes("at most"), true);
  assert.equal(passwordProblem("longenough", "different"), "The passwords do not match.");
  assert.equal(passwordProblem("longenough", "longenough"), null);
});
