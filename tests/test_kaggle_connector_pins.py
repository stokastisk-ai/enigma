"""What each Kaggle notebook runs (docs/kaggle/connector-pins.json).

A notebook fetches the connector at the commit it pins, never at HEAD. So the guarantee to keep for a published (``frozen``) notebook is that
its pin stays in history and still holds exactly the recorded files; the connector may move on. A ``current`` notebook has not been executed
and is meant to exercise today's code, so it must also equal the working tree: change the connector and you must re-pin it."""
from __future__ import annotations

import hashlib
import json
import re
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
PINS = json.loads((ROOT / "docs" / "kaggle" / "connector-pins.json").read_text())
FROZEN = {"4e2d3a06fe6464bf924859f06c94b9ee1681844d": 3, "2b94aff33a2746e3c4b3000c28c53ff7125b4928": 4}     # revision -> notebooks 01-03, 04-07


def git(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(ROOT), *args], capture_output=True)


def test_every_notebook_is_listed_with_the_revision_it_pins():
    books = {p.stem for p in (ROOT / "docs" / "kaggle" / "diagnostics").glob("*.ipynb")}
    assert books == set(PINS["notebooks"])
    for name, entry in PINS["notebooks"].items():
        nb = json.loads((ROOT / "docs" / "kaggle" / "diagnostics" / f"{name}.ipynb").read_text())
        found = set(re.findall(r'CONNECTOR_REV = "([0-9a-f]{40})"', "\n".join("".join(c["source"]) for c in nb["cells"])))
        assert found == {entry["connector_rev"]}, name
        assert entry["state"] in ("frozen", "current") and entry["connector_rev"] in PINS["revisions"], name


def test_the_historical_notebooks_keep_their_original_pins():
    frozen = [e["connector_rev"] for e in PINS["notebooks"].values() if e["state"] == "frozen"]
    assert all(frozen.count(rev) >= n for rev, n in FROZEN.items())


@pytest.mark.parametrize("name", sorted(PINS["notebooks"]))
def test_pinned_files_match_the_record(name):
    if git("rev-parse", "--is-shallow-repository").stdout.strip() != b"false":
        pytest.skip("needs a full git checkout (CI: fetch-depth 0)")
    entry = PINS["notebooks"][name]
    rev = entry["connector_rev"]
    assert git("merge-base", "--is-ancestor", rev, "HEAD").returncode == 0, f"pinned connector {rev[:12]} is not in this branch's history"
    for module, digest in PINS["revisions"][rev].items():
        blob = git("show", f"{rev}:connector/enigma_connector/{module}")
        assert blob.returncode == 0 and hashlib.sha256(blob.stdout).hexdigest() == digest, module
    if entry["state"] == "current":
        here = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in (ROOT / "connector" / "enigma_connector").glob("*.py")}
        assert here == PINS["revisions"][rev], "the connector changed: re-pin the current notebook"
