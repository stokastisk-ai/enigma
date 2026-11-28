import { test } from "node:test";
import assert from "node:assert/strict";
import { dayNo, nextJobCount, onboardingDecision, selfProfile, slugFor } from "./onboarding.ts";

test("self profile matches the rules' fixed self-service shape", () => {
  const p = selfProfile("a@b.c", "x".repeat(300), "TS");
  assert.deepEqual(Object.keys(p).sort(), ["betaApproved", "createdAt", "disabled", "displayName", "email", "jobDay", "jobsToday", "lastJobAt", "maxJobsPerDay",
    "maxRuntimes", "maxWorkspaces", "ownedWorkspaces", "runtimesCreated", "selfService"].sort());
  assert.equal(p.displayName?.length, 100);
  assert.equal(p.maxWorkspaces, 1); assert.equal(p.maxRuntimes, 3); assert.equal(p.maxJobsPerDay, 100);
  assert.equal(p.selfService, true); assert.equal(p.disabled, false);
  assert.equal("platformAdmin" in p, false);
});

test("onboarding is idempotent and has explicit error states", () => {
  assert.deepEqual(onboardingDecision(null, []), { kind: "create_profile" });
  assert.deepEqual(onboardingDecision({ disabled: true, betaApproved: true }, ["w"]), { kind: "disabled" });
  assert.deepEqual(onboardingDecision({ betaApproved: false }, []), { kind: "inactive" });
  assert.deepEqual(onboardingDecision({ betaApproved: true, ownedWorkspaces: 0, maxWorkspaces: 1 }, []), { kind: "create_workspace" });
  assert.deepEqual(onboardingDecision({ betaApproved: true, ownedWorkspaces: 1, maxWorkspaces: 1 }, ["w1"]), { kind: "existing_workspace", workspaceId: "w1" });
  assert.deepEqual(onboardingDecision({ betaApproved: true, ownedWorkspaces: 1, maxWorkspaces: 1, lastWorkspaceId: "w1" }, []), { kind: "existing_workspace", workspaceId: "w1" });
  assert.deepEqual(onboardingDecision({ betaApproved: true, ownedWorkspaces: 1, maxWorkspaces: 1 }, []), { kind: "limit_reached" });
});

test("daily job counter mirrors the rules", () => {
  const now = Date.UTC(2026, 10, 29, 12);
  assert.deepEqual(nextJobCount({}, now), { jobDay: dayNo(now), jobsToday: 1 });
  assert.deepEqual(nextJobCount({ jobDay: dayNo(now), jobsToday: 7 }, now), { jobDay: dayNo(now), jobsToday: 8 });
  assert.deepEqual(nextJobCount({ jobDay: dayNo(now) - 1, jobsToday: 100 }, now), { jobDay: dayNo(now), jobsToday: 1 });
  assert.equal(nextJobCount({ jobDay: dayNo(now), jobsToday: 100, maxJobsPerDay: 100 }, now), null);
});

test("slugs satisfy the rules' pattern", () => {
  for (const n of ["My GPU lab", "---", "Ünïcödé", "x".repeat(200), "9 lives"]) assert.match(slugFor(n, "a1b2c3"), /^[a-z0-9][a-z0-9-]{1,38}$/);
});
