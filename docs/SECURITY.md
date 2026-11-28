# Security model (Firebase Spark)

* **Authorisation lives in `firebase/firestore.rules`.** Deny by default; every allowed write is an explicit transition. Authentication alone grants
  nothing: a user needs a verified email, an admin-approved `/users/{uid}` (`betaApproved`, not `disabled`) and a workspace membership with a role.
  Clients can never create or change memberships (except the owner row inside their own onboarding batch), approvals, or runtime identities of
  other workspaces. Rules are not query filters: every client query is constrained so the rules can prove it.
* **Runtime identities**: each Kaggle runtime signs in as its own Firebase Auth user, bound by `/runtimeIdentities/{uid}` to exactly one
  workspace/project/runtime, mock-or-real, with an expiry. `revoked` is checked on every request (immediate revocation). A runtime cannot read chat
  history, other jobs, other runtimes or other workspaces. No service-account key, Admin SDK credential or owner token is ever placed in Kaggle.
* **Job integrity**: atomic submit (idempotency = document id), fenced leases (`attempt`), gap-free immutable event batches, hash-verified final
  message, immutable terminal states. Tested in `firebase/tests/rules.test.mjs` and `tests/firebase_emulator/`.
* **Admin path**: `scripts/firebase_admin*.py` use the owner's `firebase login` (IAM) and bypass rules by design; they run only on the owner's
  workstation. No credentials are stored in the repository or in client-readable documents.
* **Web config is public** (it is in the JS bundle); it is not a credential. No secret is ever placed in a `NEXT_PUBLIC_` variable.
* **Open sign-up**: Firebase email/password lets anyone create an Auth account; such accounts have no access (no approved profile, no membership).
* **Legacy PostgreSQL** had no RLS policies (authorisation was in FastAPI + SQL functions); that model is retired.
