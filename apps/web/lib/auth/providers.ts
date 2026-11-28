/**
 * Sign-in provider configuration, fixed at build time by NEXT_PUBLIC_FIREBASE_AUTH_PROVIDERS (comma-separated Firebase provider ids).
 * Pure module (no Firebase import) so next.config.ts and the unit tests can validate it. A production build with a Firebase config but
 * a missing/invalid provider list fails instead of silently hiding a provider.
 */
export const KNOWN_PROVIDERS = ["password", "google.com", "github.com"] as const;
export type ProviderId = (typeof KNOWN_PROVIDERS)[number];

export function parseProviders(raw: string | undefined): ProviderId[] {
  if (raw === undefined || raw.trim() === "") throw new Error("NEXT_PUBLIC_FIREBASE_AUTH_PROVIDERS is not set (e.g. password,google.com,github.com)");
  const ids = raw.split(",").map((s) => s.trim()).filter(Boolean);
  const bad = ids.filter((i) => !(KNOWN_PROVIDERS as readonly string[]).includes(i));
  if (bad.length) throw new Error(`NEXT_PUBLIC_FIREBASE_AUTH_PROVIDERS has unsupported provider(s): ${bad.join(", ")}. Allowed: ${KNOWN_PROVIDERS.join(", ")}`);
  if (new Set(ids).size !== ids.length) throw new Error("NEXT_PUBLIC_FIREBASE_AUTH_PROVIDERS lists a provider twice");
  return ids as ProviderId[];
}

/** Lenient variant for the browser bundle: the build already validated the value, so never throw while rendering. */
export function enabledProviders(raw: string | undefined): ProviderId[] {
  try { return parseProviders(raw); } catch { return []; }
}

export const PROVIDER_LABEL: Record<ProviderId, string> = { password: "Email and password", "google.com": "Google", "github.com": "GitHub" };

/**
 * Firebase Auth error code -> user-facing message. Never says whether an account exists for an address (no account enumeration),
 * except where Firebase itself reveals it to the holder of the OAuth credential (account-exists-with-different-credential).
 */
export function authMessage(code: string | undefined): string {
  switch (code) {
    case "auth/invalid-credential": case "auth/wrong-password": case "auth/user-not-found": case "auth/invalid-email": case "auth/invalid-login-credentials":
      return "Email or password is incorrect.";
    case "auth/email-already-in-use":
      return "We could not create an account with these details. If you already have an Enigma account, sign in or reset your password.";
    case "auth/weak-password": return "Choose a stronger password (at least 8 characters).";
    case "auth/user-disabled": return "This account is disabled. Contact the Enigma administrator.";
    case "auth/too-many-requests": return "Too many attempts. Wait a few minutes or reset your password.";
    case "auth/network-request-failed": return "Could not reach Firebase. Check your connection and try again.";
    case "auth/popup-closed-by-user": case "auth/cancelled-popup-request": case "auth/user-cancelled": return "Sign-in was cancelled.";
    case "auth/popup-blocked": return "Your browser blocked the sign-in pop-up. Allow pop-ups for this site, or continue in this tab.";
    case "auth/unauthorized-domain": return "This site is not an authorised sign-in domain for Enigma. Open Enigma from its official address.";
    case "auth/operation-not-allowed": return "This sign-in method is not enabled for Enigma yet. Use another method.";
    case "auth/account-exists-with-different-credential":
      return "An Enigma account already uses this email address with a different sign-in method. Sign in with that method first to prove it is yours; we then link the new one.";
    case "auth/credential-already-in-use": return "That sign-in is already attached to a different Enigma account, so it cannot be linked here.";
    case "auth/provider-already-linked": return "That sign-in method is already linked to your account.";
    case "auth/requires-recent-login": return "For your security, sign in again and retry.";
    case "auth/user-token-expired": case "auth/invalid-user-token": return "Your session expired. Sign in again.";
    case "auth/quota-exceeded": return "Enigma's free daily sign-in/email quota is used up. Try again tomorrow.";
    case "auth/missing-email": return "Your provider did not share an email address. Make an email visible to the app (for GitHub: a verified primary email) and try again.";
    default: return "Something went wrong. Please try again.";
  }
}

export const MIN_PASSWORD = 8;
export const MAX_PASSWORD = 128;
export function passwordProblem(pw: string, confirm?: string): string | null {
  if (pw.length < MIN_PASSWORD) return `Use at least ${MIN_PASSWORD} characters.`;
  if (pw.length > MAX_PASSWORD) return `Use at most ${MAX_PASSWORD} characters.`;
  if (confirm !== undefined && pw !== confirm) return "The passwords do not match.";
  return null;
}
