# Enigma

Authenticated LLM chat + GPU/vLLM observability console for a self-hosted [Stokastisk](https://github.com/stokastisk-ai/stokastisk) (vLLM 0.25.1) runtime. **All inference runs on a user-launched Kaggle 2× T4 notebook.** Production runs entirely on the **Firebase Spark (no-cost) plan**: a static Next.js console on Firebase Hosting, Firebase Authentication, Cloud Firestore and Security Rules. There is no hosted Python server; the Kaggle connector talks to Firestore over outbound HTTPS with a dedicated, revocable runtime identity, so nothing on the GPU host is exposed.

```
apps/web            Next.js 16.4.6 / React 19.3.0 static export (output: 'export'), shadcn/ui, Recharts, Firebase JS SDK
firebase/           firestore.rules (production authorisation), firestore.indexes.json, Security Rules tests (Emulator Suite)
connector/          enigma_connector: GPU-host connector (stdlib urllib + nvidia-ml-py + prometheus_client); Firebase backend in firebase.py
apps/api            FastAPI (Python 3.13): LOCAL development / compatibility interface only (never deployed on Spark)
db/migrations       portable PostgreSQL schema used by the local FastAPI store and contract tests
scripts/            trusted local admin CLI, PostgreSQL -> Firestore migration, Kaggle notebook generator
docs/kaggle/        the seven canonical Kaggle notebooks (generated)
```

## Production (Firebase Spark)
Console: https://engima-60fb0.web.app — create an account with email, Google or GitHub; each account gets its own isolated workspace.
Production = Firebase Hosting (static) + Firebase Auth + Cloud Firestore/Security Rules; inference = your Kaggle notebook via the connector.
FastAPI is local-only (no hosted endpoint). Architecture: [docs/FIREBASE.md](docs/FIREBASE.md) · Deploy: [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md)

## Local development
```bash
python3.13 -m pip install -r apps/api/requirements-dev.txt nvidia-ml-py prometheus_client   # no venv/uv by policy
python3.13 -m pytest --ignore=tests/firebase_emulator           # API (local), connector, SQL, notebooks
npm ci --prefix firebase && npm ci --prefix apps/web             # restores node_modules (not kept in a cleaned checkout)
firebase emulators:exec --only auth,firestore --project demo-enigma \
  "npm --prefix firebase run test:rules && python3.13 -m pytest -q tests/firebase_emulator && npm --prefix apps/web run test:e2e"
# rules + connector + browser suite on the emulators (run `npm --prefix apps/web run build:e2e` first)
cd apps/web && npm ci && npm run typecheck && npm run lint && npm run test:unit && npx next build   # -> apps/web/out
```
Mock data is always labelled **Synthetic** in the UI. Real GPU data requires a live notebook in `docs/kaggle/diagnostics/`: 03 (Qwen) or 04, 06 and 07 (Gemma 3, multi-GPU). All install Stokastisk wheel build 7, the current recommended release; these notebook revisions have not been run on Kaggle, and the build 7 file itself has not run on a GPU (its runtime equivalent `7rc1` has). New users follow [Getting started](https://stokastisk-ai.github.io/getting-started/).

**GPU policy:** only your user-launched Kaggle 2× T4 runs inference. There is no cloud GPU and no hosted-model fallback; local tests never initialise a GPU (`tests/conftest.py` blocks it).

Docs: [FIREBASE](docs/FIREBASE.md) · [SECURITY](docs/SECURITY.md) · [DEPLOYMENT](docs/DEPLOYMENT.md) · [SDK_INTEGRATION](docs/SDK_INTEGRATION.md) · [DECISIONS](docs/DECISIONS.md) · [TEST_REPORT](docs/TEST_REPORT.md)
