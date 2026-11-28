#!/usr/bin/env python3
"""One-shot, idempotent migration: legacy Enigma PostgreSQL (Neon export restored locally) -> Cloud Firestore + Firebase Auth.

    python3 scripts/firebase_migrate_postgres.py plan     --source PGDB [--source PGDB ...] --out STATE_DIR
    python3 scripts/firebase_migrate_postgres.py firestore --source ... --out STATE_DIR      # writes Firestore (owner credentials)
    python3 scripts/firebase_migrate_postgres.py auth      --source ... --out STATE_DIR      # imports Auth users (STANDARD_SCRYPT)
    python3 scripts/firebase_migrate_postgres.py verify    --source ... --out STATE_DIR      # read-back comparison

Sources are local libpq database names/URIs of RESTORED dumps (never a live DSN on the command line). The first source is authoritative;
later sources only contribute rows whose primary key is missing from earlier ones (e.g. stream events pruned from the live DB after the
backup). Identity mapping is deterministic: legacy subject 'neon:<uuid>' -> Firebase UID '<uuid>' (Auth import keeps localId), so every
document id and owner reference is reproducible and re-running is a no-op. Password hashes are only ever sent to the Identity Toolkit
import endpoint; they are never printed, logged, written to the state dir or stored in Firestore.
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import subprocess
import sys
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(__file__))
from firebase_admin_common import IDT, PROJECT, commit, gapi, get_doc, list_docs, set_write  # noqa: E402

TABLES = {  # table -> primary key columns
    "workspaces": ["id"], "memberships": ["workspace_id", "user_id"], "projects": ["id"], "runtimes": ["id"], "inference_runs": ["id"],
    "conversations": ["id"], "messages": ["id"], "inference_jobs": ["id"], "inference_events": ["job_id", "event_seq"], "gpu_samples": ["id"],
    "vllm_metric_samples": ["id"], "audit_events": ["id"], "runtime_credentials": ["id"], "ingest_batches": ["runtime_id", "batch_id"], "models": ["id"],
}
NOT_MIGRATED = {
    "runtime_credentials": "legacy hashed HTTP runtime tokens for the retired FastAPI endpoint; secrets are not recoverable and cannot become Firebase identities. Issue new runtime keys in the console.",
    "ingest_batches": "telemetry de-duplication bookkeeping only (no user data); Firestore uses deterministic batch document ids instead.",
    "models": "empty in every source",
}


def rows(source: str, table: str) -> list[dict]:
    sql = f"select coalesce(json_agg(t), '[]'::json) from public.{table} t"
    out = subprocess.run(["psql", "-XAt", "-d", source, "-c", sql], check=True, capture_output=True, text=True, env={**os.environ, "PGOPTIONS": "-c default_transaction_read_only=on"})
    return json.loads(out.stdout or "[]")


def auth_rows(source: str) -> list[dict]:
    sql = ("select coalesce(json_agg(x), '[]'::json) from (select u.id, u.email, u.name, u.\"emailVerified\" as email_verified, u.banned, u.\"createdAt\" as created_at, "
           "a.password from neon_auth.\"user\" u left join neon_auth.account a on a.\"userId\" = u.id and a.\"providerId\" = 'credential') x")
    out = subprocess.run(["psql", "-XAt", "-d", source, "-c", sql], check=True, capture_output=True, text=True, env={**os.environ, "PGOPTIONS": "-c default_transaction_read_only=on"})
    return json.loads(out.stdout or "[]")


def ts(v):
    if v is None:
        return None
    return datetime.fromisoformat(str(v).replace("Z", "+00:00")).astimezone(timezone.utc)


def uid(subject: str | None) -> str | None:
    if not subject:
        return subject
    if subject.startswith("neon:"):
        return subject[5:]
    if subject.startswith("runtime:"):
        return subject
    return subject


def load(sources: list[str]) -> tuple[dict, dict]:
    data, provenance = {}, {}
    for t, pk in TABLES.items():
        merged, prov = {}, Counter()
        for i, s in enumerate(sources):
            try:
                rs = rows(s, t)
            except subprocess.CalledProcessError:
                rs = []
            for r in rs:
                k = tuple(str(r[c]) for c in pk)
                if k not in merged:
                    merged[k] = r
                    prov[f"source{i}"] += 1
        data[t], provenance[t] = list(merged.values()), dict(prov)
    return data, provenance


def build(data: dict) -> tuple[list[tuple[str, dict]], dict]:
    """Return [(document path, fields)] and a mapping report. Pure function of the source rows."""
    docs: list[tuple[str, dict]] = []
    ws_of_project = {p["id"]: p["workspace_id"] for p in data["projects"]}
    rt_by_id = {r["id"]: r for r in data["runtimes"]}
    jobs_by_id = {j["id"]: j for j in data["inference_jobs"]}
    owned = Counter(uid(m["user_id"]) for m in data["memberships"] if m["role"] == "owner")
    for w in data["workspaces"]:
        docs.append((f"workspaces/{w['id']}", {"name": w["name"], "slug": w["slug"], "createdBy": uid(w["created_by"]), "createdAt": ts(w["created_at"])}))
        docs.append((f"slugs/{w['slug']}", {"workspaceId": w["id"]}))
    for m in data["memberships"]:
        u = uid(m["user_id"])
        docs.append((f"workspaces/{m['workspace_id']}/members/{u}", {"uid": u, "role": m["role"], "createdAt": ts(m["created_at"])}))
    for p in data["projects"]:
        docs.append((f"workspaces/{p['workspace_id']}/projects/{p['id']}", {"name": p["name"], "createdBy": uid(p["created_by"]), "createdAt": ts(p["created_at"]),
                                                                           "archivedAt": ts(p["archived_at"])}))
    for r in data["runtimes"]:
        docs.append((f"workspaces/{r['workspace_id']}/runtimes/{r['id']}", {
            "projectId": r["project_id"], "name": r["name"], "isMock": bool(r["is_mock"]), "servedModel": r["served_model"], "tp": r["tp"], "pp": r["pp"],
            "maxModelLen": r["max_model_len"], "capabilities": r["capabilities"] or {}, "binaryIdentity": r["binary_identity"] or {},
            "lastHeartbeatAt": ts(r["last_heartbeat_at"]), "registeredAt": ts(r["registered_at"]), "disabled": r["disabled_at"] is not None,
            "activeRunId": None, "createdBy": uid(r["created_by"]), "createdAt": ts(r["created_at"]), "legacy": True}))
    for run in data["inference_runs"]:
        rt = rt_by_id.get(run["runtime_id"]) or {}
        status, ended = run["status"], ts(run["ended_at"])
        if status == "active":                                      # the legacy connector is gone: close the run where its heartbeats stopped
            status, ended = "aborted", ts(rt.get("last_heartbeat_at")) or ts(run["started_at"])
        docs.append((f"workspaces/{run['workspace_id']}/runs/{run['id']}", {
            "projectId": run["project_id"], "runtimeId": run["runtime_id"], "kind": run["kind"], "isMock": bool(run["is_mock"]), "model": run["model"], "tp": run["tp"],
            "pp": run["pp"], "maxModelLen": run["max_model_len"], "status": status, "startedAt": ts(run["started_at"]), "endedAt": ended, "summary": run["summary"] or {}}))
    for c in data["conversations"]:
        docs.append((f"workspaces/{c['workspace_id']}/conversations/{c['id']}", {"projectId": c["project_id"], "runtimeId": c["runtime_id"], "title": c["title"],
                                                                                "createdBy": uid(c["created_by"]), "createdAt": ts(c["created_at"]), "updatedAt": ts(c["updated_at"])}))
    for m in data["messages"]:
        docs.append((f"workspaces/{m['workspace_id']}/conversations/{m['conversation_id']}/messages/{m['id']}", {
            "role": m["role"], "content": m["content"], "jobId": m["job_id"], "meta": m["meta"] or {}, "createdAt": ts(m["created_at"]), "legacyOrdinal": m["ordinal"]}))
    for j in data["inference_jobs"]:
        res = dict(j["result"] or {})
        if "text_sha256" in res:
            res["textSha256"] = res.pop("text_sha256")
        res.setdefault("finalSeq", j["last_event_seq"])
        user_msg = next((m["id"] for m in data["messages"] if m["job_id"] == j["id"] and m["role"] == "user"), None)
        docs.append((f"workspaces/{j['workspace_id']}/jobs/{j['id']}", {
            "projectId": j["project_id"], "conversationId": j["conversation_id"], "runtimeId": j["runtime_id"], "requestedBy": uid(j["requested_by"]),
            "status": j["status"], "request": {"messages": (j["request"] or {}).get("messages", []), "maxTokens": (j["request"] or {}).get("max_tokens"),
                                                "temperature": (j["request"] or {}).get("temperature"), "model": (j["request"] or {}).get("model")},
            "attempt": j["attempt"], "maxAttempts": j["max_attempts"], "leaseOwner": j["lease_owner"], "leaseExpiresAt": ts(j["lease_expires_at"]),
            "lastEventSeq": j["last_event_seq"], "eventCount": j["event_count"], "textChars": j["text_chars"], "createdAt": ts(j["created_at"]),
            "claimedAt": ts(j["claimed_at"]), "firstTokenAt": ts(j["first_token_at"]), "finishedAt": ts(j["finished_at"]), "cancelRequestedAt": ts(j["cancel_requested_at"]),
            "errorCode": j["error_code"], "errorMessage": j["error_message"], "result": res or None, "assistantMessageId": j["assistant_message_id"],
            "userMessageId": user_msg, "legacyIdempotencyKey": j["idempotency_key"]}))
    for e in data["inference_events"]:
        j = jobs_by_id.get(e["job_id"])
        if not j:
            continue
        docs.append((f"workspaces/{e['workspace_id']}/jobs/{e['job_id']}/events/{e['event_seq']}", {
            "firstSeq": e["event_seq"], "lastSeq": e["event_seq"], "attempt": j["attempt"], "receivedAt": ts(e["received_at"]),
            "events": [{"seq": e["event_seq"], "kind": e["kind"], "text": e["text"], "chunkCount": e["token_count"], "emittedAt": ts(e["emitted_at"])}]}))
    # telemetry: group rows into bounded batch docs per (runtime, run, minute) -- the same shape the Firebase connector writes
    tele: dict[tuple, dict] = defaultdict(lambda: {"gpu": [], "vllm": []})
    gpu_cols = ["gpu_index", "gpu_uuid", "util_gpu_pct", "util_mem_pct", "mem_used_mib", "mem_total_mib", "temp_c", "power_w", "power_limit_w", "sm_clock_mhz",
                "mem_clock_mhz", "pcie_rx_kib_s", "pcie_tx_kib_s"]
    vllm_cols = ["counter_epoch", "num_requests_running", "num_requests_waiting", "kv_cache_usage_perc", "prompt_tokens_total", "generation_tokens_total",
                 "preemptions_total", "request_success", "ttft_hist", "e2e_hist", "itl_hist"]
    for kind, table, cols in (("gpu", "gpu_samples", gpu_cols), ("vllm", "vllm_metric_samples", vllm_cols)):
        for r in data[table]:
            t = ts(r["captured_at"])
            key = (r["workspace_id"], r["project_id"], r["runtime_id"], r["run_id"], bool(r["is_mock"]), t.replace(second=0, microsecond=0))
            tele[key][kind].append({"captured_at": t, **{c: r[c] for c in cols}})
    for (ws, proj, rt, run, mock, minute), b in sorted(tele.items(), key=lambda kv: (kv[0][2], kv[0][5])):
        batch_id = f"legacy-{minute.strftime('%Y%m%dT%H%M')}-{(run or 'norun')[:8]}"
        allt = [x["captured_at"] for x in b["gpu"] + b["vllm"]]
        docs.append((f"workspaces/{ws}/telemetry/{rt}_{batch_id}", {
            "projectId": proj, "runtimeId": rt, "runId": run, "batchId": batch_id, "isMock": mock, "firstAt": min(allt), "lastAt": max(allt),
            "gpu": sorted(b["gpu"], key=lambda x: (x["captured_at"], x["gpu_index"])), "vllm": sorted(b["vllm"], key=lambda x: x["captured_at"]),
            "receivedAt": max(allt), "legacy": True}))
    for a in data["audit_events"]:
        if not a["workspace_id"]:
            continue
        docs.append((f"workspaces/{a['workspace_id']}/audit/legacy-{a['id']}", {"actor": uid(a["actor"]), "action": a["action"], "targetType": a["target_type"],
                                                                              "targetId": a["target_id"], "meta": a["meta"] or {}, "at": ts(a["at"])}))
    report = {"owned_workspaces": dict(owned), "workspace_of_project": ws_of_project}
    return docs, report


def user_docs(auth: list[dict], owned: dict) -> list[tuple[str, dict]]:
    out = []
    for u in auth:
        out.append((f"users/{u['id']}", {"email": u["email"], "displayName": u["name"], "betaApproved": not bool(u["banned"]), "disabled": bool(u["banned"]),
                                         "ownedWorkspaces": int(owned.get(u["id"], 0)), "maxWorkspaces": 5, "lastJobAt": None, "legacyId": f"neon:{u['id']}",
                                         "migratedFrom": "neon_auth", "createdAt": ts(u["created_at"])}))
    return out


def check_integrity(docs: list[tuple[str, dict]]) -> dict:
    paths = {p for p, _ in docs}
    issues = []
    for p, f in docs:
        parts = p.split("/")
        if parts[0] != "workspaces" or len(parts) < 4:
            continue
        ws = parts[1]
        if f"workspaces/{ws}" not in paths:
            issues.append(f"orphan (no workspace): {parts[2]}")
        for ref, coll in (("projectId", "projects"), ("runtimeId", "runtimes"), ("conversationId", "conversations")):
            v = f.get(ref)
            if parts[2] in ("projects",) or v is None or (ref == "runtimeId" and isinstance(v, str) and v.startswith("runtime:")):
                continue
            if f"workspaces/{ws}/{coll}/{v}" not in paths:
                issues.append(f"{parts[2]}.{ref} -> missing {coll}")
        if parts[2] == "conversations" and len(parts) == 6:
            jid = f.get("jobId")
            if jid and f"workspaces/{ws}/jobs/{jid}" not in paths:
                issues.append("messages.jobId -> missing job")
    dup = [p for p, n in Counter(p for p, _ in docs).items() if n > 1]
    return {"issues": sorted(Counter(issues).items()), "duplicate_paths": dup}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("phase", choices=["plan", "firestore", "auth", "verify"])
    ap.add_argument("--source", action="append", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--confirm-project", default="")
    a = ap.parse_args()
    os.makedirs(a.out, mode=0o700, exist_ok=True)
    data, prov = load(a.source)
    auth = auth_rows(a.source[0])
    docs, rep = build(data)
    docs = user_docs(auth, rep["owned_workspaces"]) + docs
    by_coll = Counter(p.split("/")[-2] for p, _ in docs)
    integ = check_integrity(docs)
    summary = {"project": PROJECT, "sources": len(a.source), "source_rows": {t: len(v) for t, v in data.items()}, "source_provenance": prov,
               "auth_users": len(auth), "documents_by_collection": dict(sorted(by_coll.items())), "documents_total": len(docs),
               "not_migrated": {t: {"rows": len(data[t]), "reason": NOT_MIGRATED[t]} for t in NOT_MIGRATED}, "integrity": integ,
               "identity_mapping": "neon:<uuid> -> Firebase UID <uuid> (deterministic, localId preserved on Auth import)"}
    if a.phase == "plan":
        json.dump(summary, open(os.path.join(a.out, "plan.json"), "w"), indent=1, default=str)
        print(json.dumps(summary, indent=1, default=str))
        return 1 if integ["issues"] or integ["duplicate_paths"] else 0
    if a.confirm_project != PROJECT:
        print(f"refusing: pass --confirm-project {PROJECT} to write", file=sys.stderr)
        return 2
    if a.phase == "firestore":
        if integ["issues"] or integ["duplicate_paths"]:
            print("refusing: integrity issues", integ, file=sys.stderr)
            return 3
        n = commit([set_write(p, f) for p, f in docs])
        json.dump({**summary, "written": n, "at": datetime.now(timezone.utc).isoformat()}, open(os.path.join(a.out, "firestore_write.json"), "w"), indent=1, default=str)
        print(json.dumps({"written": n, "by_collection": summary["documents_by_collection"]}, indent=1))
        return 0
    if a.phase == "auth":
        users = []
        skipped = []
        for u in auth:
            rec = {"localId": u["id"], "email": u["email"], "emailVerified": bool(u["email_verified"]), "displayName": u["name"] or None,
                   "disabled": bool(u["banned"]), "createdAt": str(int(ts(u["created_at"]).timestamp() * 1000))}
            pw = u.get("password") or ""
            salt, _, key = pw.partition(":")
            if len(salt) == 32 and len(key) == 128 and all(c in "0123456789abcdef" for c in salt + key):
                rec["passwordHash"] = base64.urlsafe_b64encode(bytes.fromhex(key)).decode()
                rec["salt"] = base64.urlsafe_b64encode(salt.encode("ascii")).decode()       # Better Auth uses the hex STRING as the salt
            else:
                skipped.append(u["id"][:8])                                                # imported without a password -> reset flow
            users.append(rec)
        r = gapi("POST", f"{IDT}/accounts:batchCreate", {"users": users, "hashAlgorithm": "STANDARD_SCRYPT", "cpuMemCost": 16384, "parallelization": 1,
                                                          "blockSize": 16, "dkLen": 64, "sanityCheck": True, "allowOverwrite": False})
        errs = [{"index": e.get("index"), "message": e.get("message")} for e in r.get("error", [])]
        out = {"imported": len(users) - len(errs), "errors": errs, "without_password": skipped, "algorithm": "STANDARD_SCRYPT N=16384 r=16 p=1 dkLen=64",
               "at": datetime.now(timezone.utc).isoformat()}
        json.dump(out, open(os.path.join(a.out, "auth_import.json"), "w"), indent=1)
        print(json.dumps(out, indent=1))
        return 0 if not errs else 4
    # verify: read every expected document back and compare key fields
    missing, mismatched = [], []
    for p, f in docs:
        got = get_doc(p)
        if got is None:
            missing.append(p.rsplit("/", 2)[-2])
            continue
        for k in ("createdBy", "requestedBy", "uid", "role", "projectId", "runtimeId", "conversationId", "status", "content", "email", "lastSeq"):
            if k in f and str(got.get(k)) != str(f[k]):
                mismatched.append(f"{p.rsplit('/', 2)[-2]}.{k}")
    counts = {}
    for w in [d for d, _ in list_docs("", "workspaces")]:
        for coll in ("members", "projects", "runtimes", "runs", "conversations", "jobs", "telemetry", "audit"):
            counts[coll] = counts.get(coll, 0) + len(list_docs(w, coll))
    out = {"expected_documents": len(docs), "missing": dict(Counter(missing)), "mismatched_fields": dict(Counter(mismatched)), "destination_counts": counts,
           "users_docs": len(list_docs("", "users")), "at": datetime.now(timezone.utc).isoformat()}
    json.dump(out, open(os.path.join(a.out, "verify.json"), "w"), indent=1)
    print(json.dumps(out, indent=1))
    return 0 if not missing and not mismatched else 5


if __name__ == "__main__":
    raise SystemExit(main())
