# Decisions

1. **Canonical shadcn/ui only; no shadcn.io components.** shadcn.io is a separate, subscription-licensed Pro product whose terms forbid republishing its components; the charter forbids unlicensed components. Chat bubble, scroller and prompt input are original code on MIT shadcn primitives (`@base-ui/react`, style `base-nova`). The `cn` npm package (MIT, `github.com/shadcn-ui/cn`) is the CLI's own class-merge helper.
2. **One chart engine**: Recharts through shadcn `ChartContainer`. Series colours = dataviz categorical slots 1-3, validated light+dark for all-pairs CVD separation; aqua-on-light below 3:1 is covered by legends, tooltips and per-chart data tables.
3. **(superseded 2026-11-29)** FastAPI + PostgreSQL SQL functions owned domain logic. On Firebase Spark there is no server: the same invariants are enforced by Firestore Security Rules + atomic commits (see FIREBASE.md); FastAPI remains a local compatibility interface.
4. **Own workspace documents, not a provider's organisation feature** (billing-independent onboarding).
5. **Event batches are the source of truth; listeners are an accelerator.** Reading after `after_seq` is always correct.
6. **Chunks, not tokens** are reported from streaming (honesty over a guess).
7. **Retry resubmits the prompt** (adds a duplicate user turn). A server-side retry that reuses the turn is future work.
8. **Static export** (`output: 'export'`): every route is prerendered; auth runs in the browser with the Firebase JS SDK.
9. **`shadcn` CLI is a devDependency** (its minimatch advisory chain is build-time tooling); production deps audit clean.
10. **Grafana (AGPL-3.0-only) is inspiration only**: left nav, global time range, per-panel error/empty states, table-view drill-down. No code copied.
11. FastAPI dev auth exists solely for local tests and is refused in production settings.

12. **Firebase Spark only (2026-11-29).** Hosting + Auth + Firestore + Rules; no Blaze, no Functions/App Hosting/Cloud Run/Storage/RTDB. Supersedes every earlier hosting target; no other cloud provider is used.
13. **Runtime identity = a Firebase Auth user bound by a rules-guarded document**, created by a workspace admin's browser through a secondary app instance; revocation is a document flag checked on every request.
14. **Legacy user ids kept**: the three pre-Firebase accounts kept their user ids; their password hashes were imported once as STANDARD_SCRYPT (N=16384, r=16, p=1, dkLen=64). The one-off import tooling has been removed.
15. **Public self-service sign-up (2026-11-29)** with fixed per-account limits enforced by the Security Rules; privileged administration stays in the local CLI.
