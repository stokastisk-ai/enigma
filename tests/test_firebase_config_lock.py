"""Drift guards (CI): Firebase config copies vs firebase/config-lock.json (authoritative source: stokastisk-ai/firebase), project identity, and the
connector revision pinned in the generated Kaggle notebooks."""
from __future__ import annotations

import hashlib
import json
import re
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
LOCK = json.loads((ROOT / "firebase" / "config-lock.json").read_text())


def test_rules_and_indexes_match_the_lock_from_the_firebase_repository():
    assert LOCK["source"] == "stokastisk-ai/firebase" and LOCK["firebase_project"] == "engima-60fb0" and LOCK["database"] == "(default)"
    for name, digest in LOCK["files"].items():
        assert hashlib.sha256((ROOT / "firebase" / name).read_bytes()).hexdigest() == digest, f"{name} drifted: change it in stokastisk-ai/firebase and sync"


def test_project_identity_is_engima_60fb0_everywhere():
    assert json.loads((ROOT / ".firebaserc").read_text())["projects"] == {"default": "engima-60fb0"}
    fb = json.loads((ROOT / "firebase.json").read_text())
    assert fb["firestore"]["database"] == "(default)" and fb["hosting"]["site"] == "engima-60fb0"
    assert "engima-60fb0" in (ROOT / "scripts" / "kaggle_cells" / "nb03_firebase.py").read_text()


def _git(*a):
    return subprocess.run(["git", "-C", str(ROOT), *a], capture_output=True, text=True)


def test_notebooks_pin_a_reachable_connector_revision_with_the_live_connector():
    if _git("rev-parse", "--is-shallow-repository").stdout.strip() != "false":
        pytest.skip("needs a full git checkout (CI: fetch-depth 0)")
    nb = (ROOT / "docs" / "kaggle" / "diagnostics" / "03_enigma_stokastisk_build5_firebase_integration.ipynb").read_text()
    rev = re.search(r'CONNECTOR_REV = \\"([0-9a-f]{40})\\"', nb).group(1)
    assert _git("merge-base", "--is-ancestor", rev, "HEAD").returncode == 0, f"pinned connector {rev[:12]} is not in this branch's history"
    for path in ("connector/enigma_connector/live.py", "connector/enigma_connector/firebase.py"):
        assert _git("cat-file", "-e", f"{rev}:{path}").returncode == 0, f"pinned connector {rev[:12]} lacks {path} that notebook 03 uses"
    fb = _git("show", f"{rev}:connector/enigma_connector/firebase.py").stdout
    assert "def scope_problems" in fb and "def verify_completion" in fb
    assert "def start_verified" in _git("show", f"{rev}:connector/enigma_connector/live.py").stdout
