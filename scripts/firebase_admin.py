#!/usr/bin/env python3
"""Enigma trusted local administration CLI (owner workstation only). Uses the owner's `firebase login`; bypasses Security Rules by design.

  approve-user EMAIL [--workspace WS --role viewer|member|admin|owner]   (re)activate a profile (+ optional membership of an EXISTING workspace)
  set-limits EMAIL [--workspaces N] [--runtimes N] [--jobs-per-day N]     raise/lower self-service limits (users cannot change them)
  set-member WS EMAIL ROLE | remove-member WS EMAIL                      membership management (clients can never do this)
  disable-user EMAIL | enable-user EMAIL                                 Auth disable + profile flag (rules deny immediately); disable
                                                                         also revokes the runtime identities that user issued
  runtimes WS                                                            list runtime identities of a workspace (no secrets exist to show)
  revoke-runtime IDENTITY_UID                                            revoke binding + disable that Auth user (runtime accounts only)
  purge-revoked-runtime-users [--apply]                                  delete Auth users of revoked/expired runtime identities
  prune [--event-hours 48 --telemetry-days 14] [--include-migrated] [--apply]  bounded retention (Spark has no managed TTL)
  backup OUT_DIR                                                         local JSON export (managed export needs billing)

Every destructive command is a dry run unless --apply is given. Nothing secret is printed.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(__file__))
from firebase_admin_common import DOCS, FS, IDT, PROJECT, AdminError, commit, enc, gapi, get_doc, list_docs, set_write  # noqa: E402

ROLES = ("viewer", "member", "admin", "owner")
now = lambda: datetime.now(timezone.utc)  # noqa: E731


def lookup(email: str) -> dict:
    r = gapi("POST", f"{IDT}/accounts:lookup", {"email": [email]})
    users = r.get("users") or []
    if not users:
        raise AdminError(f"no Firebase Auth user for {email!r}: the person must sign in once (or be imported) first")
    return users[0]


def is_runtime_account(uid: str) -> bool:
    """True only for an Auth account on the runtime mail domain with no human profile. A binding document alone proves nothing:
    workspace admins write it, so it must never decide which Auth account gets disabled or deleted."""
    users = gapi("POST", f"{IDT}/accounts:lookup", {"localId": [uid]}).get("users") or []
    return bool(users) and "@runtimes." in (users[0].get("email") or "").lower() and get_doc(f"users/{uid}") is None


def patch(path: str, fields: dict) -> None:
    gapi("POST", f"{FS}:commit", {"writes": [{"update": {"name": f"{DOCS}/{path}", "fields": {k: enc(v) for k, v in fields.items()}},
                                              "updateMask": {"fieldPaths": list(fields)}}]})


def query(collection: str, field: str, op: str, value, parent: str = "") -> list[tuple[str, dict]]:
    from firebase_admin_common import dec
    body = {"structuredQuery": {"from": [{"collectionId": collection}], "where": {"fieldFilter": {"field": {"fieldPath": field}, "op": op, "value": enc(value)}}}}
    url = f"{FS}/{parent}:runQuery" if parent else f"{FS}:runQuery"
    return [(r["document"]["name"].split("/documents/", 1)[1], {k: dec(v) for k, v in (r["document"].get("fields") or {}).items()})
            for r in gapi("POST", url, body) if r.get("document")]


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("approve-user"); a.add_argument("email"); a.add_argument("--workspace"); a.add_argument("--role", choices=ROLES, default="member")
    a = sub.add_parser("set-limits"); a.add_argument("email"); a.add_argument("--workspaces", type=int); a.add_argument("--runtimes", type=int); a.add_argument("--jobs-per-day", type=int)
    a = sub.add_parser("set-member"); a.add_argument("workspace"); a.add_argument("email"); a.add_argument("role", choices=ROLES)
    a = sub.add_parser("remove-member"); a.add_argument("workspace"); a.add_argument("email")
    a = sub.add_parser("disable-user"); a.add_argument("email")
    a = sub.add_parser("enable-user"); a.add_argument("email")
    a = sub.add_parser("runtimes"); a.add_argument("workspace")
    a = sub.add_parser("revoke-runtime"); a.add_argument("identity_uid")
    a = sub.add_parser("purge-revoked-runtime-users"); a.add_argument("--apply", action="store_true")
    a = sub.add_parser("prune"); a.add_argument("--event-hours", type=int, default=48); a.add_argument("--telemetry-days", type=int, default=14); a.add_argument("--apply", action="store_true"); a.add_argument("--include-migrated", action="store_true")
    a = sub.add_parser("backup"); a.add_argument("out_dir")
    x = ap.parse_args()

    if x.cmd == "approve-user":
        u = lookup(x.email)
        if not u.get("emailVerified"):
            print("warning: email not verified yet; rules deny access until it is (not overridden here)")
        prof = get_doc(f"users/{u['localId']}")
        if prof is None:
            commit([set_write(f"users/{u['localId']}", {"email": x.email, "displayName": u.get("displayName"), "betaApproved": True, "disabled": False,
                                                        "ownedWorkspaces": 0, "maxWorkspaces": 5, "lastJobAt": None, "createdAt": now()})])
        else:
            patch(f"users/{u['localId']}", {"betaApproved": True, "disabled": False})
        if x.workspace:
            commit([set_write(f"workspaces/{x.workspace}/members/{u['localId']}", {"uid": u["localId"], "role": x.role, "createdAt": now()})])
        print(f"approved {u['localId'][:8]}…" + (f" as {x.role} in {x.workspace}" if x.workspace else ""))
    elif x.cmd == "set-limits":
        u = lookup(x.email)
        if get_doc(f"users/{u['localId']}") is None:
            raise AdminError("no profile yet: the person must finish sign-up (or use approve-user)")
        fields = {k: v for k, v in (("maxWorkspaces", x.workspaces), ("maxRuntimes", x.runtimes), ("maxJobsPerDay", x.jobs_per_day)) if v is not None}
        if not fields or any(v < 0 or v > 10000 for v in fields.values()):
            raise AdminError("give at least one limit in 0..10000")
        patch(f"users/{u['localId']}", fields)
        print("ok", fields)
    elif x.cmd == "set-member":
        u = lookup(x.email)
        if get_doc(f"workspaces/{x.workspace}") is None:
            raise AdminError("no such workspace")
        commit([set_write(f"workspaces/{x.workspace}/members/{u['localId']}", {"uid": u["localId"], "role": x.role, "createdAt": now()})])
        print("ok")
    elif x.cmd == "remove-member":
        u = lookup(x.email)
        gapi("DELETE", f"{FS}/workspaces/{x.workspace}/members/{u['localId']}")
        print("ok")
    elif x.cmd in ("disable-user", "enable-user"):
        u = lookup(x.email); dis = x.cmd == "disable-user"
        gapi("POST", f"{IDT}/accounts:update", {"localId": u["localId"], "disableUser": dis})
        if get_doc(f"users/{u['localId']}") is not None:
            patch(f"users/{u['localId']}", {"disabled": dis})
        if dis:                                       # their runtimes would otherwise keep writing (and spending quota)
            issued = [p for p, d in query("runtimeIdentities", "createdBy", "EQUAL", u["localId"]) if not d.get("revoked")]
            for p in issued:
                patch(f"runtimeIdentities/{p.split('/')[-1]}", {"revoked": True, "revokedAt": now()})
            print(f"revoked {len(issued)} runtime identities issued by this user")
        print("ok")
    elif x.cmd == "runtimes":
        for p, d in query("runtimeIdentities", "workspaceId", "EQUAL", x.workspace):
            exp = d.get("expiresAt")
            print(f"{p.split('/')[-1][:10]}…  runtime={d['runtimeId'][:8]}…  revoked={d['revoked']}  expires={exp}")
    elif x.cmd == "revoke-runtime":
        if get_doc(f"runtimeIdentities/{x.identity_uid}") is None:
            raise AdminError("no such runtime identity")
        patch(f"runtimeIdentities/{x.identity_uid}", {"revoked": True, "revokedAt": now()})
        if is_runtime_account(x.identity_uid):
            gapi("POST", f"{IDT}/accounts:update", {"localId": x.identity_uid, "disableUser": True})
            print("revoked + Auth user disabled (refresh tokens stop working)")
        else:
            print("revoked; the Auth account is not a runtime account, so it was left unchanged")
    elif x.cmd == "purge-revoked-runtime-users":
        victims = [(p, d) for p, d in list_docs("", "runtimeIdentities") if d.get("revoked") or (d.get("expiresAt") and str(d["expiresAt"]) < now().isoformat())]
        victims = [(p, d) for p, d in victims if is_runtime_account(p.split("/")[-1])]
        for p, _ in victims:
            print(("deleting " if x.apply else "would delete ") + p.split("/")[-1][:10] + "…")
            if x.apply:
                try:
                    gapi("POST", f"{IDT}/accounts:delete", {"localId": p.split("/")[-1]})
                except AdminError as e:
                    if "USER_NOT_FOUND" not in str(e):
                        raise
        print(f"{len(victims)} identities{' purged' if x.apply else ' (dry run)'}; binding docs are kept as audit history")
    elif x.cmd == "prune":
        cut_ev, cut_tel = now() - timedelta(hours=x.event_hours), now() - timedelta(days=x.telemetry_days)
        deletes = []
        for ws, _ in list_docs("", "workspaces"):
            for jp, j in list_docs(ws, "jobs"):
                if "legacyIdempotencyKey" in j and not x.include_migrated:
                    continue                                                    # migrated history is kept unless explicitly included
                if j.get("status") in ("succeeded", "failed", "cancelled", "expired") and str(j.get("finishedAt") or "") < cut_ev.isoformat():
                    deletes += [ep for ep, _ in list_docs(jp, "events")]
            deletes += [tp for tp, t in query("telemetry", "lastAt", "LESS_THAN", cut_tel, parent=ws) if x.include_migrated or not t.get("legacy")]
        print(f"{len(deletes)} documents {'deleting' if x.apply else 'would be deleted (dry run)'} (each delete counts against the 20k/day Spark quota)")
        if x.apply:
            commit([{"delete": f"{DOCS}/{p}"} for p in deletes[:15000]])
    elif x.cmd == "backup":
        os.makedirs(x.out_dir, mode=0o700, exist_ok=True)
        out = {}

        def walk(parent: str, coll: str):
            for p, d in list_docs(parent, coll):
                out[p] = d
                for sub_ in {"workspaces": ["members", "projects", "runtimes", "runs", "conversations", "jobs", "telemetry", "diagnostics", "audit"],
                             "conversations": ["messages"], "jobs": ["events"]}.get(coll, []):
                    walk(p, sub_)
        for root in ("users", "slugs", "runtimeIdentities", "workspaces"):
            walk("", root)
        f = os.path.join(x.out_dir, f"enigma-firestore-{now().strftime('%Y%m%dT%H%M%SZ')}.json")
        with open(f, "w") as fh:
            json.dump(out, fh, default=str)
        os.chmod(f, 0o600)
        print(f"{len(out)} documents -> {f} (reads: ~{len(out)})")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except AdminError as e:
        print(f"error: {e}", file=sys.stderr)
        raise SystemExit(1)
