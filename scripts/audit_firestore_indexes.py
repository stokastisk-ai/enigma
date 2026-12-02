#!/usr/bin/env python3
"""Query -> composite-index coverage audit for Enigma's Firestore queries.

Why: on 2026-11-30 the dashboard showed "The query requires an index" on /app, /app/gpus and /app/inference although every index in
firebase/firestore.indexes.json was READY. The telemetry query uses limitToLast(), which the Web SDK executes with every orderBy direction
REVERSED (lastAt DESC, __name__ DESC); only the ascending index existed. Static review of the query text alone did not catch it.

How: QUERIES below is the maintained catalogue of every Firestore query shape in the browser router and the Python connector. Each entry has a
source ANCHOR that must still be present verbatim (so a changed query fails this audit until the catalogue is updated), and the number of
query call sites per file must equal the number catalogued (so a new query cannot be added silently). For each shape the required composite
index is derived with Firestore's rules: equality / IN filters form the prefix (any order), then the inequality / orderBy fields in order with
their directions, all reversed for limitToLast. Single-field shapes need no composite index (automatic single-field indexes; the audit checks
they are not exempted by a fieldOverride).

    python3 scripts/audit_firestore_indexes.py                    # static: source anchors + manifest coverage (CI, no credentials)
    python3 scripts/audit_firestore_indexes.py --manifest PATH    # check another copy of the manifest (e.g. the stokastisk-ai/firebase repo)
    python3 scripts/audit_firestore_indexes.py --live             # also: every required index exists in production AND is READY
                                                                  # (owner workstation only: uses the Firebase CLI login, read-only)

Limits (documented, not hidden): a query built dynamically from user input could not be catalogued this way (there is none today); index
MERGING for equality-only queries is assumed per Firestore documentation; the production check proves READY state, and a real query against
production (scripts/verify_production_queries.py) is the final proof.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ROUTER = "apps/web/lib/firebase/router.ts"
CONNECTOR = "connector/enigma_connector/firebase.py"
# call-site patterns counted per file (must match the catalogue size for that file)
CALLSITE = {ROUTER: re.compile(r"\bquery\(\s*(?:collection|collectionGroup)\("), CONNECTOR: re.compile(r"self\.s\.query\(")}


@dataclass(frozen=True)
class Q:
    id: str
    file: str
    anchor: str
    collection: str
    scope: str = "COLLECTION"
    eq: tuple[str, ...] = ()                     # equality / IN / array-contains filters
    ineq: str | None = None                      # the inequality-filtered field (at most one in Enigma)
    order: tuple[tuple[str, str], ...] = ()      # explicit orderBy
    limit_to_last: bool = False
    note: str = ""

    def required(self) -> tuple[tuple[str, ...], tuple[tuple[str, str], ...]] | None:
        """(equality prefix, ordered suffix) of the composite index, or None when single-field indexes (or merging) serve the query."""
        order = list(self.order)
        if self.ineq and (not order or order[0][0] != self.ineq):
            order.insert(0, (self.ineq, "ASCENDING"))                       # Firestore: the inequality field is ordered first
        if self.limit_to_last:
            order = [(f, "DESCENDING" if d == "ASCENDING" else "ASCENDING") for f, d in order]
        if not order or (not self.eq and len(order) == 1):
            return None                                                    # equality-only (index merging) or one orderBy field
        return tuple(sorted(self.eq)), tuple(order)


QUERIES: tuple[Q, ...] = (
    # ---------------------------------------------------------------- browser (apps/web/lib/firebase/router.ts)
    Q("members_of_me", ROUTER, 'query(collectionGroup(db(), "members"), where("uid", "==", me))', "members", "COLLECTION_GROUP", eq=("uid",),
      note="needs the COLLECTION_GROUP single-field index on members.uid (fieldOverride)"),
    Q("runtimes_of_project", ROUTER, 'collection(db(), `workspaces/${ws}/runtimes`), where("projectId", "==", project))', "runtimes", eq=("projectId",)),
    Q("runtimes_of_workspace", ROUTER, 'query(collection(db(), `workspaces/${ws}/runtimes`)))', "runtimes"),
    Q("telemetry_window", ROUTER, 'where("projectId", "==", project), where("lastAt", ">=", Timestamp.fromMillis(Date.now() - secs * 1000)),\n      orderBy("lastAt"), limitToLast(MAX_TELEMETRY_DOCS)',
      "telemetry", eq=("projectId",), ineq="lastAt", order=(("lastAt", "ASCENDING"),), limit_to_last=True,
      note="limitToLast reverses the order: needs (projectId ASC, lastAt DESC) - the 2026-11-30 production failure"),
    Q("identities_of_runtime", ROUTER, 'query(collection(db(), "runtimeIdentities"), where("workspaceId", "==", ws), where("runtimeId", "==", runtimeId))',
      "runtimeIdentities", eq=("workspaceId", "runtimeId")),
    Q("projects_of_workspace", ROUTER, 'query(collection(db(), `workspaces/${ws}/projects`), orderBy("createdAt", "desc"))', "projects",
      order=(("createdAt", "DESCENDING"),)),
    Q("conversations_of_project", ROUTER, 'where("projectId", "==", project), orderBy("updatedAt", "desc"), limit(50)', "conversations", eq=("projectId",),
      order=(("updatedAt", "DESCENDING"),)),
    Q("runs_of_project", ROUTER, 'where("projectId", "==", project), orderBy("startedAt", "desc"), limit(50)', "runs", eq=("projectId",),
      order=(("startedAt", "DESCENDING"),)),
    Q("telemetry_of_run", ROUTER, 'where("runId", "==", run), orderBy("firstAt"), limit(MAX_TELEMETRY_DOCS)', "telemetry", eq=("runId",),
      order=(("firstAt", "ASCENDING"),)),
    Q("messages_of_conversation", ROUTER, 'orderBy("createdAt"), limitToLast(200)', "messages", order=(("createdAt", "ASCENDING"),), limit_to_last=True),
    Q("members_of_me_onboarding", ROUTER, 'getDocs(query(collectionGroup(db(), "members"), where("uid", "==", me)))', "members", "COLLECTION_GROUP", eq=("uid",)),
    Q("events_of_job", ROUTER, 'query(collection(db(), `workspaces/${ws}/jobs/${job}/events`), orderBy("firstSeq"))', "events", order=(("firstSeq", "ASCENDING"),)),
    # ---------------------------------------------------------------- connector (connector/enigma_connector/firebase.py)
    Q("runs_active_of_runtime", CONNECTOR, '[("runtimeId", "EQUAL", self.rt), ("status", "EQUAL", "active")], limit=20', "runs", eq=("runtimeId", "status")),
    Q("jobs_sweep", CONNECTOR, '[("runtimeId", "EQUAL", self.rt), ("status", "IN", ["claimed", "running", "cancel_requested"])], limit=10', "jobs",
      eq=("runtimeId", "status")),
    Q("jobs_pending", CONNECTOR, '[("runtimeId", "EQUAL", self.rt), ("status", "EQUAL", "pending")], [("createdAt", "ASCENDING")], limit=5', "jobs",
      eq=("runtimeId", "status"), order=(("createdAt", "ASCENDING"),)),
    Q("job_events_of_attempt", CONNECTOR, 'self.s.query(self._job_path(job_id), "events", [("attempt", "EQUAL", want["attempt"])], limit=1000)', "events",
      eq=("attempt",), note="completion read-back; equality only, sorted client-side"),
    Q("jobs_expired_leases", CONNECTOR, '("leaseExpiresAt", "LESS_THAN", now)], [("leaseExpiresAt", "ASCENDING")], limit=3', "jobs", eq=("runtimeId", "status"),
      ineq="leaseExpiresAt", order=(("leaseExpiresAt", "ASCENDING"),)),
)


def load_manifest(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def covered(req, scope: str, coll: str, indexes: list[dict]) -> dict | None:
    eq, suffix = req
    for ix in indexes:
        if ix.get("collectionGroup") != coll or ix.get("queryScope", "COLLECTION") != scope:
            continue
        f = [(x["fieldPath"], x.get("order")) for x in ix["fields"] if x["fieldPath"] != "__name__"]
        if len(f) != len(eq) + len(suffix):
            continue
        if sorted(n for n, _ in f[:len(eq)]) == list(eq) and tuple(f[len(eq):]) == suffix:
            return ix
    return None


def audit_static(manifest: dict, root: Path = ROOT) -> list[str]:
    problems: list[str] = []
    for file, pat in CALLSITE.items():
        text = (root / file).read_text(encoding="utf-8")
        sites, cat = len(pat.findall(text)), sum(1 for q in QUERIES if q.file == file)
        if sites != cat:
            problems.append(f"{file}: {sites} query call sites but {cat} catalogued in QUERIES (catalogue every new query and its index)")
        for q in (q for q in QUERIES if q.file == file):
            if q.anchor not in text:
                problems.append(f"{q.id}: anchor no longer found in {file} (the query changed: re-derive its index and update QUERIES)")
    overrides = {(o["collectionGroup"], o["fieldPath"]): o for o in manifest.get("fieldOverrides", [])}
    for q in QUERIES:
        req = q.required()
        if req is None:
            for fld in {*q.eq, *(f for f, _ in q.order), *([q.ineq] if q.ineq else [])}:
                o = overrides.get((q.collection, fld))
                if o is not None:
                    scopes = {i.get("queryScope", "COLLECTION") for i in o.get("indexes", [])}
                    if q.scope not in scopes:
                        problems.append(f"{q.id}: fieldOverride {q.collection}.{fld} disables the {q.scope} single-field index this query needs")
            continue
        if covered(req, q.scope, q.collection, manifest.get("indexes", [])) is None:
            eq, suffix = req
            problems.append(f"{q.id}: no composite index {q.collection} [{', '.join(e + ' ASC' for e in eq)}{', ' if eq else ''}"
                            f"{', '.join(f'{f} {d[:3] if d == "ASCENDING" else d[:4]}' for f, d in suffix)}] ({q.note or 'add it to firestore.indexes.json'})")
    return problems


def audit_live(project: str) -> list[str]:
    sys.path.insert(0, str(ROOT / "scripts"))
    from firebase_admin_common import gapi                                      # owner login via the Firebase CLI; never prints a token
    r = gapi("GET", f"https://firestore.googleapis.com/v1/projects/{project}/databases/(default)/collectionGroups/-/indexes")
    live = []
    for ix in r.get("indexes", []):
        coll = ix["name"].split("/collectionGroups/")[1].split("/")[0]
        live.append({"collectionGroup": coll, "queryScope": ix["queryScope"], "fields": ix["fields"], "state": ix.get("state")})
    problems = []
    for q in QUERIES:
        req = q.required()
        if req is None:
            continue
        ix = covered(req, q.scope, q.collection, live)
        if ix is None:
            problems.append(f"{q.id}: required index is NOT deployed in {project}")
        elif ix["state"] != "READY":
            problems.append(f"{q.id}: required index is {ix['state']} in {project} (not READY yet)")
    return problems


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--manifest", default=str(ROOT / "firebase" / "firestore.indexes.json"))
    ap.add_argument("--live", action="store_true", help="also verify production index state (owner login; read-only)")
    ap.add_argument("--project", default="engima-60fb0")
    a = ap.parse_args()
    problems = audit_static(load_manifest(Path(a.manifest)))
    print(f"static: {len(QUERIES)} query shapes, {sum(1 for q in QUERIES if q.required())} need a composite index:", "OK" if not problems else "PROBLEMS")
    if a.live:
        lp = audit_live(a.project)
        print(f"live ({a.project}):", "every required index READY" if not lp else "PROBLEMS")
        problems += lp
    for p in problems:
        print("  -", p)
    return 1 if problems else 0


if __name__ == "__main__":
    raise SystemExit(main())
