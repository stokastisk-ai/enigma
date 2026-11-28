/**
 * Public self-service onboarding (pure logic; the Firestore writes live in lib/firebase/router.ts). The Security Rules accept exactly this
 * profile shape from a verified human for its own uid; every limit below is immutable to the user and raised only by the admin CLI.
 */
export const SELF_SERVICE_LIMITS = { maxWorkspaces: 1, maxRuntimes: 3, maxJobsPerDay: 100 } as const;

export function selfProfile(email: string, displayName: string | null, createdAt: unknown) {
  return {
    email, displayName: displayName ? displayName.slice(0, 100) : null, betaApproved: true, disabled: false, selfService: true,
    ownedWorkspaces: 0, maxWorkspaces: SELF_SERVICE_LIMITS.maxWorkspaces, runtimesCreated: 0, maxRuntimes: SELF_SERVICE_LIMITS.maxRuntimes,
    lastJobAt: null, jobDay: 0, jobsToday: 0, maxJobsPerDay: SELF_SERVICE_LIMITS.maxJobsPerDay, createdAt,
  };
}

export type Profile = { disabled?: boolean; betaApproved?: boolean; ownedWorkspaces?: number; maxWorkspaces?: number; lastWorkspaceId?: string | null };
export type Decision =
  | { kind: "create_profile" }
  | { kind: "disabled" }
  | { kind: "inactive" }
  | { kind: "existing_workspace"; workspaceId: string }
  | { kind: "limit_reached" }
  | { kind: "create_workspace" };

/** What onboarding should do next. Idempotent: re-running after success returns the workspace that already exists. */
export function onboardingDecision(profile: Profile | null, memberWorkspaceIds: string[]): Decision {
  if (!profile) return { kind: "create_profile" };
  if (profile.disabled === true) return { kind: "disabled" };
  if (profile.betaApproved !== true) return { kind: "inactive" };
  if (memberWorkspaceIds.length) return { kind: "existing_workspace", workspaceId: memberWorkspaceIds[0] };
  if ((profile.ownedWorkspaces ?? 0) >= (profile.maxWorkspaces ?? 5)) {
    return profile.lastWorkspaceId ? { kind: "existing_workspace", workspaceId: profile.lastWorkspaceId } : { kind: "limit_reached" };
  }
  return { kind: "create_workspace" };
}

/** UTC day number, matching math.floor(request.time.toMillis() / 86400000) in the rules. */
export const dayNo = (ms = Date.now()) => Math.floor(ms / 86400000);

/** Next value of the per-day job counter, or null when today's cap is reached (the rules enforce the same arithmetic). */
export function nextJobCount(p: { jobDay?: number; jobsToday?: number; maxJobsPerDay?: number }, now = Date.now()): { jobDay: number; jobsToday: number } | null {
  const today = dayNo(now);
  const n = (p.jobDay ?? 0) === today ? (p.jobsToday ?? 0) + 1 : 1;
  return n > (p.maxJobsPerDay ?? 100) ? null : { jobDay: today, jobsToday: n };
}

/** Workspace slug accepted by the rules: ^[a-z0-9][a-z0-9-]{1,38}$ */
export function slugFor(name: string, rand: string): string {
  const base = name.toLowerCase().replace(/[^a-z0-9]+/g, "-").replace(/^-+|-+$/g, "").slice(0, 30) || "ws";
  return `${base}-${rand.replace(/[^a-z0-9]/g, "").slice(0, 6)}`.replace(/^-/, "w");
}
