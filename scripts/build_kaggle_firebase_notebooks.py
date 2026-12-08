#!/usr/bin/env python3
"""Generate the canonical Kaggle notebooks for Enigma on Firebase Spark (outputs never stored):

  01_enigma_kaggle_platform_firebase_diagnostics   CPU only: environment, bounded HTTPS reachability, runtime credential, authorised and
                                                   unauthorised Firestore access, durable diagnostic events. No Stokastisk, no CUDA, no LLM.
  02_stokastisk_build7_kaggle_t4_validation        GPU: independent Stokastisk build-7 validation (exact wheel, real inference). No Enigma traffic.
  03_enigma_stokastisk_build7_firebase_integration GPU: build-7 + the Enigma Firebase connector: production readiness (scope + index) before
                                                   the GPU, QUICK_SMOKE, a LIVE_PLAYGROUND background connector for real interactive prompts,
                                                   safe shutdown, per-layer acceptance (cells: scripts/kaggle_cells/nb03_firebase.py).
  04_enigma_stokastisk_build7_gemma3_1b_parallel_firebase
                                                   GPU: original google/gemma-3-1b-it in float32 on build 7: TP=1, TP=2 with PP=1, TP=1 with
                                                   PP=2 (per-worker proof, serving, benchmark), a gate for the combined mode, live Playground
                                                   for one mode, evidence ZIP (cells: scripts/kaggle_cells/nb04_gemma.py).

  05_stokastisk_build7_qwen25_regression_t4
                                                   GPU, standalone, unattended: Qwen2.5 end-to-end regression of wheel build 7.
  06_enigma_stokastisk_build7_tp1_live_health   GPU: per-layout steps (TP1, TP2, PP2): validation, Playground acceptance and independent live health.
  07_enigma_stokastisk_interactive_playground      GPU: per-layout steps (TP1, TP2, PP2): validation, then timed interactive serving (not an acceptance run).

    python3.13 scripts/build_kaggle_firebase_notebooks.py --rev <pin 01-03> --nb04-rev <pin 04> --followup-rev <pin 05-07>

Notebooks 01-03 and notebook 04 are pinned separately, so adding to the connector never changes the validated notebook 03.

The proven provider-independent cells (prelude, wheel verification + install, server start, real inference, build-7-safe shutdown, evidence
export) come verbatim from scripts/kaggle_cells/stokastisk_build7_cells.json. The only Kaggle Secret is ENIGMA_RUNTIME_TOKEN (efb1.*), issued
in the Enigma console for one runtime; no Google service account, Admin SDK key, owner OAuth token or legacy cloud credential is ever used.
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "docs" / "kaggle" / "diagnostics"
CELLS = json.loads((ROOT / "scripts" / "kaggle_cells" / "stokastisk_build7_cells.json").read_text())
CONNECTOR_FETCH = (ROOT / "scripts" / "kaggle_cells" / "connector_fetch.py").read_text().rstrip("\n")
EVIDENCE = (ROOT / "scripts" / "kaggle_cells" / "evidence.py").read_text().rstrip("\n")
_spec = importlib.util.spec_from_file_location("nb03_firebase", ROOT / "scripts" / "kaggle_cells" / "nb03_firebase.py")
NB03 = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(NB03)                                                      # notebook 03 cells (2026-12-01 live-connector redesign)
_spec4 = importlib.util.spec_from_file_location("nb04_gemma", ROOT / "scripts" / "kaggle_cells" / "nb04_gemma.py")
NB04 = importlib.util.module_from_spec(_spec4)
_spec4.loader.exec_module(NB04)
N1, N2, N3 = ("01_enigma_kaggle_platform_firebase_diagnostics", "02_stokastisk_build7_kaggle_t4_validation", "03_enigma_stokastisk_build7_firebase_integration")
N4 = "04_enigma_stokastisk_build7_gemma3_1b_parallel_firebase"
N5, N6, N7 = ("05_stokastisk_build7_qwen25_regression_t4", "06_enigma_stokastisk_build7_tp1_live_health", "07_enigma_stokastisk_interactive_playground")
NAMES = (N1, N2, N3, N4, N5, N6, N7)


def _cells(name: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / "kaggle_cells" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


NB05, NB06 = _cells("nb05_qwen"), _cells("nb06_live")
NB08 = _cells("nb08_latency")
N8 = "08_enigma_stokastisk_low_latency"


def md(text: str) -> dict:
    return {"cell_type": "markdown", "metadata": {}, "source": text.splitlines(keepends=True)}


def code(text: str) -> dict:
    return {"cell_type": "code", "metadata": {}, "execution_count": None, "outputs": [], "source": text.strip("\n").splitlines(keepends=True)}


def prelude(name: str, expect: str, mode: str, no_inputs: bool) -> str:
    s = CELLS["prelude"]
    # redaction + evidence export come from the maintained module, not from the frozen copy in the JSON
    a, b = s.index("# Evidence redaction (shared"), s.index("def _read(path):")
    s = s[:a] + EVIDENCE + "\n\n\n" + s[b:]
    old_export = 'path = f"/kaggle/working/enigma-diag-attempts/{NOTEBOOK}-{ATTEMPT}.zip"'
    assert s.count(old_export) == 1, "export path changed in the prelude"
    s = s.replace(old_export, 'path = f"/kaggle/working/{NOTEBOOK}-{ATTEMPT}-evidence.zip"      # download THIS file; no need to zip any directory')
    s = s.replace('NOTEBOOK = "02_stokastisk_build7_kaggle_t4_validation"', f'NOTEBOOK = "{name}"')
    s = s.replace('EXPECT = "gpu"', f'EXPECT = "{expect}"')
    s = s.replace("REQUIRE_NO_INPUTS = False", f"REQUIRE_NO_INPUTS = {no_inputs}")
    old = s[s.index("VALIDATION_MODE = "):s.index("    + (\"\" if RUNTIME_TRANSPORT == \"none\" else \"-via-\" + RUNTIME_TRANSPORT)   # in every MARK")]
    new = (f'VALIDATION_MODE = "{mode}"   # "standalone" = no Enigma traffic, no secret | "firebase" = runtime identity + Firestore diagnostics required\n'
           f'RUNTIME_TRANSPORT = "{"none" if mode == "standalone" else "firebase"}"\n'
           "# ------------------------------------------------------------------------------------------------------------\n"
           'assert VALIDATION_MODE in ("standalone", "firebase"), VALIDATION_MODE\n'
           'assert RUNTIME_TRANSPORT in ("none", "firebase"), RUNTIME_TRANSPORT\n'
           'EXPERIMENT = ("build7" if EXPECT == "gpu" else "no-sdk") + "-" + VALIDATION_MODE \\\n')
    s = s.replace(old, new)
    assert "oci" not in s.lower().replace("ociated", ""), "prelude mentions a retired provider"
    return s


TRANSPORT = r'''# C1. Enigma Firebase runtime credential + durable diagnostic transport (Firestore, Security Rules enforced). Standard library + the reviewed
# connector only. The ONE Kaggle Secret is ENIGMA_RUNTIME_TOKEN (efb1.*): it signs in a dedicated, revocable runtime identity that can only touch its
# own runtime. It is never printed, never stored in a file or os.environ, and never written to evidence (the redactor scrubs efb1.* as well).
import urllib.parse
__CONNECTOR_FETCH__

CONNECTOR_REV = "__REV__"                       # reviewed enigma commit; verified after checkout
FIREBASE_PROJECT = "engima-60fb0"


class DiagResult(dict):
    def __bool__(self):
        return bool(self.get("ok"))


def fetch_connector():
    """Exact reviewed connector revision from GitHub (no Enigma request), imported from exactly that checkout. Safe to call repeatedly."""
    try:
        repo = checkout_connector(CONNECTOR_REV)
        provenance = import_connector(repo, globals())
    except ConnectorFetchError as e:
        verdict("connector_fetch", "FAIL", redact(str(e))[:400], head=CONNECTOR_REV)
    verdict("connector_fetch", "PASS", "pinned commit and import path verified", head=CONNECTOR_REV, **provenance)
    return repo


def get_runtime_token():
    """(token or None, {code, message}). Reads Kaggle's secret service only; the value is format-checked, never echoed."""
    try:
        from kaggle_secrets import UserSecretsClient
        v = UserSecretsClient().get_secret("ENIGMA_RUNTIME_TOKEN")
    except Exception as e:                                   # noqa: BLE001 - classified, never re-raised with the value
        return None, {"code": "secret_unavailable", "message": f"Kaggle secret ENIGMA_RUNTIME_TOKEN not attached/readable ({type(e).__name__})"}
    v = (v or "").strip()
    if not v.startswith("efb1."):
        return None, {"code": "secret_wrong_type", "message": "ENIGMA_RUNTIME_TOKEN is not an Enigma Firebase runtime key (expected efb1.…); issue one in Runtimes"}
    from enigma_connector.firebase import parse_runtime_token
    try:
        c = parse_runtime_token(v)
    except ValueError as e:
        return None, {"code": "secret_malformed", "message": str(e)}
    if c["p"] != FIREBASE_PROJECT:
        return None, {"code": "secret_wrong_project", "message": "runtime key belongs to another Firebase project"}
    return v, {"code": "ok", "message": "format valid"}


_API, _SEQ = None, 0


def firebase_api():
    """Connector FirebaseApi for this runtime identity (Firestore REST with the runtime's own ID token: Security Rules apply)."""
    global _API
    if _API is None:
        fetch_connector()
        tok, res = get_runtime_token()
        if tok is None:
            verdict("runtime_token_preflight", "INCONCLUSIVE", f"{res['code']}: {res['message']}")
        from enigma_connector.config import Config
        from enigma_connector.firebase import FirebaseApi
        _API = FirebaseApi(Config.from_env({"ENIGMA_RUNTIME_TOKEN": tok, "ENIGMA_INSTANCE": f"kaggle-{ATTEMPT[-8:]}", "ENIGMA_MODE": "stokastisk"}))
        del tok
    return _API


def rmark(name, **fields):
    """Durable diagnostic marker in Firestore (workspaces/<ws>/diagnostics/<attempt>_<seq>), bracketed by local markers. standalone: local only."""
    global _SEQ
    if VALIDATION_MODE == "standalone":
        return DiagResult(ok=True, code="local_only")
    _SEQ += 1
    payload = json.loads(redact(json.dumps({k: v for k, v in fields.items()}, default=str)))
    ev = {"attempt": ATTEMPT, "seq": _SEQ, "nb": NOTEBOOK[:2], "marker": name[:80], "utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "payload": payload}
    try:
        r = firebase_api().diag({"events": [ev]})
        res = DiagResult(ok=r.get("accepted") == 1, code="acknowledged" if r.get("accepted") == 1 else "duplicate", seq=_SEQ)
    except Exception as e:                                   # noqa: BLE001 - network/rules failure is evidence, not a crash
        res = DiagResult(ok=False, code=type(e).__name__, detail=redact(str(e))[:200], seq=_SEQ)
    mark("remote_" + ("ack" if res else "fail"), marker=name, code=res["code"], seq=_SEQ)
    LAST_EVENT.clear(); LAST_EVENT.update(ev)
    return res


LAST_EVENT = {}


def resubmit_last():
    """Identical resubmission of the last event: must come back as a durable duplicate (idempotent, immutable)."""
    r = firebase_api().diag({"events": [dict(LAST_EVENT)]})
    return DiagResult(ok=r.get("duplicates") == 1 and r.get("accepted") == 0, code="duplicate" if r.get("duplicates") == 1 else "not_duplicate")


def rcheck(step, name, **fields):
    r = rmark(name, **fields)
    if not r:
        verdict(step, "INCONCLUSIVE", f"durable marker {name!r} not acknowledged by Firestore: {r.get('code')}")
    return r
'''

NB01_NET = r'''# 01b. Bounded HTTPS reachability (one HEAD/GET per host, 10 s timeout, no retries, no payload). Outbound only; nothing is exposed.
import urllib.request, ssl
TARGETS = {"firestore": "https://firestore.googleapis.com/", "identitytoolkit": "https://identitytoolkit.googleapis.com/", "securetoken": "https://securetoken.googleapis.com/",
           "hosting": "https://engima-60fb0.web.app/", "github": "https://github.com/", "huggingface": "https://huggingface.co/"}
net = {}
for k, url in TARGETS.items():
    t = time.monotonic()
    try:
        with urllib.request.urlopen(urllib.request.Request(url, method="GET"), timeout=10, context=ssl.create_default_context()) as r:
            net[k] = {"http": r.status, "s": round(time.monotonic() - t, 2)}
    except urllib.error.HTTPError as e:
        net[k] = {"http": e.code, "s": round(time.monotonic() - t, 2)}           # any HTTP answer proves TLS reachability
    except Exception as e:                                                        # noqa: BLE001
        net[k] = {"error": type(e).__name__, "s": round(time.monotonic() - t, 2)}
mark("https_reachability", **net)
bad = [k for k, v in net.items() if "error" in v]
verdict("https_reachability", "PASS" if not bad else "FAIL", f"unreachable: {bad}" if bad else "all endpoints reachable over TLS", results=net)
'''

NB01_AUTH = r'''# 01c. Runtime credential + authorised Firestore access (the identity reads ITS OWN binding and runtime; Security Rules apply).
require("https_reachability")
api = firebase_api()
tok_ok = True
verdict("runtime_token_preflight", "PASS", "ENIGMA_RUNTIME_TOKEN present, efb1 format, project engima-60fb0 (value never shown)")
try:
    who = api.whoami()
except Exception as e:                                                            # noqa: BLE001
    verdict("runtime_identity", "FAIL", f"sign-in / identity read rejected: {type(e).__name__} {redact(str(e))[:160]}")
mark("runtime_identity", runtime_id=who["runtime_id"][:8], is_mock=who["is_mock"], status=who["status"])
verdict("runtime_identity", "PASS" if not who["is_mock"] else "FAIL", f"bound to runtime {who['runtime_id'][:8]}…, real (not mock) key", backend=who.get("backend"))
'''

NB01_DENY = r'''# 01d. Unauthorised access must be REJECTED by the production rules (proves the key is narrowly scoped, not a privileged credential).
require("runtime_identity")
from enigma_connector.http import ApiError
s, ws = api.s, api.ws
probes = {"users_collection": "users/some-user", "foreign_workspace": "workspaces/not-my-workspace", "chat_history": f"workspaces/{ws}/conversations/x",
          "jobs_of_others": f"workspaces/{ws}/jobs/not-mine", "audit_log": f"workspaces/{ws}/audit/x", "identities_of_others": "runtimeIdentities/someone-else"}
out = {}
for k, p in probes.items():
    try:
        out[k] = "ALLOWED" if s.get(p) is not None else 404                        # 404 = nothing readable either
    except ApiError as e:
        out[k] = e.status
    except Exception as e:                                                        # noqa: BLE001
        out[k] = type(e).__name__
writes = {}
for k, p in {"self_unrevoke": f"runtimeIdentities/{s.uid}", "membership_escalation": f"workspaces/{ws}/members/{s.uid}"}.items():
    try:
        s.commit([s.write(p, {"revoked": False} if "runtimeIdentities" in p else {"uid": s.uid, "role": "owner"}, mask=False)])
        writes[k] = "ALLOWED"
    except ApiError as e:
        writes[k] = e.status
mark("unauthorised_access", reads=out, writes=writes)
leaks = [k for k, v in {**out, **writes}.items() if v not in (403, 404)]
verdict("unauthorised_rejected", "PASS" if not leaks else "FAIL", f"denied: {sorted(out) + sorted(writes)}" if not leaks else f"NOT denied: {leaks}")
'''

NB01_DIAG = r'''# 01e. Durable diagnostic events: first event, then an identical resubmission that must come back as a duplicate (immutable, idempotent).
require("runtime_identity", "unauthorised_rejected")
first = rmark("diag_first_event", stage="diag", note="notebook 01 firebase diagnostics")
dup = resubmit_last() if first else DiagResult(ok=False, code="skipped")
verdict("diag_endpoint", "PASS" if first and dup else "FAIL", f"first={first.get('code')} resubmission={dup.get('code')}")
'''

NB01_OVERALL = r'''# 01f. Overall (this session's verdicts only).
REQUIRED = ["https_reachability", "connector_fetch", "runtime_token_preflight", "runtime_identity", "unauthorised_rejected", "diag_endpoint"]
got = {s_: RESULTS.get(s_, {}).get("status", "NOT_RUN") for s_ in REQUIRED}
outcome = "PASS" if all(v == "PASS" for v in got.values()) else ("FAIL" if "FAIL" in got.values() else "INCONCLUSIVE")
rmark("overall", stage="overall", verdict=outcome)
mark("verdict", step="overall", status=outcome, steps=got)
print(json.dumps(got, indent=1), f"\nVERDICT overall: {outcome}", flush=True)
'''

def nb_01() -> list[dict]:
    return [
        md("# 01. Kaggle platform + Firebase diagnostics (CPU only)\nA troubleshooting control: **no Stokastisk, no CUDA, no LLM**. Accelerator = **None**, "
           "no attached inputs, Internet **on**. Kaggle Secret: `ENIGMA_RUNTIME_TOKEN` (a runtime key from Enigma → Runtimes; real, not mock). The key "
           "signs in a dedicated Firebase identity whose Security Rules allow ONLY its own runtime: this notebook proves both what it can do and what "
           "it is denied. Durable markers land in Firestore (`workspaces/<ws>/diagnostics`), readable by workspace admins.\n\n"
           "Run cells in order. Each verdict stops `Run all` on anything but PASS."),
        code(prelude(N1, "cpu", "firebase", True)),
        code(CELLS["gpu_helpers"]),
        code(TRANSPORT),
        md("## 01a. Reviewed connector revision (GitHub only)"),
        code("fetch_connector()"),
        md("## 01b. Bounded HTTPS reachability"),
        code(NB01_NET),
        md("## 01c. Runtime credential and authorised Firestore access"),
        code(NB01_AUTH),
        md("## 01d. Unauthorised access is rejected"),
        code(NB01_DENY),
        md("## 01e. Durable diagnostic events"),
        code(NB01_DIAG),
        md("## 01f. Overall verdict and evidence export"),
        code(NB01_OVERALL),
        code(CELLS["export"]),
    ]


def nb_02() -> list[dict]:
    return [
        md("# 02. Stokastisk build 7: Kaggle 2×T4 validation (standalone)\nIndependent of Enigma and Firebase: **no Enigma traffic, no secret**. "
           "Accelerator = **GPU T4 x2**, Internet on. Verifies the exact immutable wheel "
           "`stokastisk-0.1.0-7-cp313-cp313-linux_x86_64.whl` (38,057,907 bytes, SHA-256 `2c3b0af1…64f4`) before pip sees it, Python 3.13, "
           "torch 2.11.0+cu130, triton 3.6.0, TRITON_ATTN, then runs REAL inference with Qwen2.5-0.5B-Instruct and checks vLLM's own token counter. "
           "Kaggle's CUDA / PyTorch / Triton are never replaced; no conda, uv, venv, Docker."),
        code(prelude(N2, "gpu", "standalone", False)),
        code(CELLS["gpu_helpers"]),
        code(TRANSPORT),
        code('verdict("remote_ready", "PASS", "standalone: no network traffic to Enigma and no secret read; local evidence only")'),
        md("## 02a. Environment (Python 3.13, 2×T4, Kaggle's torch / triton / transformers)"),
        code(CELLS["environment"]),
        md("## 02b. Install the immutable build-7 wheel (size + SHA-256 verified first)"),
        code(CELLS["install_wheel"]),
        md("## 02c. Start the server (loopback `no_proxy` set first)"),
        code(CELLS["server_start"]),
        md("## 02d. Real local inference and native vLLM metrics"),
        code(CELLS["local_inference"]),
        md("## 02e. Build-7-safe shutdown"),
        code(CELLS["build7_safe_shutdown"]),
        md("## Evidence export (local, redacted)"),
        code(CELLS["export"]),
    ]


def nb_03() -> list[dict]:
    return [
        md(NB03.INTRO),
        code(prelude(N3, "gpu", "firebase", False)),
        code(CELLS["gpu_helpers"]),
        code(TRANSPORT),
        code(NB03.RECORD),
        md("## 03-1. Production readiness (before any GPU work)"),
        code(NB03.GATE),
        md("## 03-2. Environment"),
        code(CELLS["environment"].replace('require("remote_ready")', 'require("runtime_identity", "runtime_scope", "runtime_query", "diag_endpoint")')),
        md("## 03-3. Install the immutable build-7 wheel"),
        code(CELLS["install_wheel"]),
        md("## 03-4. Start the server"),
        code(CELLS["server_start"]),
        md("## 03-5. Real local inference"),
        code(CELLS["local_inference"]),
        md("## 03-6. Connector smoke test (QUICK_SMOKE by default; keep the Playground idle)"),
        code(NB03.STAGES),
        md("## 03-7. LIVE_PLAYGROUND: start the connector, then use the Enigma Playground"),
        code(NB03.LIVE),
        md("## 03-7b. Live status and acceptance window (re-run freely)"),
        code(NB03.LIVE_STATUS),
        md("## 03-8. Safe shutdown (connector first, then the vLLM server)"),
        code(NB03.SHUTDOWN),
        md("## 03-9. Acceptance and evidence export"),
        code(NB03.OVERALL),
        code(CELLS["export"]),
    ]


def _adapt(text: str, replacements: list[tuple[str, str]]) -> str:
    """Reuse a notebook-03 cell in notebook 04; every replacement must apply, so a change in notebook 03 cannot be silently half-adapted."""
    for old, new in replacements:
        assert old in text, f"notebook 03 cell changed: {old!r} not found"
        text = text.replace(old, new)
    assert not re.search(r"\b03-\d|notebook 03|nb03", text), "a notebook-03 reference survived the adaptation"
    return text


def nb_04() -> list[dict]:
    gate = _adapt(NB03.GATE, [("# 03-1.", "# 04-1."), ("notebook 03 needs", "notebook 04 needs"), ("nb03_begin", "nb04_begin")])
    status = _adapt(NB03.LIVE_STATUS, [("# 03-7b.", "# 04-13.")])
    live_status = ('if LIVE_MODE == "NONE":\n    print("LIVE_MODE = NONE: no Playground session")\nelse:\n'
                   + "".join("    " + line if line.strip() else line for line in status.strip("\n").splitlines(keepends=True)))
    environment = CELLS["environment"].replace('require("remote_ready")', 'require("runtime_identity", "runtime_scope", "runtime_query", "diag_endpoint")')
    install = _adapt(CELLS["install_wheel"], [("ACKNOWLEDGE_PYDANTIC_SETTINGS_DOWNGRADE = False      # set True deliberately: build 7 pins pydantic-settings==2.16.2; Kaggle ships 2.16.3 (2.16.3 is a security release)",
                                              "# ACKNOWLEDGE_PYDANTIC_SETTINGS_DOWNGRADE is set in 04-0")])
    return [
        md(NB04.INTRO),
        code(prelude(N4, "gpu", "firebase", False)),
        code(NB04.CONFIG),
        code(CELLS["gpu_helpers"]),
        code(TRANSPORT),
        code(NB03.RECORD),
        md("## 04-1. Firebase readiness (before any GPU work)"),
        code(gate),
        md("## 04-2. Environment and GPU topology"),
        code(environment),
        code(NB04.TOPOLOGY),
        md("## 04-3. Verify and install the immutable build-7 wheel"),
        code(install),
        md("## 04-3b. Confirm the installed SDK"),
        code(NB04.SDK),
        md("## 04-4. Gemma 3 1B IT: gated download, pinned revision, provenance"),
        code(NB04.MODEL),
        md("## 04-5. Architecture, precision and backend checks"),
        code(NB04.COMPAT),
        md("## 04-5b. Focused GPU kernel check"),
        code(NB04.KERNEL),
        md("## 04-6. Distributed preflight (NCCL)"),
        code(NB04.NCCL),
        code(NB04.NCCL_GATE),
        md("## 04-7. Mode procedure and the TP=1 baseline"),
        code(NB04.MODE_FUNCTIONS),
        code(NB04.RUN_TP1),
        md("## 04-8. TP=2, PP=1"),
        code(NB04.RUN_TP2),
        md("## 04-9. TP=1, PP=2 (experimental)"),
        code(NB04.RUN_PP2),
        md("## 04-10. TP=2 with PP=2: capability gate only"),
        code(NB04.COMBINED),
        md("## 04-11. Comparison of the modes measured in this session"),
        code(NB04.COMPARE),
        md("## 04-12. Live Playground: start one mode with the connector"),
        code(NB04.LIVE),
        md("## 04-13. Job acceptance window and status (re-run freely)"),
        code(live_status),
        md("## 04-14. Safe shutdown (connector first, then the server)"),
        code(NB04.SHUTDOWN),
        md("## 04-15. Verdict matrix and evidence ZIP (run even after a failure)"),
        code(NB04.OVERALL),
        md("## 04-16. Emergency export (independent; only if 04-15 could not run)"),
        code(NB04.EMERGENCY),
    ]


def nb_05() -> list[dict]:
    environment = CELLS["environment"]
    install = _adapt(CELLS["install_wheel"], [("ACKNOWLEDGE_PYDANTIC_SETTINGS_DOWNGRADE = False      # set True deliberately: build 7 pins pydantic-settings==2.16.2; Kaggle ships 2.16.3 (2.16.3 is a security release)",
                                              "# ACKNOWLEDGE_PYDANTIC_SETTINGS_DOWNGRADE is set in 05-0")])
    return [
        md(NB05.INTRO),
        code(prelude(N5, "gpu", "standalone", False)),
        code(NB05.CONFIG),
        code(CELLS["gpu_helpers"]),
        code(TRANSPORT),
        code(NB03.RECORD),
        code('fetch_connector()\nverdict("remote_ready", "PASS", "standalone: no network traffic to Enigma and no secret read")'),
        md("## 05-1. Environment and GPU topology"),
        code(environment),
        code(NB04.TOPOLOGY),
        md("## 05-2. Verify and install the immutable build-7 wheel"),
        code(install),
        md("## 05-3. Confirm the installed SDK"),
        code(NB04.SDK),
        md("## 05-4. Server helpers and NCCL preflight"),
        code(NB05.PREPARE),
        md("## 05-5. Step helpers"),
        code(NB05.STEP_HELPERS),
        md("## Step 1: TP=1, PP=1"),
        code(NB05.STEP_TP1),
        md("## Step 2: TP=2, PP=1"),
        code(NB05.STEP_TP2),
        md("## Step 3: TP=1, PP=2"),
        code(NB05.STEP_PP2),
        md("## Step 4: TP=2, PP=2 (capability gate)"),
        code(NB05.STEP_COMBINED),
        md("## 05-6. Verdict matrix and evidence ZIP (run even after a failure)"),
        code(NB05.OVERALL),
    ]


def _stepped_live(name: str, intro: str, config_extra: str) -> list[dict]:
    """Notebook 04's setup, validation and evidence cells, with one validate cell and one live cell per layout."""
    base = nb_04()
    src = lambda c: "".join(c["source"])                                                  # noqa: E731
    cut = next(i for i, c in enumerate(base) if src(c).startswith("## 04-7."))
    setup = base[:cut]
    setup[0] = md(intro)
    setup[1] = code(prelude(name, "gpu", "firebase", False))
    config = src(setup[2])
    head = "# 04-0. Configuration. The defaults are a finite automatic acceptance (Run All, no edits). Values are fixed for the whole attempt."
    assert head in config and "mark(\"config\"" in config
    config = config.replace(head, "# 04-0. Fixed policy of this notebook: no edits.").replace('mark("config"', config_extra + 'mark("config"')
    setup[2] = code(config)
    cells = setup + [md("## Procedures: validation (04-7a) and live serving (04-12)"), code(NB04.MODE_FUNCTIONS), code(NB06.LIVE_HELPERS)]
    for n, key, title in ((1, "TP1", "TP=1, PP=1"), (2, "TP2", "TP=2, PP=1"), (3, "PP2", "TP=1, PP=2")):
        cells += [md(f"## Step {n}: {title}"), code(NB06.validate_cell(n, key)), code(NB06.live_cell(n, key))]
    overall = NB04.OVERALL
    a, b = overall.index('MATRIX["live"] = '), overall.index("SUMMARY = {")
    overall = overall[:a] + 'MATRIX["live_by_mode"] = {k: globals().get("LIVE_BY_MODE", {}).get(k, {"overall": "NOT_TESTED"}) for k in ("TP1", "TP2", "PP2")}\n' + overall[b:]
    assert '_root.glob("04_*/*")' in NB04.EMERGENCY
    cells += [md("## Step 4: TP=2, PP=2 (capability gate)"), code(NB04.COMBINED.replace("notebook 04 does not run", "this notebook does not run")),
              md("## 04-11. Comparison of the layouts measured in this session"), code(NB04.COMPARE),
              md("## 04-14. Safety-net shutdown"), code(NB06.SHUTDOWN),
              md("## 04-15. Verdict matrix and evidence ZIP (run even after a failure)"), code(overall),
              md("## 04-16. Emergency export (independent; only if 04-15 could not run)"),
              code(NB04.EMERGENCY.replace('_root.glob("04_*/*")', f'_root.glob("{name[:3]}*/*")'))]
    return cells


def nb_06() -> list[dict]:
    return _stepped_live(N6, NB06.INTRO_06, NB06.CONFIG_EXTRA_06)


def nb_07() -> list[dict]:
    return _stepped_live(N7, NB06.INTRO_07, NB06.CONFIG_EXTRA_07)


def nb_08() -> list[dict]:
    # the downgrade acknowledgement comes from 08-0 (default False): remove the install cell's own assignment
    line = next(x for x in CELLS["install_wheel"].splitlines() if x.startswith("ACKNOWLEDGE_PYDANTIC_SETTINGS_DOWNGRADE = "))
    install = _adapt(CELLS["install_wheel"], [(line, "# ACKNOWLEDGE_PYDANTIC_SETTINGS_DOWNGRADE is set in 08-0")])
    environment = CELLS["environment"].replace('require("remote_ready")', 'require("runtime_identity", "runtime_scope", "runtime_query", "diag_endpoint")')
    return [
        md(NB08.INTRO),
        code(prelude(N8, "gpu", "firebase", False)),
        code(NB08.CONFIG),
        code(CELLS["gpu_helpers"]),
        code(TRANSPORT),
        code(NB03.RECORD),
        md("## 08-1. Connector provenance and runtime key (before any GPU work)"),
        code(NB03.GATE.replace("notebook 03", "notebook 08").replace("nb03", "nb08").replace("03-", "08-")),
        md("## 08-2. Environment"),
        code(environment),
        md("## 08-3. Install the immutable build-7 wheel"),
        code(install),
        code(NB08.HELPERS),
        md("## 08-4. The model alone"),
        code(NB08.DIRECT),
        md("## 08-5. Through Enigma (you send the prompts)"),
        code(NB08.SESSION),
        code(NB08.RUN_CONSERVATIVE),
        code(NB08.RUN_INTERACTIVE),
        md("## 08-6. Paired replay and results"),
        code(NB08.REPORT),
        md("## 08-7. Shutdown"),
        code(NB08.SHUTDOWN),
        md("## 08-8. Browser timings"),
        code(NB08.BROWSER),
        md("## 08-9. Evidence export"),
        code(NB08.EXPORT_PREFIX + CELLS["export"]),
    ]


def notebook(cells: list[dict]) -> dict:
    return {"cells": cells, "metadata": {"kernelspec": {"display_name": "Python 3", "language": "python", "name": "python3"},
                                         "language_info": {"name": "python"}}, "nbformat": 4, "nbformat_minor": 5}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--latency-rev", help="40-hex enigma commit pinned by notebook 08; builds ONLY notebook 08")
    ap.add_argument("--rev", help="40-hex enigma commit pinned by notebooks 01-03 (pushed to GitHub)")
    ap.add_argument("--nb04-rev", help="40-hex enigma commit pinned by notebook 04 (pushed to GitHub)")
    ap.add_argument("--followup-rev", help="40-hex enigma commit pinned by notebooks 05-07")
    a = ap.parse_args()
    needed = (a.latency_rev,) if a.latency_rev else (a.rev, a.nb04_rev, a.followup_rev)
    if not all(re.fullmatch(r"[0-9a-f]{40}", r or "") for r in needed):
        raise SystemExit("give --latency-rev, or all of --rev, --nb04-rev and --followup-rev, as full 40-hex commits")
    OUT.mkdir(parents=True, exist_ok=True)
    todo = ((N8, nb_08),) if a.latency_rev else ((N1, nb_01), (N2, nb_02), (N3, nb_03), (N4, nb_04), (N5, nb_05), (N6, nb_06), (N7, nb_07))
    for name, build in todo:
        rev = a.latency_rev if name == N8 else a.nb04_rev if name == N4 else a.followup_rev if name in (N5, N6, N7) else a.rev
        cells = build()
        for c in cells:
            if c["cell_type"] == "code":
                c["source"] = "".join(c["source"]).replace("__CONNECTOR_FETCH__", CONNECTOR_FETCH).replace("__REV__", rev).splitlines(keepends=True)
        (OUT / f"{name}.ipynb").write_text(json.dumps(notebook(cells), indent=1, ensure_ascii=False) + "\n")
        print("wrote", OUT / f"{name}.ipynb")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
