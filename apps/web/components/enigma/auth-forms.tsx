"use client";
import Link from "next/link";
import { useRouter } from "next/navigation";
import { useCallback, useEffect, useState } from "react";
import {
  createUserWithEmailAndPassword, getRedirectResult, GithubAuthProvider, GoogleAuthProvider, linkWithCredential, linkWithPopup, onIdTokenChanged, reload,
  sendEmailVerification, sendPasswordResetEmail, signInWithEmailAndPassword, signInWithPopup, signInWithRedirect, signOut,
  type AuthError, type AuthProvider, type OAuthCredential, type User,
} from "firebase/auth";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { auth, firebaseConfigured } from "@/lib/firebase/client";
import { dropLive } from "@/lib/firebase/live";
import { authMessage, enabledProviders, MAX_PASSWORD, passwordProblem, PROVIDER_LABEL, type ProviderId } from "@/lib/auth/providers";

const RESEND_COOLDOWN_S = 60;
/** Fixed at build time and validated by next.config.ts (a production build fails if the list is missing or invalid). */
export const PROVIDERS = enabledProviders(process.env.NEXT_PUBLIC_FIREBASE_AUTH_PROVIDERS);
type OAuthId = Exclude<ProviderId, "password">;
const OAUTH: OAuthId[] = (["google.com", "github.com"] as const).filter((p) => PROVIDERS.includes(p));

function provider(id: OAuthId): AuthProvider {
  if (id === "google.com") { const p = new GoogleAuthProvider(); p.setCustomParameters({ prompt: "select_account" }); return p; }
  const p = new GithubAuthProvider(); p.addScope("user:email"); return p;   // primary email, even when it is private on the GitHub profile
}
/**
 * The pending OAuth credential from an account-exists error. credentialFromError() does NOT check which provider issued the tokens, so the
 * class must match the provider that was actually attempted (taken from the error itself, falling back to the button pressed).
 */
function credentialFrom(e: AuthError, attempted?: OAuthId): OAuthCredential | null {
  const pid = ((e.customData as { _tokenResponse?: { providerId?: string } } | undefined)?._tokenResponse?.providerId) ?? attempted;
  if (pid === "github.com") return GithubAuthProvider.credentialFromError(e);
  if (pid === "google.com") return GoogleAuthProvider.credentialFromError(e);
  return null;
}
const code = (x: unknown) => (x as { code?: string })?.code;
const verifyUrl = () => ({ url: `${location.origin}/sign-in?verified=1` });

/**
 * A credential waiting to be linked after the person proves control of the existing account (kept in memory only, never in storage).
 * Firebase Auth runs with "one account per email address", so a second provider for the same address must be LINKED, never a new user.
 */
let pendingLink: { credential: OAuthCredential; providerId: string; email: string | null } | null = null;

/** Public sign-in / self-service sign-up. Hiding a button is not access control: Firestore Security Rules decide what any account can reach. */
export function AuthForms({ mode = "sign-in" }: { mode?: "sign-in" | "sign-up" }) {
  const router = useRouter();
  const signUp = mode === "sign-up";
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [confirm, setConfirm] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [unverified, setUnverified] = useState<User | null>(null);
  const [linking, setLinking] = useState<string | null>(pendingLink ? pendingLink.providerId : null);
  const [cooldown, setCooldown] = useState(0);

  useEffect(() => {
    if (cooldown <= 0) return;
    const t = setTimeout(() => setCooldown((c) => c - 1), 1000);
    return () => clearTimeout(t);
  }, [cooldown]);

  const fail = useCallback(async (x: unknown, attempted?: OAuthId) => {
    const c = code(x);
    if (c === "auth/account-exists-with-different-credential") {
      const cred = credentialFrom(x as AuthError, attempted);
      if (cred) {
        pendingLink = { credential: cred, providerId: cred.providerId, email: ((x as AuthError).customData?.email as string | undefined) ?? null };
        setLinking(cred.providerId);
        if (pendingLink.email) setEmail(pendingLink.email);
      }
    }
    setError(authMessage(c));
  }, []);

  const finish = useCallback(async (u: User, opts: { justCreated?: boolean } = {}) => {
    if (!u.email) {                                  // e.g. a GitHub account without any verified email the app may read
      await signOut(auth()).catch(() => {}); setError(authMessage("auth/missing-email")); return;
    }
    if (pendingLink && !u.providerData.some((p) => p.providerId === pendingLink!.providerId)) {
      // the person just proved control of the existing account: attach the provider they tried first
      const label = PROVIDER_LABEL[pendingLink.providerId as ProviderId] ?? pendingLink.providerId;
      try { await linkWithCredential(u, pendingLink.credential); }
      catch (x) {
        // stay here so the person sees why; they are signed in and can retry from Account settings
        pendingLink = null; setLinking(null);
        setError(`${label} was not linked: ${authMessage(code(x))} You are signed in; you can link it later under Account.`);
        return;
      }
      pendingLink = null; setLinking(null);
    }
    if (!u.emailVerified) {
      setUnverified(u);
      if (opts.justCreated || u.providerData.every((p) => p.providerId !== "password")) {
        // new password accounts and OAuth accounts whose provider did not vouch for the address get one email automatically
        try { await sendEmailVerification(u, verifyUrl()); setCooldown(RESEND_COOLDOWN_S); } catch { /* the button below retries */ }
      }
      setNotice("We sent a verification link to your email address. Open it, then press “I have verified”. Check Spam and Promotions.");
      return;
    }
    router.replace("/app");
  }, [router]);

  // completes the redirect fallback (used when the browser blocks pop-ups)
  useEffect(() => {
    if (!firebaseConfigured) return;
    const verified = new URLSearchParams(location.search).get("verified") === "1";
    getRedirectResult(auth()).then((r) => {
      if (r) return finish(r.user);
      if (verified) setNotice("Email verified. Sign in to continue.");
    }).catch((x) => fail(x));
  }, [finish, fail]);

  async function submit(e: React.FormEvent) {
    e.preventDefault(); setError(null); setNotice(null);
    if (signUp) { const p = passwordProblem(password, confirm); if (p) { setError(p); return; } }
    setBusy(true);
    try {
      if (signUp) await finish((await createUserWithEmailAndPassword(auth(), email.trim(), password)).user, { justCreated: true });
      else await finish((await signInWithEmailAndPassword(auth(), email.trim(), password)).user);
    } catch (x) { await fail(x); } finally { setBusy(false); }
  }

  async function oauth(id: OAuthId) {
    setBusy(true); setError(null); setNotice(null);
    try { await finish((await signInWithPopup(auth(), provider(id))).user); }
    catch (x) {
      if (code(x) === "auth/popup-blocked") { setNotice("Pop-up blocked: continuing in this tab…"); await signInWithRedirect(auth(), provider(id)).catch((y) => fail(y, id)); return; }
      await fail(x, id);
    } finally { setBusy(false); }
  }

  async function reset() {
    if (!email.trim()) { setError("Enter your email address first."); return; }
    setBusy(true); setError(null);
    try { await sendPasswordResetEmail(auth(), email.trim(), { url: `${location.origin}/sign-in` }); } catch { /* same message either way: no account enumeration */ }
    setNotice("If an account exists for this address, a password-reset link is on its way. Check Spam and Promotions."); setBusy(false);
  }

  async function resend() {
    if (!unverified || cooldown > 0) return;
    setBusy(true); setError(null);
    try { await sendEmailVerification(unverified, verifyUrl()); setNotice("Verification email sent. Check Spam and Promotions."); setCooldown(RESEND_COOLDOWN_S); }
    catch (x) { setError(authMessage(code(x))); if (code(x) === "auth/too-many-requests") setCooldown(RESEND_COOLDOWN_S); }
    finally { setBusy(false); }
  }

  async function recheck() {
    if (!unverified) return;
    setBusy(true); setError(null);
    try { await reload(unverified); await unverified.getIdToken(true); if (unverified.emailVerified) router.replace("/app"); else setError("Still not verified. Open the link in the email first."); }
    catch (x) { setError(authMessage(code(x))); }
    finally { setBusy(false); }
  }

  if (!firebaseConfigured) return <main className="grid flex-1 place-items-center p-6"><p role="alert" className="text-sm text-warn">Firebase is not configured for this build.</p></main>;
  const passwordOn = PROVIDERS.includes("password");
  const title = unverified ? "Verify your email" : signUp ? "Create your Enigma account" : "Sign in to Enigma";

  return (
    <main className="grid flex-1 place-items-center p-6">
      <form onSubmit={submit} className="flex w-full max-w-sm flex-col gap-4 rounded-xl border bg-card p-6" data-testid="auth-form" aria-labelledby="auth-title" noValidate={false}>
        <div className="flex flex-col gap-1">
          <h1 id="auth-title" className="text-xl font-semibold">{title}</h1>
          <p className="text-xs text-muted-foreground" data-testid="auth-provider-label">
            {signUp ? "Free account · a private workspace for your own GPU runtimes" : "Firebase Authentication"}
          </p>
        </div>
        {linking && !unverified ? (
          <p className="rounded-md border border-warn/40 p-2 text-xs text-warn" data-testid="link-pending" role="status">
            Sign in with the method you used before. {PROVIDER_LABEL[linking as ProviderId] ?? linking} will then be linked to that account.
            <button type="button" className="ml-1 underline" onClick={() => { pendingLink = null; setLinking(null); setError(null); }}>Cancel linking</button>
          </p>
        ) : null}
        {!unverified && OAUTH.length ? (
          <div className="flex flex-col gap-2">
            {OAUTH.map((id) => (
              <Button key={id} type="button" variant="outline" disabled={busy} onClick={() => oauth(id)} data-testid={`oauth-${id.split(".")[0]}`}>
                Continue with {PROVIDER_LABEL[id]}
              </Button>
            ))}
            {passwordOn ? <div className="flex items-center gap-2 text-xs text-muted-foreground" aria-hidden><span className="h-px flex-1 bg-border" />or<span className="h-px flex-1 bg-border" /></div> : null}
          </div>
        ) : null}
        {!unverified && passwordOn ? (
          <>
            <div className="flex flex-col gap-1.5"><Label htmlFor="email">Email</Label><Input id="email" type="email" autoComplete="email" required value={email} onChange={(e) => setEmail(e.target.value)} /></div>
            <div className="flex flex-col gap-1.5">
              <Label htmlFor="password">Password</Label>
              <Input id="password" type="password" autoComplete={signUp ? "new-password" : "current-password"} required minLength={signUp ? 8 : undefined} maxLength={MAX_PASSWORD}
                aria-describedby={signUp ? "pw-hint" : undefined} value={password} onChange={(e) => setPassword(e.target.value)} />
              {signUp ? <p id="pw-hint" className="text-xs text-muted-foreground">At least 8 characters.</p> : null}
            </div>
            {signUp ? (
              <div className="flex flex-col gap-1.5"><Label htmlFor="confirm">Confirm password</Label><Input id="confirm" type="password" autoComplete="new-password" required maxLength={MAX_PASSWORD} value={confirm} onChange={(e) => setConfirm(e.target.value)} /></div>
            ) : null}
          </>
        ) : null}
        <div aria-live="polite">{notice ? <p className="text-sm text-muted-foreground" data-testid="auth-notice">{notice}</p> : null}</div>
        {error ? <p role="alert" className="text-sm text-destructive" data-testid="auth-error">{error}</p> : null}
        {!unverified ? (
          <>
            {passwordOn ? <Button type="submit" disabled={busy} data-testid="auth-submit">{busy ? "Please wait…" : signUp ? "Create account" : "Sign in"}</Button> : null}
            <div className="flex flex-col gap-1 text-center text-sm text-muted-foreground">
              {!signUp && passwordOn ? <button type="button" className="underline" onClick={reset} data-testid="reset-password">Forgot your password?</button> : null}
              {signUp
                ? <p>Already have an account? <Link className="underline" href="/sign-in">Sign in</Link></p>
                : <p>New to Enigma? <Link className="underline" href="/sign-up">Create an account</Link></p>}
            </div>
            {signUp ? <p className="text-xs text-muted-foreground">A new account gets its own empty workspace. It cannot see anyone else’s workspaces, runtimes or jobs.</p> : null}
          </>
        ) : (
          <div className="flex flex-col gap-2">
            <Button type="button" disabled={busy} onClick={recheck} data-testid="verified-recheck">I have verified</Button>
            <Button type="button" variant="outline" disabled={busy || cooldown > 0} onClick={resend} data-testid="resend-code">{cooldown > 0 ? `Send again in ${cooldown}s` : "Send verification email"}</Button>
            <button type="button" className="text-sm underline text-muted-foreground" onClick={async () => { await signOut(auth()); setUnverified(null); setNotice(null); }}>Use a different account</button>
          </div>
        )}
      </form>
    </main>
  );
}

/** Client-side session gate for the static console. UX only: the Security Rules are the access control. */
export function AuthGate({ children }: { children: React.ReactNode }) {
  const router = useRouter();
  const [state, setState] = useState<"loading" | "in" | "out">(firebaseConfigured ? "loading" : "out");
  useEffect(() => {
    if (!firebaseConfigured) return;
    // fires on sign-in, sign-out and every ID-token refresh; an expired/revoked session arrives here as `null`
    return onIdTokenChanged(auth(), (u) => {
      if (u && u.emailVerified && u.email) setState("in");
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

/** Lists the signed-in account's sign-in methods and links another OAuth provider. Linking needs a live session = proof of control. */
export function LinkedProviders() {
  const [user, setUser] = useState<User | null>(null);
  const [msg, setMsg] = useState<string | null>(null);
  const [err, setErr] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  useEffect(() => (firebaseConfigured ? onIdTokenChanged(auth(), setUser) : undefined), []);
  if (!user) return null;
  const linked = new Set(user.providerData.map((p) => p.providerId));
  async function link(id: OAuthId) {
    setBusy(true); setErr(null); setMsg(null);
    try { await linkWithPopup(user!, provider(id)); await reload(user!); setUser(auth().currentUser); setMsg(`${PROVIDER_LABEL[id]} linked.`); }
    catch (x) { setErr(authMessage(code(x))); }
    finally { setBusy(false); }
  }
  return (
    <div className="flex flex-col gap-3" data-testid="linked-providers">
      <ul className="flex flex-col gap-1 text-sm">
        {PROVIDERS.map((id) => (
          <li key={id} className="flex items-center gap-2">
            <span className="w-40">{PROVIDER_LABEL[id]}</span>
            {linked.has(id) ? <span className="text-xs text-muted-foreground">Linked</span>
              : id !== "password" ? <Button size="sm" variant="outline" disabled={busy} onClick={() => link(id)} data-testid={`link-${id.split(".")[0]}`}>Link</Button>
              : <span className="text-xs text-muted-foreground">Not set</span>}
          </li>
        ))}
      </ul>
      <div aria-live="polite">{msg ? <p className="text-sm text-muted-foreground">{msg}</p> : null}</div>
      {err ? <p role="alert" className="text-sm text-destructive">{err}</p> : null}
    </div>
  );
}
