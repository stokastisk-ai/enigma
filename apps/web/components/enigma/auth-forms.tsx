"use client";
import Link from "next/link";
import { useRouter } from "next/navigation";
import { useEffect, useState } from "react";
import {
  GoogleAuthProvider, onIdTokenChanged, reload, sendEmailVerification, sendPasswordResetEmail, signInWithEmailAndPassword, signInWithPopup, signOut, type User,
} from "firebase/auth";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { auth, firebaseConfigured } from "@/lib/firebase/client";
import { dropLive } from "@/lib/firebase/live";

const RESEND_COOLDOWN_S = 60;
const GOOGLE_ENABLED = process.env.NEXT_PUBLIC_FIREBASE_GOOGLE_SIGNIN === "1";

/** Firebase Auth error -> message that does not reveal whether an account exists (no enumeration). */
function authMessage(code: string | undefined): string {
  switch (code) {
    case "auth/invalid-credential": case "auth/wrong-password": case "auth/user-not-found": case "auth/invalid-email":
      return "Email or password is incorrect.";
    case "auth/user-disabled": return "This account is disabled. Contact the Enigma administrator.";
    case "auth/too-many-requests": return "Too many attempts. Wait a few minutes or reset your password.";
    case "auth/network-request-failed": return "Could not reach Firebase. Check your connection and try again.";
    case "auth/popup-closed-by-user": case "auth/cancelled-popup-request": return "Sign-in was cancelled.";
    case "auth/quota-exceeded": return "The free daily email/sign-in quota is used up. Try again tomorrow.";
    default: return "Something went wrong. Please try again.";
  }
}

/**
 * Sign-in for the private beta. There is deliberately no self-service sign-up: access requires an administrator-approved profile and a
 * workspace membership, both enforced by Firestore Security Rules (hiding a button is not access control).
 */
export function AuthForms({ notice: initialNotice }: { mode?: "sign-in" | "sign-up"; notice?: string }) {
  const router = useRouter();
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(initialNotice ?? null);
  const [unverified, setUnverified] = useState<User | null>(null);
  const [cooldown, setCooldown] = useState(0);

  useEffect(() => {
    if (cooldown <= 0) return;
    const t = setTimeout(() => setCooldown((c) => c - 1), 1000);
    return () => clearTimeout(t);
  }, [cooldown]);

  async function done(u: User) {
    if (!u.emailVerified) { setUnverified(u); setNotice("Your email address is not verified yet. Use the link we email you, then press “I have verified”."); return; }
    router.replace("/app");
  }

  async function submit(e: React.FormEvent) {
    e.preventDefault(); setBusy(true); setError(null); setNotice(null);
    try { await done((await signInWithEmailAndPassword(auth(), email.trim(), password)).user); }
    catch (x) { setError(authMessage((x as { code?: string }).code)); }
    finally { setBusy(false); }
  }

  async function google() {
    setBusy(true); setError(null);
    try { await done((await signInWithPopup(auth(), new GoogleAuthProvider())).user); }
    catch (x) { setError(authMessage((x as { code?: string }).code)); }
    finally { setBusy(false); }
  }

  async function reset() {
    if (!email.trim()) { setError("Enter your email address first."); return; }
    setBusy(true); setError(null);
    try { await sendPasswordResetEmail(auth(), email.trim()); } catch { /* same message either way: no account enumeration */ }
    setNotice("If an account exists for this address, a password-reset link is on its way. Check Spam and Promotions."); setBusy(false);
  }

  async function resend() {
    if (!unverified || cooldown > 0) return;
    setBusy(true); setError(null);
    try { await sendEmailVerification(unverified); setNotice("Verification email sent. Check Spam and Promotions."); setCooldown(RESEND_COOLDOWN_S); }
    catch (x) { setError(authMessage((x as { code?: string }).code)); if ((x as { code?: string }).code === "auth/too-many-requests") setCooldown(RESEND_COOLDOWN_S); }
    finally { setBusy(false); }
  }

  async function recheck() {
    if (!unverified) return;
    setBusy(true);
    try { await reload(unverified); await unverified.getIdToken(true); if (unverified.emailVerified) router.replace("/app"); else setError("Still not verified. Open the link in the email first."); }
    finally { setBusy(false); }
  }

  if (!firebaseConfigured) return <main className="grid flex-1 place-items-center p-6"><p role="alert" className="text-sm text-warn">Firebase is not configured for this build.</p></main>;

  return (
    <main className="grid flex-1 place-items-center p-6">
      <form onSubmit={submit} className="flex w-full max-w-sm flex-col gap-4 rounded-xl border bg-card p-6" data-testid="auth-form">
        <div className="flex flex-col gap-1">
          <h1 className="text-xl font-semibold">{unverified ? "Verify your email" : "Sign in to Enigma"}</h1>
          <p className="text-xs text-muted-foreground" data-testid="auth-provider-label">Private beta · Firebase Authentication</p>
        </div>
        {!unverified ? (
          <>
            <div className="flex flex-col gap-1.5"><Label htmlFor="email">Email</Label><Input id="email" type="email" autoComplete="email" required value={email} onChange={(e) => setEmail(e.target.value)} /></div>
            <div className="flex flex-col gap-1.5"><Label htmlFor="password">Password</Label><Input id="password" type="password" autoComplete="current-password" required maxLength={128} value={password} onChange={(e) => setPassword(e.target.value)} /></div>
          </>
        ) : null}
        <div aria-live="polite">{notice ? <p className="text-sm text-muted-foreground" data-testid="auth-notice">{notice}</p> : null}</div>
        {error ? <p role="alert" className="text-sm text-destructive">{error}</p> : null}
        {!unverified ? (
          <>
            <Button type="submit" disabled={busy}>{busy ? "Please wait…" : "Sign in"}</Button>
            {GOOGLE_ENABLED ? <Button type="button" variant="outline" disabled={busy} onClick={google}>Continue with Google</Button> : null}
            <div className="flex flex-col gap-1 text-center text-sm text-muted-foreground">
              <button type="button" className="underline" onClick={reset} data-testid="reset-password">Forgot your password?</button>
              <p>No account? <Link className="underline" href="/sign-up">Request access</Link></p>
            </div>
          </>
        ) : (
          <div className="flex flex-col gap-2">
            <Button type="button" disabled={busy} onClick={recheck}>I have verified</Button>
            <Button type="button" variant="outline" disabled={busy || cooldown > 0} onClick={resend} data-testid="resend-code">{cooldown > 0 ? `Send again in ${cooldown}s` : "Send verification email"}</Button>
            <button type="button" className="text-sm underline text-muted-foreground" onClick={async () => { await signOut(auth()); setUnverified(null); setNotice(null); }}>Use a different account</button>
          </div>
        )}
      </form>
    </main>
  );
}

export function RequestAccess() {
  return (
    <main className="grid flex-1 place-items-center p-6">
      <div className="flex w-full max-w-sm flex-col gap-3 rounded-xl border bg-card p-6">
        <h1 className="text-xl font-semibold">Enigma is in private beta</h1>
        <p className="text-sm text-muted-foreground">Accounts are created by the Enigma administrator. If you were invited, sign in with the email you were given and use “Forgot your password?” to set a password.</p>
        <Button render={<Link href="/sign-in" />}>Back to sign in</Button>
      </div>
    </main>
  );
}

/** Client-side session gate for the static console. UX only: the Security Rules are the access control. */
export function AuthGate({ children }: { children: React.ReactNode }) {
  const router = useRouter();
  const [state, setState] = useState<"loading" | "in" | "out">(firebaseConfigured ? "loading" : "out");
  useEffect(() => {
    if (!firebaseConfigured) return;
    return onIdTokenChanged(auth(), (u) => {
      if (u && u.emailVerified) setState("in");
      else { setState("out"); dropLive(); router.replace("/sign-in"); }
    });
  }, [router]);
  if (state !== "in") return <div className="grid flex-1 place-items-center p-6 text-sm text-muted-foreground" role="status">{state === "loading" ? "Checking your session…" : "Redirecting to sign in…"}</div>;
  return <>{children}</>;
}

export function AuthSignOut() {
  const router = useRouter();
  return (
    <div className="px-2">
      <Button variant="ghost" size="sm" data-testid="sign-out" onClick={async () => { dropLive(); await signOut(auth()).catch(() => {}); router.replace("/"); }}>Sign out</Button>
    </div>
  );
}
