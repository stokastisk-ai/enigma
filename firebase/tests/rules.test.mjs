// Firestore Security Rules tests (Emulator Suite). Project id uses the `demo-` prefix, so the emulator can never reach production.
// Run: firebase emulators:exec --only firestore --project demo-enigma "npm --prefix firebase run test:rules"
import { test, before, beforeEach, after } from "node:test";
import { readFileSync } from "node:fs";
import { createHash } from "node:crypto";
import { initializeTestEnvironment, assertFails, assertSucceeds } from "@firebase/rules-unit-testing";
import { doc, getDoc, getDocs, setDoc, updateDoc, deleteDoc, writeBatch, serverTimestamp, Timestamp, collection, collectionGroup, query, where } from "firebase/firestore";

const PROJECT = "demo-enigma";
let env;
const now = () => Date.now();
const ts = (ms) => Timestamp.fromMillis(ms);
const sha = (s) => createHash("sha256").update(s, "utf8").digest("hex");

const U = { owner: "uOwner", member: "uMember", viewer: "uViewer", outsider: "uOutsider", unverified: "uUnverified", unapproved: "uUnapproved", ownerB: "uOwnerB" };
const RT = { a: "rtUidA", b: "rtUidB", revoked: "rtUidRevoked", expired: "rtUidExpired", mock: "rtUidMock" };

function user(uid, verified = true) { return env.authenticatedContext(uid, { email: `${uid}@example.test`, email_verified: verified }).firestore(); }
function runtime(uid) { return env.authenticatedContext(uid, {}).firestore(); }
// a person signing in through one of the supported providers (token shaped like Firebase Auth's)
function human(uid, { verified = true, provider = "password", email = `${uid}@example.test` } = {}) {
  return env.authenticatedContext(uid, { email, email_verified: verified, firebase: { sign_in_provider: provider } }).firestore();
}
const DAY = () => Math.floor(Date.now() / 86400000);
const selfProfile = (email, over = {}) => ({ email, displayName: "New Person", betaApproved: true, disabled: false, selfService: true, ownedWorkspaces: 0,
  maxWorkspaces: 1, runtimesCreated: 0, maxRuntimes: 3, lastJobAt: null, jobDay: 0, jobsToday: 0, maxJobsPerDay: 100, createdAt: serverTimestamp(), ...over });
function onboardBatch(db, uid, ws, { slug = `s-${ws.toLowerCase()}`, owned = 1 } = {}) {
  const b = writeBatch(db);
  b.set(doc(db, `workspaces/${ws}`), { name: "Personal", slug, createdBy: uid, createdAt: serverTimestamp() });
  b.set(doc(db, `workspaces/${ws}/members/${uid}`), { uid, role: "owner", createdAt: serverTimestamp() });
  b.set(doc(db, `slugs/${slug}`), { workspaceId: ws });
  b.set(doc(db, `workspaces/${ws}/projects/p_${ws}`), { name: "Default", createdBy: uid, createdAt: serverTimestamp(), archivedAt: null });
  b.update(doc(db, `users/${uid}`), { ownedWorkspaces: owned, lastWorkspaceId: ws });
  return b;
}
function runtimeBatch(db, uid, ws, project, rtId, count, { counter = true } = {}) {
  const b = writeBatch(db);
  b.set(doc(db, `workspaces/${ws}/runtimes/${rtId}`), { projectId: project, name: "kaggle", isMock: false, servedModel: null, tp: null, pp: null, maxModelLen: null,
    capabilities: {}, binaryIdentity: {}, lastHeartbeatAt: null, registeredAt: null, disabled: false, activeRunId: null, createdBy: uid, createdAt: serverTimestamp() });
  if (counter) b.update(doc(db, `users/${uid}`), { runtimesCreated: count, lastRuntimeWs: ws, lastRuntimeId: rtId });
  return b;
}
const anon = () => env.unauthenticatedContext().firestore();

async function seed() {
  await env.withSecurityRulesDisabled(async (ctx) => {
    const db = ctx.firestore();
    const set = (p, d) => setDoc(doc(db, p), d);
    for (const u of [U.owner, U.member, U.viewer, U.outsider, U.unverified, U.ownerB])
      await set(`users/${u}`, { email: `${u}@example.test`, betaApproved: true, disabled: false, ownedWorkspaces: 1, maxWorkspaces: 5, lastJobAt: null });
    await set("workspaces/wsA", { name: "A", slug: "ws-a", createdBy: U.owner, createdAt: ts(now()) });
    await set("workspaces/wsB", { name: "B", slug: "ws-b", createdBy: U.ownerB, createdAt: ts(now()) });
    for (const [ws, uid, role] of [["wsA", U.owner, "owner"], ["wsA", U.member, "member"], ["wsA", U.viewer, "viewer"], ["wsA", U.unverified, "member"], ["wsA", U.unapproved, "member"], ["wsB", U.ownerB, "owner"]])
      await set(`workspaces/${ws}/members/${uid}`, { uid, role, createdAt: ts(now()) });
    await set("workspaces/wsA/projects/pA", { name: "Default", createdBy: U.owner, createdAt: ts(now()), archivedAt: null });
    await set("workspaces/wsB/projects/pB", { name: "Default", createdBy: U.ownerB, createdAt: ts(now()), archivedAt: null });
    const rt = (projectId, isMock = false) => ({ projectId, name: "kaggle", isMock, servedModel: null, tp: null, pp: null, maxModelLen: null, capabilities: {}, binaryIdentity: {},
      lastHeartbeatAt: null, registeredAt: null, disabled: false, activeRunId: null, createdBy: U.owner, createdAt: ts(now()) });
    await set("workspaces/wsA/runtimes/rtA", rt("pA"));
    await set("workspaces/wsA/runtimes/rtMock", rt("pA", true));
    await set("workspaces/wsB/runtimes/rtB", rt("pB"));
    const ident = (ws, project, rtId, extra = {}) => ({ workspaceId: ws, projectId: project, runtimeId: rtId, isMock: false, label: "k", createdBy: U.owner, createdAt: ts(now()),
      expiresAt: ts(now() + 86400e3), revoked: false, revokedAt: null, ...extra });
    await set(`runtimeIdentities/${RT.a}`, ident("wsA", "pA", "rtA"));
    await set(`runtimeIdentities/${RT.b}`, ident("wsB", "pB", "rtB"));
    await set(`runtimeIdentities/${RT.revoked}`, ident("wsA", "pA", "rtA", { revoked: true, revokedAt: ts(now()) }));
    await set(`runtimeIdentities/${RT.expired}`, ident("wsA", "pA", "rtA", { expiresAt: ts(now() - 1000) }));
    await set(`runtimeIdentities/${RT.mock}`, ident("wsA", "pA", "rtMock", { isMock: true }));
    await set("workspaces/wsA/conversations/cA", { projectId: "pA", runtimeId: "rtA", title: "t", createdBy: U.owner, createdAt: ts(now()), updatedAt: ts(now()) });
    await set("workspaces/wsB/conversations/cB", { projectId: "pB", runtimeId: "rtB", title: "t", createdBy: U.ownerB, createdAt: ts(now()), updatedAt: ts(now()) });
    await set("workspaces/wsA/runs/runA", { projectId: "pA", runtimeId: "rtA", kind: "session", isMock: false, model: "m", tp: 1, pp: 1, maxModelLen: 2048, status: "active", startedAt: ts(now()), endedAt: null, summary: {} });
  });
}

// a job exactly as the browser submits it, plus its companion writes, in one batch
function submitBatch(db, uid, jobId, { ws = "wsA", conv = "cA", runtimeId = "rtA", projectId = "pA", maxTokens = 64, content = "hello", jobsToday = 1 } = {}) {
  const b = writeBatch(db);
  b.set(doc(db, `workspaces/${ws}/jobs/${jobId}`), {
    projectId, conversationId: conv, runtimeId, requestedBy: uid, status: "pending",
    request: { messages: [{ role: "user", content }], maxTokens, temperature: 0.2, model: null },
    attempt: 0, maxAttempts: 2, leaseOwner: null, leaseExpiresAt: null, lastEventSeq: 0, eventCount: 0, textChars: 0, createdAt: serverTimestamp(),
    claimedAt: null, firstTokenAt: null, finishedAt: null, cancelRequestedAt: null, errorCode: null, errorMessage: null, result: null,
    assistantMessageId: null, userMessageId: `u_${jobId}`,
  });
  b.set(doc(db, `workspaces/${ws}/conversations/${conv}/messages/u_${jobId}`), { role: "user", content, jobId, meta: {}, createdAt: serverTimestamp() });
  b.update(doc(db, `workspaces/${ws}/conversations/${conv}`), { updatedAt: serverTimestamp(), runtimeId });
  b.update(doc(db, `users/${uid}`), { lastJobAt: serverTimestamp(), jobDay: DAY(), jobsToday });
  return b;
}

async function seedJob(id, over = {}) {
  await env.withSecurityRulesDisabled(async (ctx) => {
    await setDoc(doc(ctx.firestore(), `workspaces/wsA/jobs/${id}`), {
      projectId: "pA", conversationId: "cA", runtimeId: "rtA", requestedBy: U.member, status: "pending",
      request: { messages: [{ role: "user", content: "hi" }], maxTokens: 16, temperature: 0, model: null },
      attempt: 0, maxAttempts: 2, leaseOwner: null, leaseExpiresAt: null, lastEventSeq: 0, eventCount: 0, textChars: 0, createdAt: ts(now()),
      claimedAt: null, firstTokenAt: null, finishedAt: null, cancelRequestedAt: null, errorCode: null, errorMessage: null, result: null,
      assistantMessageId: null, userMessageId: `u_${id}`, ...over });
  });
}
const lease = (s = 30) => ts(now() + s * 1000);
const claimUpdate = (attempt, owner = "inst-1") => ({ status: "claimed", attempt, leaseOwner: owner, leaseExpiresAt: lease(), claimedAt: serverTimestamp(), firstTokenAt: null });
function appendBatch(db, jobId, { firstSeq, lastSeq, attempt, owner = "inst-1", prevStatus = "claimed", eventCount, text = "x", firstToken = true }) {
  const b = writeBatch(db);
  const events = []; for (let s = firstSeq; s <= lastSeq; s++) events.push({ seq: s, kind: "delta", text, chunkCount: 1 });
  b.set(doc(db, `workspaces/wsA/jobs/${jobId}/events/${firstSeq}`), { firstSeq, lastSeq, attempt, events, receivedAt: serverTimestamp() });
  const upd = { lastEventSeq: lastSeq, eventCount, textChars: eventCount * text.length, status: prevStatus === "cancel_requested" ? "cancel_requested" : "running", leaseExpiresAt: lease(), leaseOwner: owner };
  if (firstToken) upd.firstTokenAt = serverTimestamp();
  b.update(doc(db, `workspaces/wsA/jobs/${jobId}`), upd);
  return b;
}

before(async () => {
  env = await initializeTestEnvironment({ projectId: PROJECT, firestore: { rules: readFileSync(new URL("../firestore.rules", import.meta.url), "utf8") } });
});
beforeEach(async () => { await env.clearFirestore(); await seed(); });
after(async () => { await env?.cleanup(); });

// ------------------------------------------------------------------ identity / tenancy
test("unauthenticated identities are denied everywhere", async () => {
  for (const p of ["workspaces/wsA", "workspaces/wsA/projects/pA", "workspaces/wsA/runtimes/rtA", "users/uOwner", `runtimeIdentities/${RT.a}`, "workspaces/wsA/conversations/cA"])
    await assertFails(getDoc(doc(anon(), p)));
  await assertFails(setDoc(doc(anon(), "workspaces/wsX"), { name: "x" }));
});

test("members read their workspace; cross-tenant reads are denied", async () => {
  await assertSucceeds(getDoc(doc(user(U.member), "workspaces/wsA")));
  await assertSucceeds(getDoc(doc(user(U.viewer), "workspaces/wsA/conversations/cA")));
  await assertFails(getDoc(doc(user(U.member), "workspaces/wsB")));
  await assertFails(getDoc(doc(user(U.member), "workspaces/wsB/conversations/cB")));
  await assertFails(getDoc(doc(user(U.outsider), "workspaces/wsA")));
  await assertFails(getDoc(doc(user(U.ownerB), "workspaces/wsA/runtimes/rtA")));
});

test("unverified email or unapproved (no beta profile) users are denied despite a membership row", async () => {
  await assertFails(getDoc(doc(user(U.unverified, false), "workspaces/wsA")));
  await assertFails(getDoc(doc(user(U.unapproved), "workspaces/wsA")));
});

test("a disabled user profile loses access immediately", async () => {
  await env.withSecurityRulesDisabled((ctx) => updateDoc(doc(ctx.firestore(), `users/${U.member}`), { disabled: true }));
  await assertFails(getDoc(doc(user(U.member), "workspaces/wsA")));
});

test("users cannot approve themselves, escalate roles, or join other workspaces", async () => {
  await assertFails(updateDoc(doc(user(U.outsider), `users/${U.outsider}`), { betaApproved: true }));
  await assertFails(setDoc(doc(user(U.unapproved), `users/${U.unapproved}`), { betaApproved: true }));
  await assertFails(updateDoc(doc(user(U.member), `workspaces/wsA/members/${U.member}`), { role: "owner" }));
  await assertFails(setDoc(doc(user(U.outsider), `workspaces/wsA/members/${U.outsider}`), { uid: U.outsider, role: "viewer", createdAt: serverTimestamp() }));
  await assertFails(setDoc(doc(user(U.member), `workspaces/wsB/members/${U.member}`), { uid: U.member, role: "owner", createdAt: serverTimestamp() }));
  await assertFails(deleteDoc(doc(user(U.owner), `workspaces/wsA/members/${U.member}`)));
});

test("my-workspaces collection-group query is limited to the caller's own rows", async () => {
  const db = user(U.member);
  await assertSucceeds(getDocs(query(collectionGroup(db, "members"), where("uid", "==", U.member))));
  await assertFails(getDocs(collectionGroup(db, "members")));
});

test("onboarding: an approved user creates a workspace atomically; slug squatting and counter abuse are denied", async () => {
  const db = user(U.outsider);
  const b = writeBatch(db);
  b.set(doc(db, "workspaces/wsNew"), { name: "New", slug: "new-ws", createdBy: U.outsider, createdAt: serverTimestamp() });
  b.set(doc(db, `workspaces/wsNew/members/${U.outsider}`), { uid: U.outsider, role: "owner", createdAt: serverTimestamp() });
  b.set(doc(db, "slugs/new-ws"), { workspaceId: "wsNew" });
  b.set(doc(db, "workspaces/wsNew/projects/pNew"), { name: "Default", createdBy: U.outsider, createdAt: serverTimestamp(), archivedAt: null });
  b.update(doc(db, `users/${U.outsider}`), { ownedWorkspaces: 2, lastWorkspaceId: "wsNew" });
  await assertSucceeds(b.commit());
  // slug alone / counter alone
  await assertFails(setDoc(doc(db, "slugs/other"), { workspaceId: "wsA" }));
  await assertFails(updateDoc(doc(db, `users/${U.outsider}`), { ownedWorkspaces: 0, lastWorkspaceId: "wsZ" }));
  // an unapproved account cannot onboard
  const d2 = user(U.unapproved); const b2 = writeBatch(d2);
  b2.set(doc(d2, "workspaces/wsN2"), { name: "N", slug: "n2", createdBy: U.unapproved, createdAt: serverTimestamp() });
  b2.set(doc(d2, `workspaces/wsN2/members/${U.unapproved}`), { uid: U.unapproved, role: "owner", createdAt: serverTimestamp() });
  b2.set(doc(d2, "slugs/n2"), { workspaceId: "wsN2" });
  await assertFails(b2.commit());
});

test("slugs are write-once reservations: no client can read or list them, and a taken slug cannot be reused", async () => {
  await assertSucceeds(onboardBatch(user(U.outsider), U.outsider, "wsOne", { slug: "taken-slug", owned: 2 }).commit());
  for (const db of [user(U.outsider), user(U.owner), runtime(RT.a), anon()]) {
    await assertFails(getDoc(doc(db, "slugs/taken-slug")));
    await assertFails(getDocs(collection(db, "slugs")));
  }
  await assertFails(onboardBatch(user(U.owner), U.owner, "wsTwo", { slug: "taken-slug", owned: 2 }).commit());
});

// ------------------------------------------------------------------ runtime identities
test("a binding written by an admin cannot block a person's onboarding or name an existing user", async () => {
  const bind = (uid) => setDoc(doc(user(U.owner), `runtimeIdentities/${uid}`), { workspaceId: "wsA", projectId: "pA", runtimeId: "rtA", isMock: false, label: "x",
    createdBy: U.owner, createdAt: serverTimestamp(), expiresAt: ts(now() + 86400e3), revoked: false, revokedAt: null });
  await assertFails(bind(U.member));
  await assertSucceeds(bind("uVictim"));
  await assertSucceeds(setDoc(doc(human("uVictim"), "users/uVictim"), selfProfile("uVictim@example.test")));
});

test("only workspace admins bind runtime identities; revocation is one-way", async () => {
  const mk = (db, by) => setDoc(doc(db, "runtimeIdentities/newRt"), { workspaceId: "wsA", projectId: "pA", runtimeId: "rtA", isMock: false, label: "k2",
    createdBy: by, createdAt: serverTimestamp(), expiresAt: ts(now() + 30 * 86400e3), revoked: false, revokedAt: null });
  await assertFails(mk(user(U.member), U.member));
  await assertFails(mk(user(U.ownerB), U.ownerB));
  await assertSucceeds(mk(user(U.owner), U.owner));
  await assertFails(setDoc(doc(user(U.owner), `runtimeIdentities/${U.owner}`), { workspaceId: "wsA", projectId: "pA", runtimeId: "rtA", isMock: false, label: "self",
    createdBy: U.owner, createdAt: serverTimestamp(), expiresAt: ts(now() + 86400e3), revoked: false, revokedAt: null }));
  await assertFails(updateDoc(doc(user(U.member), "runtimeIdentities/newRt"), { revoked: true, revokedAt: serverTimestamp() }));
  await assertSucceeds(updateDoc(doc(user(U.owner), "runtimeIdentities/newRt"), { revoked: true, revokedAt: serverTimestamp() }));
  await assertFails(updateDoc(doc(user(U.owner), "runtimeIdentities/newRt"), { revoked: false, revokedAt: null }));
  await assertFails(updateDoc(doc(runtime("newRt"), "runtimeIdentities/newRt"), { revoked: false }));
});

test("runtime identities: own record readable, revoked/expired/foreign runtimes are denied", async () => {
  await assertSucceeds(getDoc(doc(runtime(RT.a), `runtimeIdentities/${RT.a}`)));
  await assertSucceeds(getDoc(doc(runtime(RT.a), "workspaces/wsA/runtimes/rtA")));
  await assertFails(getDoc(doc(runtime(RT.a), "workspaces/wsA/conversations/cA")));      // runtimes never read chat history
  await assertFails(getDoc(doc(runtime(RT.b), "workspaces/wsA/runtimes/rtA")));
  await assertFails(getDoc(doc(runtime(RT.revoked), "workspaces/wsA/runtimes/rtA")));
  await assertFails(getDoc(doc(runtime(RT.expired), "workspaces/wsA/runtimes/rtA")));
  await assertFails(updateDoc(doc(runtime(RT.revoked), "workspaces/wsA/runtimes/rtA"), { lastHeartbeatAt: serverTimestamp() }));
  await assertSucceeds(updateDoc(doc(runtime(RT.a), "workspaces/wsA/runtimes/rtA"), { lastHeartbeatAt: serverTimestamp() }));
  await assertFails(updateDoc(doc(runtime(RT.a), "workspaces/wsA/runtimes/rtA"), { disabled: true }));
  await assertFails(updateDoc(doc(runtime(RT.a), "workspaces/wsA/runtimes/rtA"), { lastHeartbeatAt: ts(now() + 3600e3) }));
});

test("a disabled runtime is rejected even with a valid identity", async () => {
  await assertSucceeds(updateDoc(doc(user(U.owner), "workspaces/wsA/runtimes/rtA"), { disabled: true }));
  await assertFails(updateDoc(doc(runtime(RT.a), "workspaces/wsA/runtimes/rtA"), { lastHeartbeatAt: serverTimestamp() }));
  await assertFails(updateDoc(doc(user(U.owner), "workspaces/wsA/runtimes/rtA"), { disabled: false }));
});

// ------------------------------------------------------------------ submit
test("submit: member succeeds atomically; viewer, cross-tenant, malformed and unthrottled submits are denied", async () => {
  await assertSucceeds(submitBatch(user(U.member), U.member, "job-0001").commit());
  await assertFails(submitBatch(user(U.member), U.member, "job-0002").commit());              // < 2 s throttle
  await assertFails(submitBatch(user(U.viewer), U.viewer, "job-0003").commit());
  await assertFails(submitBatch(user(U.owner), U.owner, "job-0004", { maxTokens: 9999 }).commit());
  await assertFails(submitBatch(user(U.owner), U.owner, "job-0005", { runtimeId: "rtB" }).commit());
  await assertFails(submitBatch(user(U.ownerB), U.ownerB, "job-0006").commit());             // wsA job from wsB owner
  await assertFails(submitBatch(user(U.owner), U.owner, "job-0001").commit());               // idempotency: existing id cannot be re-created
  const db = user(U.owner);                                                                    // job without its message / throttle stamp
  await assertFails(setDoc(doc(db, "workspaces/wsA/jobs/job-0007"), { projectId: "pA", conversationId: "cA", runtimeId: "rtA", requestedBy: U.owner, status: "succeeded" }));
});

// ------------------------------------------------------------------ claim / lease fencing
test("claim: only the addressed runtime; attempt is the fencing token", async () => {
  await seedJob("j1");
  await assertFails(updateDoc(doc(runtime(RT.b), "workspaces/wsA/jobs/j1"), claimUpdate(1)));
  await assertFails(updateDoc(doc(runtime(RT.revoked), "workspaces/wsA/jobs/j1"), claimUpdate(1)));
  await assertFails(updateDoc(doc(runtime(RT.mock), "workspaces/wsA/jobs/j1"), claimUpdate(1)));
  await assertFails(updateDoc(doc(user(U.owner), "workspaces/wsA/jobs/j1"), claimUpdate(1)));
  await assertFails(updateDoc(doc(runtime(RT.a), "workspaces/wsA/jobs/j1"), claimUpdate(2)));
  await assertFails(updateDoc(doc(runtime(RT.a), "workspaces/wsA/jobs/j1"), { ...claimUpdate(1), leaseExpiresAt: lease(3600) }));
  await assertSucceeds(updateDoc(doc(runtime(RT.a), "workspaces/wsA/jobs/j1"), claimUpdate(1)));
  await assertFails(updateDoc(doc(runtime(RT.a), "workspaces/wsA/jobs/j1"), claimUpdate(2, "inst-2")));     // lease still live
});

test("claim: past-deadline jobs cannot be claimed; expiry is recorded instead", async () => {
  await seedJob("jOld", { createdAt: ts(now() - 11 * 60e3) });
  await assertFails(updateDoc(doc(runtime(RT.a), "workspaces/wsA/jobs/jOld"), claimUpdate(1)));
  await assertSucceeds(updateDoc(doc(runtime(RT.a), "workspaces/wsA/jobs/jOld"), { status: "expired", finishedAt: serverTimestamp(), errorCode: "deadline", errorMessage: "job was not completed before its deadline" }));
});

test("stale worker is rejected after its lease expired and the job was re-claimed", async () => {
  await seedJob("j2", { status: "running", attempt: 1, leaseOwner: "inst-1", leaseExpiresAt: ts(now() - 5000), lastEventSeq: 1, eventCount: 1, textChars: 1, claimedAt: ts(now() - 60e3) });
  await env.withSecurityRulesDisabled((ctx) => setDoc(doc(ctx.firestore(), "workspaces/wsA/jobs/j2/events/1"), { firstSeq: 1, lastSeq: 1, attempt: 1, events: [{ seq: 1, kind: "delta", text: "x" }], receivedAt: ts(now()) }));
  // old worker cannot append with its expired lease
  await assertFails(appendBatch(runtime(RT.a), "j2", { firstSeq: 2, lastSeq: 2, attempt: 1, eventCount: 2, firstToken: false }).commit());
  // a new worker re-claims (attempt 2)
  await assertSucceeds(updateDoc(doc(runtime(RT.a), "workspaces/wsA/jobs/j2"), claimUpdate(2, "inst-2")));
  // old worker (attempt 1 / inst-1) is fenced out even though a lease exists again
  await assertFails(appendBatch(runtime(RT.a), "j2", { firstSeq: 2, lastSeq: 2, attempt: 1, eventCount: 2, firstToken: false }).commit());
  await assertFails(updateDoc(doc(runtime(RT.a), "workspaces/wsA/jobs/j2"), { status: "failed", finishedAt: serverTimestamp(), errorCode: "x", errorMessage: null, leaseExpiresAt: null, leaseOwner: "inst-1" }));
  // new worker continues from lastEventSeq + 1
  await assertSucceeds(appendBatch(runtime(RT.a), "j2", { firstSeq: 2, lastSeq: 3, attempt: 2, owner: "inst-2", eventCount: 3 }).commit());
});

test("lease expiry with no attempts left fails the job (any authorised party)", async () => {
  await seedJob("j3", { status: "running", attempt: 2, leaseOwner: "inst-1", leaseExpiresAt: ts(now() - 1000) });
  await assertFails(updateDoc(doc(runtime(RT.a), "workspaces/wsA/jobs/j3"), claimUpdate(3)));
  await assertSucceeds(updateDoc(doc(user(U.member), "workspaces/wsA/jobs/j3"), { status: "failed", finishedAt: serverTimestamp(), errorCode: "lease_expired", errorMessage: "runtime stopped responding and no attempts remain", leaseExpiresAt: null }));
});

// ------------------------------------------------------------------ ordered events
test("events: contiguous batches accepted; gaps, duplicates, oversize and foreign writers rejected", async () => {
  await seedJob("j4", { status: "claimed", attempt: 1, leaseOwner: "inst-1", leaseExpiresAt: lease(), claimedAt: ts(now()) });
  const rt = runtime(RT.a);
  await assertFails(appendBatch(rt, "j4", { firstSeq: 2, lastSeq: 2, attempt: 1, eventCount: 2 }).commit());            // gap
  await assertFails(appendBatch(runtime(RT.b), "j4", { firstSeq: 1, lastSeq: 1, attempt: 1, eventCount: 1 }).commit()); // other runtime
  await assertFails(appendBatch(rt, "j4", { firstSeq: 1, lastSeq: 1, attempt: 1, owner: "inst-9", eventCount: 1 }).commit()); // other owner
  await assertFails(appendBatch(rt, "j4", { firstSeq: 1, lastSeq: 3, attempt: 1, eventCount: 2 }).commit());            // wrong count
  await assertSucceeds(appendBatch(rt, "j4", { firstSeq: 1, lastSeq: 3, attempt: 1, eventCount: 3 }).commit());
  await assertFails(appendBatch(rt, "j4", { firstSeq: 1, lastSeq: 3, attempt: 1, eventCount: 6, prevStatus: "running", firstToken: false }).commit()); // duplicate
  await assertFails(appendBatch(rt, "j4", { firstSeq: 4, lastSeq: 4, attempt: 1, eventCount: 4, prevStatus: "running", firstToken: true }).commit()); // firstTokenAt rewrite
  await assertSucceeds(appendBatch(rt, "j4", { firstSeq: 4, lastSeq: 4, attempt: 1, eventCount: 4, prevStatus: "running", firstToken: false }).commit());
  await assertFails(appendBatch(rt, "j4", { firstSeq: 5, lastSeq: 70, attempt: 1, eventCount: 70, prevStatus: "running", firstToken: false }).commit()); // > 64 per batch
  await assertFails(setDoc(doc(rt, "workspaces/wsA/jobs/j4/events/5"), { firstSeq: 5, lastSeq: 5, attempt: 1, events: [{}], receivedAt: serverTimestamp() })); // event without job update
  await assertFails(updateDoc(doc(rt, "workspaces/wsA/jobs/j4/events/1"), { events: [] }));                             // immutable
  await assertSucceeds(getDocs(collection(user(U.viewer), "workspaces/wsA/jobs/j4/events")));
  await assertFails(getDocs(collection(user(U.ownerB), "workspaces/wsA/jobs/j4/events")));
});

// ------------------------------------------------------------------ completion / terminal immutability
async function runningJob(id, text = "Hello world") {
  await seedJob(id, { status: "running", attempt: 1, leaseOwner: "inst-1", leaseExpiresAt: lease(), lastEventSeq: 1, eventCount: 1, textChars: text.length, claimedAt: ts(now()), firstTokenAt: ts(now()) });
}
function completeBatch(db, id, { text = "Hello world", hash = sha(text), finalSeq = 1, owner = "inst-1" } = {}) {
  const b = writeBatch(db);
  b.set(doc(db, `workspaces/wsA/conversations/cA/messages/a_${id}`), { role: "assistant", content: text, jobId: id, meta: { measured: { e2e_ms: 10 }, runtimeId: "rtA" }, createdAt: serverTimestamp() });
  b.update(doc(db, `workspaces/wsA/jobs/${id}`), { status: "succeeded", finishedAt: serverTimestamp(), leaseExpiresAt: null, assistantMessageId: `a_${id}`, leaseOwner: owner,
    result: { finalSeq, textSha256: hash, e2e_ms: 10 } });
  return b;
}

test("complete: text hash and final sequence are verified; terminal state is immutable", async () => {
  await runningJob("j5");
  await assertFails(completeBatch(runtime(RT.a), "j5", { hash: sha("tampered") }).commit());
  await assertFails(completeBatch(runtime(RT.a), "j5", { finalSeq: 2 }).commit());
  await assertFails(completeBatch(runtime(RT.a), "j5", { owner: "inst-2" }).commit());
  await assertFails(completeBatch(runtime(RT.b), "j5").commit());
  await assertSucceeds(completeBatch(runtime(RT.a), "j5").commit());
  for (const upd of [{ status: "running" }, { status: "failed", finishedAt: serverTimestamp(), errorCode: "x", errorMessage: null, leaseExpiresAt: null }])
    await assertFails(updateDoc(doc(runtime(RT.a), "workspaces/wsA/jobs/j5"), upd));
  await assertFails(updateDoc(doc(user(U.owner), "workspaces/wsA/jobs/j5"), { status: "cancelled", finishedAt: serverTimestamp(), cancelRequestedAt: serverTimestamp() }));
  await assertFails(updateDoc(doc(runtime(RT.a), "workspaces/wsA/conversations/cA/messages/a_j5"), { content: "changed" }));
  await assertFails(deleteDoc(doc(user(U.owner), "workspaces/wsA/jobs/j5")));
});

test("users cannot forge assistant messages", async () => {
  await runningJob("j6");
  await assertFails(completeBatch(user(U.owner), "j6").commit());
  await assertFails(setDoc(doc(user(U.owner), "workspaces/wsA/conversations/cA/messages/a_j6"), { role: "assistant", content: "x", jobId: "j6", meta: {}, createdAt: serverTimestamp() }));
});

// ------------------------------------------------------------------ cancel / fail
test("cancellation: pending -> cancelled by member; running -> cancel_requested -> ack by runtime with partial text", async () => {
  await seedJob("j7");
  await assertFails(updateDoc(doc(user(U.viewer), "workspaces/wsA/jobs/j7"), { status: "cancelled", finishedAt: serverTimestamp(), cancelRequestedAt: serverTimestamp() }));
  await assertSucceeds(updateDoc(doc(user(U.member), "workspaces/wsA/jobs/j7"), { status: "cancelled", finishedAt: serverTimestamp(), cancelRequestedAt: serverTimestamp() }));
  await runningJob("j8", "partial");
  await assertSucceeds(updateDoc(doc(user(U.member), "workspaces/wsA/jobs/j8"), { status: "cancel_requested", cancelRequestedAt: serverTimestamp() }));
  const db = runtime(RT.a); const b = writeBatch(db);
  b.set(doc(db, "workspaces/wsA/conversations/cA/messages/a_j8"), { role: "assistant", content: "partial", jobId: "j8", meta: { cancelled: true }, createdAt: serverTimestamp() });
  b.update(doc(db, "workspaces/wsA/jobs/j8"), { status: "cancelled", finishedAt: serverTimestamp(), leaseExpiresAt: null, assistantMessageId: "a_j8" });
  await assertSucceeds(b.commit());
});

test("fail: retryable re-queues while attempts remain; final failure is terminal", async () => {
  await runningJob("j9");
  await assertSucceeds(updateDoc(doc(runtime(RT.a), "workspaces/wsA/jobs/j9"), { status: "pending", leaseExpiresAt: null, errorCode: "upstream_503", errorMessage: "model server error (HTTP 503)" }));
  await assertSucceeds(updateDoc(doc(runtime(RT.a), "workspaces/wsA/jobs/j9"), claimUpdate(2, "inst-2")));
  await assertFails(updateDoc(doc(runtime(RT.a), "workspaces/wsA/jobs/j9"), { status: "pending", leaseExpiresAt: null, errorCode: "upstream_503", errorMessage: null }));
  await assertSucceeds(updateDoc(doc(runtime(RT.a), "workspaces/wsA/jobs/j9"), { status: "failed", finishedAt: serverTimestamp(), errorCode: "upstream_503", errorMessage: null, leaseExpiresAt: null }));
});

// ------------------------------------------------------------------ telemetry / runs / diagnostics / audit
const telemetryDoc = (over = {}) => ({ projectId: "pA", runtimeId: "rtA", runId: "runA", batchId: "batch0001", isMock: false, firstAt: ts(now() - 30e3), lastAt: ts(now()),
  gpu: [{ capturedAt: ts(now()), gpuIndex: 0, utilGpuPct: 50 }], vllm: [], receivedAt: serverTimestamp(), ...over });

test("telemetry: own runtime only, bounded, timestamp-checked, mock-consistent, duplicate batch rejected", async () => {
  const rt = runtime(RT.a);
  await assertSucceeds(setDoc(doc(rt, "workspaces/wsA/telemetry/rtA_batch0001"), telemetryDoc()));
  await assertFails(setDoc(doc(rt, "workspaces/wsA/telemetry/rtA_batch0001"), telemetryDoc()));                     // duplicate
  await assertFails(setDoc(doc(rt, "workspaces/wsA/telemetry/rtA_batch0002"), telemetryDoc({ batchId: "batch0002", isMock: true })));
  await assertFails(setDoc(doc(rt, "workspaces/wsA/telemetry/rtA_batch0003"), telemetryDoc({ batchId: "batch0003", projectId: "pB" })));
  await assertFails(setDoc(doc(rt, "workspaces/wsA/telemetry/rtA_batch0004"), telemetryDoc({ batchId: "batch0004", lastAt: ts(now() + 3600e3) })));
  await assertFails(setDoc(doc(rt, "workspaces/wsA/telemetry/rtA_batch0005"), telemetryDoc({ batchId: "batch0005", gpu: new Array(601).fill({ gpuIndex: 0 }) })));
  await assertFails(setDoc(doc(runtime(RT.b), "workspaces/wsA/telemetry/rtA_batch0006"), telemetryDoc({ batchId: "batch0006" })));
  await assertFails(setDoc(doc(user(U.owner), "workspaces/wsA/telemetry/rtA_batch0007"), telemetryDoc({ batchId: "batch0007" })));
  await assertSucceeds(getDocs(query(collection(user(U.viewer), "workspaces/wsA/telemetry"), where("projectId", "==", "pA"))));
  await assertFails(getDocs(collection(runtime(RT.a), "workspaces/wsA/telemetry")));            // unconstrained query
  await assertSucceeds(getDoc(doc(runtime(RT.a), "workspaces/wsA/telemetry/rtA_batch0001")));    // own batch
  await assertFails(getDoc(doc(runtime(RT.b), "workspaces/wsA/telemetry/rtA_batch0001")));
});

test("register: run + runtime update in one batch; runs end only by their runtime", async () => {
  const db = runtime(RT.a); const b = writeBatch(db);
  b.set(doc(db, "workspaces/wsA/runs/run2"), { projectId: "pA", runtimeId: "rtA", kind: "session", isMock: false, model: "Qwen/Qwen2.5-0.5B-Instruct", tp: 1, pp: 1, maxModelLen: 2048, status: "active", startedAt: serverTimestamp(), endedAt: null, summary: {} });
  b.update(doc(db, "workspaces/wsA/runtimes/rtA"), { servedModel: "Qwen/Qwen2.5-0.5B-Instruct", tp: 1, pp: 1, maxModelLen: 2048, capabilities: { nvml: true }, binaryIdentity: { stokastisk: "0.1.0" },
    lastHeartbeatAt: serverTimestamp(), registeredAt: serverTimestamp(), activeRunId: "run2" });
  b.update(doc(db, "workspaces/wsA/runs/runA"), { status: "aborted", endedAt: serverTimestamp() });
  await assertSucceeds(b.commit());
  await assertFails(updateDoc(doc(runtime(RT.b), "workspaces/wsA/runs/run2"), { status: "ended", endedAt: serverTimestamp() }));
  await assertFails(setDoc(doc(runtime(RT.mock), "workspaces/wsA/runs/run3"), { projectId: "pA", runtimeId: "rtA", kind: "session", isMock: false, model: null, tp: 1, pp: 1, maxModelLen: 2048, status: "active", startedAt: serverTimestamp(), endedAt: null, summary: {} }));
});

test("diagnostics: runtime-written, admin-readable, immutable", async () => {
  const d = { runtimeId: "rtA", attempt: "nb01-a", seq: 0, nb: "01", marker: "start", utc: "2026-11-29T00:00:00Z", payload: { ok: true }, receivedAt: serverTimestamp() };
  await assertSucceeds(setDoc(doc(runtime(RT.a), "workspaces/wsA/diagnostics/nb01-a_0"), d));
  await assertFails(setDoc(doc(runtime(RT.a), "workspaces/wsA/diagnostics/nb01-a_0"), d));
  await assertFails(setDoc(doc(runtime(RT.revoked), "workspaces/wsA/diagnostics/nb01-a_1"), { ...d, seq: 1 }));
  await assertSucceeds(getDoc(doc(user(U.owner), "workspaces/wsA/diagnostics/nb01-a_0")));
  await assertFails(getDoc(doc(user(U.member), "workspaces/wsA/diagnostics/nb01-a_0")));
});

test("audit is append-only and actor-bound", async () => {
  const db = user(U.member);
  await assertSucceeds(setDoc(doc(db, "workspaces/wsA/audit/a1"), { actor: U.member, action: "job.submit", targetType: "job", targetId: "x", meta: {}, at: serverTimestamp() }));
  await assertFails(setDoc(doc(db, "workspaces/wsA/audit/a2"), { actor: U.owner, action: "job.submit", targetType: null, targetId: null, meta: {}, at: serverTimestamp() }));
  await assertFails(updateDoc(doc(user(U.owner), "workspaces/wsA/audit/a1"), { action: "x" }));
  await assertFails(deleteDoc(doc(user(U.owner), "workspaces/wsA/audit/a1")));
});

test("no client may create workspaces data paths that the rules do not name", async () => {
  await assertFails(setDoc(doc(user(U.owner), "workspaces/wsA/anything/x"), { a: 1 }));
  await assertFails(setDoc(doc(user(U.owner), "secrets/x"), { a: 1 }));
  await assertFails(getDoc(doc(user(U.owner), "users/uMember")));
});

// ------------------------------------------------------------------ public self-service sign-up (adversarial)
test("sign-up: a verified human bootstraps exactly one restricted profile for itself", async () => {
  const db = human("uNew");
  await assertSucceeds(setDoc(doc(db, "users/uNew"), selfProfile("uNew@example.test")));
  await assertFails(setDoc(doc(db, "users/uNew"), selfProfile("uNew@example.test")));                       // duplicate onboarding cannot overwrite
  await assertFails(updateDoc(doc(db, "users/uNew"), { maxWorkspaces: 50 }));                                // limits are immutable
  await assertFails(updateDoc(doc(db, "users/uNew"), { disabled: false, betaApproved: true, email: "x@y.z" }));
  await assertSucceeds(getDoc(doc(db, "users/uNew")));
  await assertFails(getDoc(doc(db, `users/${U.owner}`)));
});

test("sign-up: privileged, malformed or oversized profiles are rejected", async () => {
  const db = human("uEvil");
  const bad = [
    { platformAdmin: true }, { isAdmin: true }, { maxWorkspaces: 5 }, { maxRuntimes: 100 }, { maxJobsPerDay: 100000 }, { ownedWorkspaces: -1 },
    { selfService: false }, { disabled: true }, { betaApproved: "yes" }, { email: "someone-else@example.test" }, { displayName: "x".repeat(101) },
    { jobsToday: 5 }, { createdAt: ts(now() - 1000) }, { lastWorkspaceId: "wsA" },
  ];
  for (const over of bad) await assertFails(setDoc(doc(db, "users/uEvil"), selfProfile("uEvil@example.test", over)));
  const missing = selfProfile("uEvil@example.test"); delete missing.maxJobsPerDay;
  await assertFails(setDoc(doc(db, "users/uEvil"), missing));
});

test("sign-up: user A cannot create or modify user B's profile", async () => {
  const a = human("uA");
  await assertFails(setDoc(doc(a, "users/uB"), selfProfile("uA@example.test")));
  await assertFails(setDoc(doc(a, "users/uB"), selfProfile("uB@example.test")));
  await assertFails(updateDoc(doc(a, `users/${U.member}`), { lastJobAt: serverTimestamp(), jobDay: DAY(), jobsToday: 1 }));
});

test("sign-up: unverified, anonymous, custom-token and runtime identities cannot bootstrap a human profile", async () => {
  await assertFails(setDoc(doc(human("uUnv", { verified: false }), "users/uUnv"), selfProfile("uUnv@example.test")));
  await assertFails(setDoc(doc(anon(), "users/anon"), selfProfile("anon@example.test")));
  await assertFails(setDoc(doc(human("uCustom", { provider: "custom" }), "users/uCustom"), selfProfile("uCustom@example.test")));
  await assertFails(setDoc(doc(human("uAnonProv", { provider: "anonymous" }), "users/uAnonProv"), selfProfile("uAnonProv@example.test")));
  // an account on the runtime mail domain, bound or not, verified or not
  const rtMail = "rt-1234-abcd@runtimes.demo-enigma.firebaseapp.com";
  await assertFails(setDoc(doc(human(RT.a, { email: rtMail }), `users/${RT.a}`), selfProfile(rtMail)));
  await assertFails(setDoc(doc(human(RT.a, { email: rtMail, verified: false }), `users/${RT.a}`), selfProfile(rtMail)));
  await assertFails(setDoc(doc(human("uRtMail", { email: rtMail }), "users/uRtMail"), selfProfile(rtMail)));
});

test("sign-up: OAuth providers (Google, GitHub) bootstrap like email/password", async () => {
  await assertSucceeds(setDoc(doc(human("uG", { provider: "google.com" }), "users/uG"), selfProfile("uG@example.test")));
  await assertSucceeds(setDoc(doc(human("uGh", { provider: "github.com" }), "users/uGh"), selfProfile("uGh@example.test")));
  await assertFails(setDoc(doc(human("uGh2", { provider: "github.com", verified: false }), "users/uGh2"), selfProfile("uGh2@example.test")));
});

test("onboarding: a new user gets one isolated personal workspace; duplicate and existing-workspace joins are denied", async () => {
  const db = human("uNew");
  await assertFails(onboardBatch(db, "uNew", "wsEarly").commit());                                           // no profile yet
  await assertSucceeds(setDoc(doc(db, "users/uNew"), selfProfile("uNew@example.test")));
  await assertSucceeds(onboardBatch(db, "uNew", "wsMine").commit());
  await assertSucceeds(getDoc(doc(db, "workspaces/wsMine")));
  await assertSucceeds(getDoc(doc(db, "workspaces/wsMine/projects/p_wsMine")));
  await assertFails(onboardBatch(db, "uNew", "wsSecond", { owned: 2 }).commit());                            // max 1 self-service workspace
  // join an existing workspace as owner / member, directly or by re-creating it
  await assertFails(setDoc(doc(db, "workspaces/wsA/members/uNew"), { uid: "uNew", role: "owner", createdAt: serverTimestamp() }));
  await assertFails(setDoc(doc(db, "workspaces/wsB/members/uNew"), { uid: "uNew", role: "viewer", createdAt: serverTimestamp() }));
  await assertFails(onboardBatch(db, "uNew", "wsA", { owned: 2 }).commit());
  // the new tenant sees nothing of others
  for (const p of ["workspaces/wsA", "workspaces/wsA/runtimes/rtA", "workspaces/wsA/conversations/cA", "workspaces/wsA/jobs/x", "workspaces/wsB/projects/pB"])
    await assertFails(getDoc(doc(db, p)));
  await assertFails(getDocs(collection(db, "workspaces/wsA/jobs")));
  await assertFails(getDocs(collectionGroup(db, "jobs")));
  await assertFails(getDocs(collectionGroup(db, "telemetry")));
  await assertFails(getDocs(collection(db, "users")));
  await assertFails(getDocs(collection(db, "runtimeIdentities")));
});

test("onboarding: a new user cannot submit jobs to an existing (shared) runtime or claim others' jobs", async () => {
  const db = human("uNew");
  await assertSucceeds(setDoc(doc(db, "users/uNew"), selfProfile("uNew@example.test")));
  await assertFails(submitBatch(db, "uNew", "job-new-0001").commit());                                       // wsA/rtA
  await assertFails(submitBatch(db, "uNew", "job-new-0002", { ws: "wsB", conv: "cB", runtimeId: "rtB", projectId: "pB" }).commit());
  await seedJob("jShared");
  await assertFails(updateDoc(doc(db, "workspaces/wsA/jobs/jShared"), { status: "cancelled", finishedAt: serverTimestamp(), cancelRequestedAt: serverTimestamp() }));
});

test("runtimes: owners create runtimes only with the counter; self-service cap is 3", async () => {
  const db = human("uNew");
  await assertSucceeds(setDoc(doc(db, "users/uNew"), selfProfile("uNew@example.test")));
  await assertSucceeds(onboardBatch(db, "uNew", "wsMine").commit());
  await assertFails(runtimeBatch(db, "uNew", "wsMine", "p_wsMine", "r0", 1, { counter: false }).commit());    // uncounted
  await assertFails(runtimeBatch(db, "uNew", "wsMine", "p_wsMine", "r0", 5).commit());                       // counter skips
  for (let i = 1; i <= 3; i++) await assertSucceeds(runtimeBatch(db, "uNew", "wsMine", "p_wsMine", `r${i}`, i).commit());
  await assertFails(runtimeBatch(db, "uNew", "wsMine", "p_wsMine", "r4", 4).commit());                       // over the cap
  await assertFails(runtimeBatch(db, "uNew", "wsA", "pA", "rX", 4).commit());                                // foreign workspace
  // members (not admins) of an existing workspace cannot create runtimes there either
  await assertFails(runtimeBatch(user(U.member), U.member, "wsA", "pA", "rM", 1).commit());
  await assertSucceeds(runtimeBatch(user(U.owner), U.owner, "wsA", "pA", "rO", 1).commit());
});

test("job admission: per-UTC-day cap is enforced and cannot be self-raised or skipped", async () => {
  await env.withSecurityRulesDisabled((ctx) => updateDoc(doc(ctx.firestore(), `users/${U.member}`), { jobDay: DAY(), jobsToday: 100, maxJobsPerDay: 100 }));
  await assertFails(submitBatch(user(U.member), U.member, "job-cap-001", { jobsToday: 101 }).commit());
  await assertFails(submitBatch(user(U.member), U.member, "job-cap-002", { jobsToday: 1 }).commit());          // cannot reset within the day
  await assertFails(updateDoc(doc(user(U.member), `users/${U.member}`), { maxJobsPerDay: 1000 }));
  await env.withSecurityRulesDisabled((ctx) => updateDoc(doc(ctx.firestore(), `users/${U.member}`), { jobsToday: 5 }));
  await assertFails(submitBatch(user(U.member), U.member, "job-cap-003", { jobsToday: 5 }).commit());          // must count +1
  await assertSucceeds(submitBatch(user(U.member), U.member, "job-cap-004", { jobsToday: 6 }).commit());
  // a new day resets to 1
  await env.withSecurityRulesDisabled((ctx) => updateDoc(doc(ctx.firestore(), `users/${U.owner}`), { jobDay: DAY() - 1, jobsToday: 100 }));
  await assertSucceeds(submitBatch(user(U.owner), U.owner, "job-cap-005", { jobsToday: 1 }).commit());
});

test("job admission: malformed and oversized prompts are rejected", async () => {
  await assertFails(submitBatch(user(U.member), U.member, "job-big-001", { content: "x".repeat(16001) }).commit());
  await assertFails(submitBatch(user(U.member), U.member, "bad id!", {}).commit());
  await assertFails(submitBatch(user(U.member), U.member, "job-big-002", { maxTokens: 0 }).commit());
});

test("stale runtime tokens and lease takeover are rejected", async () => {
  await seedJob("jStale");
  await assertFails(updateDoc(doc(runtime(RT.expired), "workspaces/wsA/jobs/jStale"), claimUpdate(1)));
  await assertFails(updateDoc(doc(runtime(RT.revoked), "workspaces/wsA/jobs/jStale"), claimUpdate(1)));
  await assertSucceeds(updateDoc(doc(runtime(RT.a), "workspaces/wsA/jobs/jStale"), claimUpdate(1, "inst-1")));
  // a second worker of the same runtime cannot take over a live lease (neither re-claim nor renew under its own name)
  await assertFails(updateDoc(doc(runtime(RT.a), "workspaces/wsA/jobs/jStale"), claimUpdate(2, "inst-2")));
  await assertFails(updateDoc(doc(runtime(RT.a), "workspaces/wsA/jobs/jStale"), { leaseExpiresAt: lease(60), leaseOwner: "inst-2" }));
  await assertFails(updateDoc(doc(runtime(RT.b), "workspaces/wsA/jobs/jStale"), { leaseExpiresAt: lease(60) }));
  await assertSucceeds(updateDoc(doc(runtime(RT.a), "workspaces/wsA/jobs/jStale"), { leaseExpiresAt: lease(60) }));
});

test("disabled self-service accounts lose access immediately", async () => {
  const db = human("uNew");
  await assertSucceeds(setDoc(doc(db, "users/uNew"), selfProfile("uNew@example.test")));
  await assertSucceeds(onboardBatch(db, "uNew", "wsMine").commit());
  await env.withSecurityRulesDisabled((ctx) => updateDoc(doc(ctx.firestore(), "users/uNew"), { disabled: true }));
  await assertFails(getDoc(doc(db, "workspaces/wsMine")));
  await assertFails(updateDoc(doc(db, "users/uNew"), { disabled: false }));
});
