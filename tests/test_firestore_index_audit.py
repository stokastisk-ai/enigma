"""Static query -> composite-index coverage (scripts/audit_firestore_indexes.py). Runs in CI without credentials."""
from __future__ import annotations

import copy
import importlib.util
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("audit", ROOT / "scripts" / "audit_firestore_indexes.py")
audit = importlib.util.module_from_spec(_spec)
sys.modules["audit"] = audit                                        # dataclasses resolve their module through sys.modules
_spec.loader.exec_module(audit)
MANIFEST = json.loads((ROOT / "firebase" / "firestore.indexes.json").read_text())


def test_every_catalogued_query_is_covered_and_every_query_is_catalogued():
    assert audit.audit_static(MANIFEST) == []


def test_the_2026_11_30_regression_is_detected():
    old = copy.deepcopy(MANIFEST)
    old["indexes"] = [i for i in old["indexes"] if not (i["collectionGroup"] == "telemetry" and i["fields"][1] == {"fieldPath": "lastAt", "order": "DESCENDING"})]
    problems = audit.audit_static(old)
    assert len(problems) == 1 and problems[0].startswith("telemetry_window")


def test_limit_to_last_reverses_every_direction():
    q = audit.Q("x", "f", "a", "c", eq=("p",), ineq="t", order=(("t", "ASCENDING"),), limit_to_last=True)
    assert q.required() == (("p",), (("t", "DESCENDING"),))
    assert audit.Q("y", "f", "a", "c", order=(("t", "ASCENDING"),), limit_to_last=True).required() is None   # single field: automatic index


def test_disabling_the_members_collection_group_index_is_detected():
    bad = copy.deepcopy(MANIFEST)
    for o in bad["fieldOverrides"]:
        if o["collectionGroup"] == "members":
            o["indexes"] = [i for i in o["indexes"] if i["queryScope"] != "COLLECTION_GROUP"]
    assert any(p.startswith("members_of_me") for p in audit.audit_static(bad))
