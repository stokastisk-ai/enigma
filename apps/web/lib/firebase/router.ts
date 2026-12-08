"use client";
/**
 * In-browser replacement for the former FastAPI/BFF routes (Firebase Spark has no server). Each path returns the same JSON shape the
 * FastAPI route returned, so pages and hooks are unchanged. AUTHORISATION IS NOT DONE HERE: firebase/firestore.rules enforce membership,
 * roles, runtime scope and every job transition; this module only shapes data and applies UX validation.
 */
import {
  collection, collectionGroup, doc, getDoc, getDocs, limit, limitToLast, onSnapshot, orderBy, query, serverTimestamp, setDoc, Timestamp, where, writeBatch,
  type DocumentData, type DocumentSnapshot, type Query, type QueryDocumentSnapshot,
} from "firebase/firestore";
import { createUserWithEmailAndPassword, getAuth, signOut } from "firebase/auth";
import { deleteApp } from "firebase/app";
import { auth, db, firebaseConfig, secondaryApp } from "./client";
import { live, onDrop } from "./live";
import { bucketGpu, downsample, GPU_FIELDS, runSummary, vllmPoints } from "./series";
import { nextJobCount, onboardingDecision, selfProfile, slugFor, type Profile } from "../auth/onboarding";
import { classifyFirestoreError } from "../errors";
import { runtimeStatus, toDate } from "./runtime-state";

export class RouteError extends Error {
  constructor(public status: number, public code: string, message: string, public extra: Record<string, unknown> = {}) { super(message); }
}

const RANGES: Record<string, number> = { "5m": 300, "15m": 900, "1h": 3600, "6h": 21600, "24h": 86400, "7d": 604800 };
const MAX_TELEMETRY_DOCS = 500;
export const JOB_DEADLINE_S = 600;

const iso = (v: unknown): string | null => toDate(v)?.toISOString() ?? null;
const date = toDate;
const uid = () => { const u = auth().currentUser; if (!u) throw new RouteError(401, "unauthorized", "authentication required"); return u.uid; };

// ------------------------------------------------------------------ id -> workspace resolution (paths are workspace-scoped)
const owner = new Map<string, string>();             // `${kind}:${id}` -> workspaceId, learned from listings
const remember = (kind: string, id: string, ws: string) => owner.set(`${kind}:${id}`, ws);
onDrop(() => owner.clear());                         // sign-out / account change: forget what the previous user could see
export async function wsOf(kind: "projects" | "runtimes" | "conversations" | "jobs" | "runs", id: string): Promise<string> {
  const k = owner.get(`${kind}:${id}`);
  if (k) return k;
  for (const w of await myWorkspaces()) {
    const s = await getDoc(doc(db(), `workspaces/${w.id}/${kind}/${id}`)).catch(() => null);
    if (s?.exists()) { remember(kind, id, w.id); return w.id; }
  }
  throw new RouteError(404, "not_found", "not found");
}

// ------------------------------------------------------------------ live query helpers
function liveDocs(key: string, q: Query<DocumentData>): Promise<QueryDocumentSnapshot<DocumentData>[]> {
  return live(key, (emit, fail) => onSnapshot(q, (s) => emit(s.docs), fail));
}
function liveDoc(key: string, path: string): Promise<DocumentSnapshot<DocumentData>> {
  return live(key, (emit, fail) => onSnapshot(doc(db(), path), emit, fail));
}

// ------------------------------------------------------------------ views
type Role = "owner" | "admin" | "member" | "viewer";
async function myWorkspaces(): Promise<{ id: string; name: string; slug: string; role: Role }[]> {
  const me = uid();
  const rows = await liveDocs(`members:${me}`, query(collectionGroup(db(), "members"), where("uid", "==", me)));
  const out = [];
  for (const m of rows) {
    const ws = m.ref.parent.parent!.id;
    const w = await liveDoc(`ws:${ws}`, `workspaces/${ws}`).catch(() => null);
    if (w?.exists()) out.push({ id: ws, name: w.get("name"), slug: w.get("slug"), role: m.get("role") as Role });
  }
  return out.sort((a, b) => a.name.localeCompare(b.name));
}

function rtView(id: string, d: DocumentData, ws: string | null = null, run: DocumentData | null = null) {
  return { id, name: d.name, project_id: d.projectId, workspace_id: ws, is_mock: d.isMock === true, registered_at: iso(d.registeredAt), active_run_id: d.activeRunId ?? null, served_model: d.servedModel ?? null, tp: d.tp ?? null, pp: d.pp ?? null,
    max_model_len: d.maxModelLen ?? null, capabilities: d.capabilities ?? {}, binary_identity_reported: d.binaryIdentity ?? {},
    last_heartbeat_at: iso(d.lastHeartbeatAt), disabled: d.disabled === true, ...runtimeStatus(d, Date.now(), run) };
}
/** The run named by activeRunId (one listener per runtime). Unreadable or absent -> null: the heartbeat alone is then judged. */
async function activeRun(ws: string, d: DocumentData): Promise<DocumentData | null> {
  if (typeof d.activeRunId !== "string" || !d.activeRunId) return null;
  const s = await liveDoc(`run:${ws}:${d.activeRunId}`, `workspaces/${ws}/runs/${d.activeRunId}`).catch(() => null);
  return s?.exists() ? s.data()! : null;
}
async function rtViews(rows: QueryDocumentSnapshot<DocumentData>[], ws: string) {
  return Promise.all(rows.filter((r) => r.get("disabled") !== true).map(async (r) => rtView(r.id, r.data(), ws, await activeRun(ws, r.data()))));
}
async function runtimesOf(ws: string, project: string) {
  const rows = await liveDocs(`rts:${ws}:${project}`, query(collection(db(), `workspaces/${ws}/runtimes`), where("projectId", "==", project)));
  rows.forEach((r) => remember("runtimes", r.id, ws));
  return rtViews(rows, ws);
}
/** Every runtime of the workspace (all projects). Lets the console say "your runtime is online in project X" instead of "never connected". */
async function workspaceRuntimes(ws: string) {
  const rows = await liveDocs(`wsrts:${ws}`, query(collection(db(), `workspaces/${ws}/runtimes`)));
  rows.forEach((r) => remember("runtimes", r.id, ws));
  return rtViews(rows, ws);
}

/** Any Firestore/SDK error -> a categorised RouteError with a short message and bounded, sanitised technical details (never a raw URL dump). */
export function toRouteError(e: unknown): RouteError {
  if (e instanceof RouteError) return e;
  const c = classifyFirestoreError((e as { code?: string })?.code ?? "", (e as Error)?.message ?? "");
  return new RouteError(c.status, c.code, c.message, c.extra);
}
function fromFirestoreError(e: unknown): never { throw toRouteError(e); }
const errorView = (e: unknown) => { const r = toRouteError(e); return { status: r.status, code: r.code, message: r.message, extra: r.extra }; };

// ------------------------------------------------------------------ telemetry rows (flattened from bounded batch docs)
type Row = Record<string, unknown> & { captured_at: Date };
async function telemetryRows(ws: string, project: string, range: string) {
  const secs = RANGES[range];
  if (!secs) throw new RouteError(422, "invalid_range", `range must be one of ${Object.keys(RANGES).join(", ")}`);
  // fixed lower bound per listener: the listener then only pays for NEW batch docs while the page stays open.
  // limitToLast() is executed by the SDK as orderBy(lastAt DESC, __name__ DESC) + limit, so this query needs the composite index
  // telemetry(projectId ASC, lastAt DESC) - NOT only the ascending one (firebase/firestore.indexes.json; scripts/audit_firestore_indexes.py).
  const docs = await live<QueryDocumentSnapshot<DocumentData>[]>(`tele:${ws}:${project}:${range}`, (emit, fail) => onSnapshot(
    query(collection(db(), `workspaces/${ws}/telemetry`), where("projectId", "==", project), where("lastAt", ">=", Timestamp.fromMillis(Date.now() - secs * 1000)),
      orderBy("lastAt"), limitToLast(MAX_TELEMETRY_DOCS)), (s) => emit(s.docs), fail));
  return { docs, truncated: docs.length >= MAX_TELEMETRY_DOCS, since: new Date(Date.now() - secs * 1000), until: new Date() };
}
function flatten(docs: QueryDocumentSnapshot<DocumentData>[], kind: "gpu" | "vllm", since: Date, runtimeId?: string | null): Row[] {
  const rows: Row[] = [];
  for (const d of docs) {
    if (runtimeId && d.get("runtimeId") !== runtimeId) continue;
    for (const r of (d.get(kind) ?? []) as Record<string, unknown>[]) {
      const t = date(r.captured_at);
      if (t && t >= since) rows.push({ ...r, captured_at: t, runtime_id: d.get("runtimeId"), is_mock: d.get("isMock") === true });
    }
  }
  return rows.sort((a, b) => a.captured_at.getTime() - b.captured_at.getTime());
}
const provenance = (rows: Row[]) => { const mock = rows.filter((r) => r.is_mock).length; return { rows: rows.length, mock_rows: mock, measured_rows: rows.length - mock }; };

// ------------------------------------------------------------------ runtime credentials (Firebase runtime identities)
function b64url(s: string) { return btoa(String.fromCharCode(...new TextEncoder().encode(s))).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, ""); }
function randomSecret() { const a = new Uint8Array(32); crypto.getRandomValues(a); return btoa(String.fromCharCode(...a)).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, ""); }

async function issueIdentity(ws: string, project: string, runtimeId: string, isMock: boolean, days: number) {
  const sec = secondaryApp();
  const password = randomSecret();
  const email = `rt-${runtimeId.slice(0, 8)}-${crypto.randomUUID().slice(0, 8)}@runtimes.${firebaseConfig.authDomain ?? "enigma.invalid"}`;
  let newUid: string;
  try {
    newUid = (await createUserWithEmailAndPassword(getAuth(sec), email, password)).user.uid;
    await signOut(getAuth(sec));
  } finally { await deleteApp(sec).catch(() => {}); }
  const expires = new Date(Date.now() + days * 86400e3);
  const b = writeBatch(db());
  b.set(doc(db(), `runtimeIdentities/${newUid}`), { workspaceId: ws, projectId: project, runtimeId, isMock, label: `key-${newUid.slice(0, 8)}`,
    createdBy: uid(), createdAt: serverTimestamp(), expiresAt: Timestamp.fromDate(expires), revoked: false, revokedAt: null });
  b.set(doc(db(), `workspaces/${ws}/audit/${crypto.randomUUID()}`), { actor: uid(), action: "runtime.credential.issue", targetType: "runtime", targetId: runtimeId, meta: { identity: newUid.slice(0, 8) }, at: serverTimestamp() });
  await b.commit();
  const token = "efb1." + b64url(JSON.stringify({ k: firebaseConfig.apiKey, p: firebaseConfig.projectId, e: email, s: password, w: ws, j: project, r: runtimeId }));
  return { runtime_id: runtimeId, credential_id: newUid, token, prefix: newUid.slice(0, 8), expires_at: expires.toISOString() };
}
async function identities(ws: string, runtimeId: string) {
  return liveDocs(`idents:${ws}:${runtimeId}`, query(collection(db(), "runtimeIdentities"), where("workspaceId", "==", ws), where("runtimeId", "==", runtimeId)));
}
async function revokeAll(ws: string, runtimeId: string) {
  const rows = (await identities(ws, runtimeId)).filter((r) => r.get("revoked") === false);
  const b = writeBatch(db());
  for (const r of rows) b.update(r.ref, { revoked: true, revokedAt: serverTimestamp() });
  b.set(doc(db(), `workspaces/${ws}/audit/${crypto.randomUUID()}`), { actor: uid(), action: "runtime.credential.revoke", targetType: "runtime", targetId: runtimeId, meta: { count: rows.length }, at: serverTimestamp() });
  await b.commit();
  return rows.length;
}

// ------------------------------------------------------------------ router
export async function route(method: "GET" | "POST", path: string, body: Record<string, unknown> | undefined, headers: Record<string, string> = {}): Promise<unknown> {
  const [p, qs] = path.split("?");
  const params = new URLSearchParams(qs ?? "");
  const s = p.split("/");
  try {
    if (method === "GET" && p === "me") return { is_admin: false, uid: uid() };
    if (s[0] === "workspaces" && s[2] === "runtimes" && method === "GET") return { items: await workspaceRuntimes(s[1]) };
    if (p === "workspaces") {
      if (method === "GET") return { items: await myWorkspaces() };
      return await createWorkspace(String(body?.name ?? ""));
    }
    if (s[0] === "workspaces" && s[2] === "projects") {
      const ws = s[1];
      if (method === "GET") {
        const rows = await liveDocs(`projects:${ws}`, query(collection(db(), `workspaces/${ws}/projects`), orderBy("createdAt", "desc")));
        rows.forEach((r) => remember("projects", r.id, ws));
        return { items: rows.filter((r) => !r.get("archivedAt")).map((r) => ({ id: r.id, workspace_id: ws, name: r.get("name") })) };
      }
      const id = crypto.randomUUID();
      await writeBatch(db()).set(doc(db(), `workspaces/${ws}/projects/${id}`), { name: String(body?.name ?? "").trim().slice(0, 80), createdBy: uid(), createdAt: serverTimestamp(), archivedAt: null }).commit();
      remember("projects", id, ws);
      return { id, workspace_id: ws, name: body?.name };
    }
    if (s[0] === "projects") {
      const project = s[1]; const ws = await wsOf("projects", project);
      if (s[2] === "runtimes" && method === "GET") return { items: await runtimesOf(ws, project) };
      if (s[2] === "runtimes" && method === "POST") {
        const id = crypto.randomUUID(); const isMock = body?.is_mock === true; const me = uid();
        const prof = await getDoc(doc(db(), `users/${me}`));
        const made = Number(prof.get("runtimesCreated") ?? 0), cap = Number(prof.get("maxRuntimes") ?? 10);
        if (made >= cap) throw new RouteError(429, "runtime_limit", `Your account can create ${cap} runtimes. Ask the Enigma administrator for more.`);
        const b = writeBatch(db());
        b.set(doc(db(), `workspaces/${ws}/runtimes/${id}`), { projectId: project, name: String(body?.name ?? "").trim().slice(0, 80), isMock,
          servedModel: null, tp: null, pp: null, maxModelLen: null, capabilities: {}, binaryIdentity: {}, lastHeartbeatAt: null, registeredAt: null, disabled: false,
          activeRunId: null, createdBy: me, createdAt: serverTimestamp() });
        b.update(doc(db(), `users/${me}`), { runtimesCreated: made + 1, lastRuntimeWs: ws, lastRuntimeId: id });   // counted by the rules
        await b.commit();
        remember("runtimes", id, ws);
        const credential = await issueIdentity(ws, project, id, isMock, Number(body?.expires_days ?? 30));
        return { runtime: rtView(id, { projectId: project, name: body?.name, isMock }, ws), credential };
      }
      if (s[2] === "conversations" && method === "GET") {
        const rows = await liveDocs(`convs:${ws}:${project}`, query(collection(db(), `workspaces/${ws}/conversations`), where("projectId", "==", project), orderBy("updatedAt", "desc"), limit(50)));
        rows.forEach((r) => remember("conversations", r.id, ws));
        return { items: rows.map((r) => ({ id: r.id, title: r.get("title"), runtime_id: r.get("runtimeId") ?? null, updated_at: iso(r.get("updatedAt")) })) };
      }
      if (s[2] === "conversations" && method === "POST") {
        const id = crypto.randomUUID(); const rt = (body?.runtime_id as string | null) ?? null;
        await writeBatch(db()).set(doc(db(), `workspaces/${ws}/conversations/${id}`), { projectId: project, runtimeId: rt, title: String(body?.title ?? "New conversation").slice(0, 120) || "New conversation",
          createdBy: uid(), createdAt: serverTimestamp(), updatedAt: serverTimestamp() }).commit();
        remember("conversations", id, ws);
        return { id, title: body?.title ?? "New conversation", runtime_id: rt, updated_at: new Date().toISOString() };
      }
      if (s[2] === "metrics" && s[3] === "gpu") {
        const range = params.get("range") ?? "15m"; const rid = params.get("runtime_id"); const maxPoints = Math.min(600, Math.max(10, Number(params.get("max_points") ?? 240)));
        const { docs, truncated, since, until } = await telemetryRows(ws, project, range);
        const rows = flatten(docs, "gpu", since, rid);
        const latest: Record<string, unknown> = {}; const now = Date.now();
        for (const r of rows) latest[String(r.gpu_index)] = { ...Object.fromEntries(GPU_FIELDS.map((f) => [f, r[f] ?? null])), captured_at: r.captured_at.toISOString(),
          age_s: Math.round((now - r.captured_at.getTime()) / 100) / 10, gpu_uuid: r.gpu_uuid ?? null, is_mock: r.is_mock };
        return { since: since.toISOString(), until: until.toISOString(), range, truncated, provenance: provenance(rows), series: bucketGpu(rows, since, until, maxPoints), latest };
      }
      if (s[2] === "metrics" && s[3] === "vllm") {
        const range = params.get("range") ?? "15m"; const rid = params.get("runtime_id"); const maxPoints = Math.min(600, Math.max(10, Number(params.get("max_points") ?? 240)));
        const { docs, truncated, since, until } = await telemetryRows(ws, project, range);
        const rows = flatten(docs, "vllm", since, rid); const last = rows[rows.length - 1];
        return { since: since.toISOString(), until: until.toISOString(), range, truncated, provenance: provenance(rows), points: downsample(vllmPoints(rows), maxPoints),
          latest_age_s: last ? Math.round((Date.now() - last.captured_at.getTime()) / 100) / 10 : null,
          latest_cumulative: last ? { ttft: last.ttft_hist ?? null, e2e: last.e2e_hist ?? null, itl: last.itl_hist ?? null, request_success: last.request_success ?? null } : null };
      }
      if (s[2] === "overview") {
        const runtimes = await runtimesOf(ws, project);
        // A telemetry failure (e.g. a missing index) must not hide the runtimes: return them with a categorised telemetry error.
        let docs: QueryDocumentSnapshot<DocumentData>[] = []; let telemetry_error: ReturnType<typeof errorView> | null = null;
        try { ({ docs } = await telemetryRows(ws, project, "5m")); } catch (e) { telemetry_error = errorView(e); }
        const since = new Date(Date.now() - 300e3);
        const g = flatten(docs, "gpu", since), v = flatten(docs, "vllm", since);
        const latest = new Map<string, Row>(); for (const r of g) latest.set(`${r.runtime_id}|${r.gpu_index}`, r);
        const now = Date.now();
        return { runtimes, telemetry_error, provenance: provenance([...g, ...v]),
          gpus: [...latest.entries()].sort().map(([, r]) => ({ runtime_id: r.runtime_id, gpu_index: r.gpu_index, ...Object.fromEntries(GPU_FIELDS.map((f) => [f, r[f] ?? null])),
            captured_at: r.captured_at.toISOString(), is_mock: r.is_mock, age_s: Math.round((now - r.captured_at.getTime()) / 100) / 10 })),
          vllm_points: downsample(vllmPoints(v), 60) };
      }
      if (s[2] === "runs") {
        const rows = await liveDocs(`runs:${ws}:${project}`, query(collection(db(), `workspaces/${ws}/runs`), where("projectId", "==", project), orderBy("startedAt", "desc"), limit(50)));
        rows.forEach((r) => remember("runs", r.id, ws));
        return { items: rows.map((r) => runView(r.id, r.data())) };
      }
    }
    if (s[0] === "runs" && s[1]) {
      const run = s[1]; const ws = await wsOf("runs", run);
      const r = await liveDoc(`run:${ws}:${run}`, `workspaces/${ws}/runs/${run}`);
      if (!r.exists()) throw new RouteError(404, "not_found", "not found");
      const docs = await liveDocs(`runtele:${ws}:${run}`, query(collection(db(), `workspaces/${ws}/telemetry`), where("runId", "==", run), orderBy("firstAt"), limit(MAX_TELEMETRY_DOCS)));
      const g = flatten(docs, "gpu", new Date(0)), v = flatten(docs, "vllm", new Date(0));
      return { run: runView(run, r.data()!), summary: runSummary(g, v), provenance: provenance([...g, ...v]) };
    }
    if (s[0] === "runtimes" && s[1]) {
      const rt = s[1]; const ws = await wsOf("runtimes", rt);
      if (s[2] === "credentials") {
        const rows = await identities(ws, rt);
        return { items: rows.map((r) => ({ id: r.id, prefix: r.id.slice(0, 8), created_at: iso(r.get("createdAt")), expires_at: iso(r.get("expiresAt")), revoked_at: iso(r.get("revokedAt")), last_used_at: null }))
          .sort((a, b) => String(b.created_at).localeCompare(String(a.created_at))) };
      }
      const r = await getDoc(doc(db(), `workspaces/${ws}/runtimes/${rt}`));
      if (!r.exists()) throw new RouteError(404, "not_found", "not found");
      if (s[2] === "rotate") { await revokeAll(ws, rt); return await issueIdentity(ws, r.get("projectId"), rt, r.get("isMock") === true, Number(params.get("expires_days") ?? 30)); }
      if (s[2] === "revoke") return { revoked: await revokeAll(ws, rt) };
    }
    if (s[0] === "conversations" && s[1]) {
      const conv = s[1]; const ws = await wsOf("conversations", conv);
      if (s[2] === "messages") return { items: await messages(ws, conv) };
      if (s[2] === "jobs" && method === "POST") return await submitJob(ws, conv, body ?? {}, headers["Idempotency-Key"]);
    }
    if (s[0] === "jobs" && s[1]) {
      const job = s[1]; const ws = await wsOf("jobs", job);
      if (s[2] === "cancel") return await cancelJob(ws, job);
      return await jobView(ws, job, Number(params.get("after_seq") ?? 0));
    }
  } catch (e) { fromFirestoreError(e); }
  throw new RouteError(404, "not_found", `no route for ${method} ${p}`);
}

function runView(id: string, d: DocumentData) {
  return { id, runtime_id: d.runtimeId, kind: d.kind, is_mock: d.isMock === true, model: d.model ?? null, tp: d.tp ?? null, pp: d.pp ?? null,
    max_model_len: d.maxModelLen ?? null, status: d.status, started_at: iso(d.startedAt), ended_at: iso(d.endedAt) };
}

async function messages(ws: string, conv: string) {
  const rows = await liveDocs(`msgs:${ws}:${conv}`, query(collection(db(), `workspaces/${ws}/conversations/${conv}/messages`), orderBy("createdAt"), limitToLast(200)));
  return rows.map(messageView);
}
export function messageView(m: QueryDocumentSnapshot<DocumentData>) {
  return { id: m.id, role: m.get("role"), content: m.get("content"), job_id: m.get("jobId") ?? null, created_at: iso(m.get("createdAt")) ?? new Date().toISOString(), meta: m.get("meta") ?? {} };
}

/**
 * Public self-service onboarding: (1) the caller's own restricted profile, (2) one personal workspace + owner membership + slug + default
 * project + counter, in one atomic batch. Each step is idempotent and checked by the Security Rules; nothing here grants access to an
 * existing workspace.
 */
async function createWorkspace(name: string) {
  const me = uid(); const n = name.trim().slice(0, 80);
  if (!n) throw new RouteError(422, "invalid", "name is required");
  const user = auth().currentUser!;
  if (!user.email) throw new RouteError(422, "missing_email", "Your sign-in did not provide an email address, so Enigma cannot create your account.");
  // the rules read email_verified from the ID token: make sure the token reflects a verification done in another tab
  if (!(await user.getIdTokenResult()).claims.email_verified) { await user.reload(); await user.getIdToken(true); }
  if (!(await user.getIdTokenResult()).claims.email_verified) throw new RouteError(403, "email_unverified", "Verify your email address first, then try again.");
  let userDoc = await getDoc(doc(db(), `users/${me}`));
  const mine = (await getDocs(query(collectionGroup(db(), "members"), where("uid", "==", me)))).docs.map((m) => m.ref.parent.parent!.id);
  let d = onboardingDecision(userDoc.exists() ? (userDoc.data() as Profile) : null, mine);
  if (d.kind === "create_profile") {
    try { await setDoc(doc(db(), `users/${me}`), selfProfile(user.email, user.displayName, serverTimestamp())); }
    catch (e) { if ((e as { code?: string }).code === "permission-denied") throw new RouteError(403, "signup_denied", "Enigma could not create your profile. Verify your email and sign in again; runtime keys cannot sign up."); throw e; }
    userDoc = await getDoc(doc(db(), `users/${me}`));
    d = onboardingDecision(userDoc.data() as Profile, mine);
  }
  if (d.kind === "disabled") throw new RouteError(403, "account_disabled", "This account is disabled. Contact the Enigma administrator.");
  if (d.kind === "inactive") throw new RouteError(403, "account_inactive", "This account is not active. Contact the Enigma administrator.");
  if (d.kind === "limit_reached") throw new RouteError(409, "workspace_limit", "Your account already has its workspace. Ask an administrator for access to more.");
  if (d.kind === "existing_workspace") return { workspace: { id: d.workspaceId }, existing: true };
  const ws = crypto.randomUUID(); const proj = crypto.randomUUID();
  const slug = slugFor(n, crypto.randomUUID());
  const b = writeBatch(db());
  b.set(doc(db(), `workspaces/${ws}`), { name: n, slug, createdBy: me, createdAt: serverTimestamp() });
  b.set(doc(db(), `workspaces/${ws}/members/${me}`), { uid: me, role: "owner", createdAt: serverTimestamp() });
  b.set(doc(db(), `slugs/${slug}`), { workspaceId: ws });
  b.set(doc(db(), `workspaces/${ws}/projects/${proj}`), { name: "Default", createdBy: me, createdAt: serverTimestamp(), archivedAt: null });
  b.update(doc(db(), `users/${me}`), { ownedWorkspaces: Number(userDoc.get("ownedWorkspaces") ?? 0) + 1, lastWorkspaceId: ws });
  await b.commit();
  return { workspace: { id: ws, name: n, slug }, project: { id: proj, workspace_id: ws, name: "Default" } };
}

async function submitJob(ws: string, conv: string, body: Record<string, unknown>, idem?: string) {
  const me = uid();
  const content = String(body.content ?? ""); const maxTokens = Number(body.max_tokens ?? 256); const temperature = Number(body.temperature ?? 0.2);
  const runtimeId = String(body.runtime_id ?? "");
  if (!content || content.length > 16000) throw new RouteError(422, "prompt_too_long", "prompt must be 1-16000 characters");
  if (!idem || !/^[A-Za-z0-9_-]{8,128}$/.test(idem)) throw new RouteError(422, "idempotency_key", "missing idempotency key");
  // independent reads, together: one round trip instead of four
  const [existing, rt, convDoc, prof] = await Promise.all([
    getDoc(doc(db(), `workspaces/${ws}/jobs/${idem}`)).catch(() => null),
    getDoc(doc(db(), `workspaces/${ws}/runtimes/${runtimeId}`)),
    getDoc(doc(db(), `workspaces/${ws}/conversations/${conv}`)),
    getDoc(doc(db(), `users/${me}`)),
  ]);
  if (existing?.exists()) {
    if (existing.get("conversationId") !== conv) throw new RouteError(409, "idempotency_conflict", "idempotency key reused for another conversation");
    remember("jobs", idem, ws);
    return { job_id: idem, status: existing.get("status"), idempotent: true };
  }
  if (!rt.exists() || !convDoc.exists() || rt.get("projectId") !== convDoc.get("projectId") || rt.get("disabled")) throw new RouteError(404, "runtime_not_found", "runtime not found", { category: "runtime_not_found" });
  const st = runtimeStatus(rt.data(), Date.now(), await activeRun(ws, rt.data())).status;
  if (st !== "online" && st !== "stale") throw new RouteError(409, "runtime_offline", `runtime is ${st.replace("_", " ")}`, { runtime_status: st, category: "runtime_offline" });
  const maxLen = Number(rt.get("maxModelLen") ?? 2048);
  if (maxTokens >= maxLen / 2) throw new RouteError(422, "max_tokens_too_large", `max_tokens must be below half the context window (${maxLen})`);
  const budget = Math.max(0, (maxLen - maxTokens) * 3 - 200);
  if (content.length > budget) throw new RouteError(422, "prompt_too_long", "prompt too long for this model's context window", { char_budget: budget });
  // newest-first history within the character budget (current prompt always included), then restore order — as enigma_submit_job did
  const hist = (await messages(ws, conv)).filter((m) => m.role === "user" || m.role === "assistant").map((m) => ({ role: m.role as string, content: m.content as string }));
  hist.push({ role: "user", content });
  const picked: { role: string; content: string }[] = []; let used = 0;
  for (let i = hist.length - 1; i >= 0 && picked.length < 64; i--) { used += hist[i].content.length; if (used > budget && picked.length) break; picked.unshift(hist[i]); }
  const b = writeBatch(db());
  b.set(doc(db(), `workspaces/${ws}/jobs/${idem}`), {
    projectId: rt.get("projectId"), conversationId: conv, runtimeId, requestedBy: me, status: "pending",
    request: { messages: picked, maxTokens, temperature, model: rt.get("servedModel") ?? null },
    attempt: 0, maxAttempts: 2, leaseOwner: null, leaseExpiresAt: null, lastEventSeq: 0, eventCount: 0, textChars: 0, createdAt: serverTimestamp(),
    claimedAt: null, firstTokenAt: null, finishedAt: null, cancelRequestedAt: null, errorCode: null, errorMessage: null, result: null,
    assistantMessageId: null, userMessageId: `u_${idem}` });
  b.set(doc(db(), `workspaces/${ws}/conversations/${conv}/messages/u_${idem}`), { role: "user", content, jobId: idem, meta: {}, createdAt: serverTimestamp() });
  b.update(doc(db(), `workspaces/${ws}/conversations/${conv}`), { updatedAt: serverTimestamp(), runtimeId });
  const count = nextJobCount((prof.data() ?? {}) as { jobDay?: number; jobsToday?: number; maxJobsPerDay?: number });
  if (!count) throw new RouteError(429, "daily_limit", `You reached today's limit of ${prof.get("maxJobsPerDay") ?? 100} prompts. It resets at 00:00 UTC.`);
  b.update(doc(db(), `users/${me}`), { lastJobAt: serverTimestamp(), ...count });   // admission control, enforced by the rules
  try { await b.commit(); } catch (e) {
    if ((e as { code?: string }).code === "permission-denied") throw new RouteError(429, "rate_limited", "Please wait a couple of seconds between prompts (or you lack the member role, or today's limit was reached).");
    throw e;
  }
  remember("jobs", idem, ws);
  return { job_id: idem, status: "pending", idempotent: false, user_message_id: `u_${idem}` };
}

async function cancelJob(ws: string, job: string) {
  const j = await getDoc(doc(db(), `workspaces/${ws}/jobs/${job}`));
  if (!j.exists()) throw new RouteError(404, "not_found", "not found");
  const status = j.get("status");
  const b = writeBatch(db());
  if (status === "pending") b.update(j.ref, { status: "cancelled", finishedAt: serverTimestamp(), cancelRequestedAt: serverTimestamp() });
  else if (status === "claimed" || status === "running") b.update(j.ref, { status: "cancel_requested", cancelRequestedAt: serverTimestamp() });
  else return { status, idempotent: true };
  b.set(doc(db(), `workspaces/${ws}/audit/${crypto.randomUUID()}`), { actor: uid(), action: "job.cancel", targetType: "job", targetId: job, meta: { from: status }, at: serverTimestamp() });
  await b.commit();
  return { status: status === "pending" ? "cancelled" : "cancel_requested" };
}

async function jobView(ws: string, job: string, afterSeq: number) {
  const j = await liveDoc(`job:${ws}:${job}`, `workspaces/${ws}/jobs/${job}`);
  if (!j.exists()) throw new RouteError(404, "not_found", "not found");
  const d = j.data();
  // housekeeping without a server: a pending job past its deadline is marked expired by whoever looks at it (rules check the clock)
  if (d.status === "pending" && date(d.createdAt) && Date.now() - date(d.createdAt)!.getTime() > (JOB_DEADLINE_S + 5) * 1000) {
    await writeBatch(db()).update(j.ref, { status: "expired", finishedAt: serverTimestamp(), errorCode: "deadline", errorMessage: "job was not completed before its deadline" }).commit().catch(() => {});
  }
  const evDocs = await liveDocs(`ev:${ws}:${job}`, query(collection(db(), `workspaces/${ws}/jobs/${job}/events`), orderBy("firstSeq")));
  const events = evDocs.flatMap((e) => (e.get("events") ?? []) as { seq: number; kind: string; text: string | null }[])
    .filter((e) => e.seq > afterSeq).map((e) => ({ seq: e.seq, kind: e.kind, text: e.text ?? null }));
  const rt = await liveDoc(`rt:${ws}:${d.runtimeId}`, `workspaces/${ws}/runtimes/${d.runtimeId}`).catch(() => null);
  const result = d.result ? { ...d.result, text_sha256: d.result.textSha256 } : null;
  return { job_id: job, status: d.status, conversation_id: d.conversationId, runtime_id: d.runtimeId, attempt: d.attempt, created_at: iso(d.createdAt),
    first_token_at: iso(d.firstTokenAt), finished_at: iso(d.finishedAt), error_code: d.errorCode ?? null, error_message: d.errorMessage ?? null, result,
    assistant_message_id: d.assistantMessageId ?? null, last_event_seq: d.lastEventSeq, events,
    runtime_status: rt?.exists() ? runtimeStatus(rt.data()!, Date.now(), await activeRun(ws, rt.data()!)).status : null };
}
