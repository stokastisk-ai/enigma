# Security model (Firebase Spark)

* **Authorisation lives in `firebase/firestore.rules`.** Deny by default; every allowed write is an explicit transition. Authentication alone grants
  nothing: a user needs a verified email, an active `/users/{uid}` (`betaApproved` = active, not `disabled`) and a workspace membership with a role.
  Clients can never create or change memberships (except the owner row inside their own onboarding batch), limits, or runtime identities of
  other workspaces. Rules are not query filters: every client query is constrained so the rules can prove it.
* **Public sign-up** (email/password, Google, GitHub): a verified human (`sign_in_provider` ∈ password/google.com/github.com, not bound in
  `/runtimeIdentities`, not on the `runtimes.` mail domain) may create exactly one profile for its own uid with fixed limits and no privileged
  field (there is no platform-admin flag; platform administration is the local CLI). `create` cannot overwrite, so onboarding is idempotent;
  limits, `disabled`, `email` are immutable to the user. One self-service workspace; it cannot join, re-create or read an existing workspace.
* **Identity linking**: one account per email address. A provider for an address that already has an account is linked only after the person
  signs in with the existing method in the same browser session (or from *Account → Link*), so no duplicate identities and no takeover through an
  unverified address. Auth errors never say whether an address is registered (Firebase email-enumeration protection on; same message for unknown
  user / wrong password; identical password-reset response). Firebase's `createUserWithEmailAndPassword` still reports an existing address; the UI
  shows a neutral "could not create an account" message.
* **Abuse controls (Spark, no server)**: per-user job admission (≥ 2 s gap and ≤ `maxJobsPerDay`, default 100, per UTC day), 3 runtimes per
  self-service account, ≤ 64 events per batch / 5,000 per job / 512 max tokens, 1 workspace. Jobs can only target runtimes in a workspace the
  caller is a member of, so public accounts cannot use shared runtimes. Residual: conversation/audit documents are not rate-limited by rules —
  `disable-user` stops that person's own writes only; runtime identities they created keep writing until each is revoked
  (`revoke-runtime`). Telemetry, diagnostic and audit writes are not rate-limited either, and the Spark daily quota is project-wide.
* **Runtime identities**: each Kaggle runtime signs in as its own Firebase Auth user, bound by `/runtimeIdentities/{uid}` to exactly one
  workspace/project/runtime, mock-or-real, with an expiry. `revoked` is checked on every request (immediate revocation). A runtime cannot read chat
  history, other jobs, other runtimes or other workspaces. No service-account key, Admin SDK credential or owner token is ever placed in Kaggle.
* **Job integrity**: atomic submit (idempotency = document id), fenced leases (`attempt`), gap-free immutable event batches, final message whose
  sha256 must equal the hash the runtime declares, immutable terminal states. Tested in `firebase/tests/rules.test.mjs` and `tests/firebase_emulator/`.
* **Trusted-runtime boundary**: the runtime both produces the answer and declares its hash, so the hash check proves only that the stored message
  is the one the runtime committed — not that a model generated it. A runtime key holder is trusted to run the real model; every result is
  attributable to one revocable runtime identity.
* **Admin path**: `scripts/firebase_admin*.py` use the owner's `firebase login` (IAM) and bypass rules by design; they run only on the owner's
  workstation. No credentials are stored in the repository or in client-readable documents.
* **Web config is public** (it is in the JS bundle); it is not a credential. No secret is ever placed in a `NEXT_PUBLIC_` variable.
* **App Check** is not enforced (no supported attestation for the Python Kaggle connector; debug tokens are never shipped).
* **Legacy PostgreSQL** had no RLS policies (authorisation was in FastAPI + SQL functions); that model is retired.

## Data handling
Prompts, replies and streamed chunks are stored in Firestore (job requests, event batches, conversation messages). Workspace members can read
them; the project administrator can read and back them up. They are not end-to-end encrypted and nothing deletes them automatically.
