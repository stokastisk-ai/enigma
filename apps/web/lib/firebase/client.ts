"use client";
/**
 * Firebase client initialisation (browser only). The web config is PUBLIC application metadata, not a credential: every data path is
 * protected by firebase/firestore.rules. Values come from NEXT_PUBLIC_FIREBASE_* at build time (see .env.example); nothing secret is
 * ever placed in a NEXT_PUBLIC_ variable.
 */
import { getApp, getApps, initializeApp, type FirebaseApp, type FirebaseOptions } from "firebase/app";
import { connectAuthEmulator, getAuth, type Auth } from "firebase/auth";
import { connectFirestoreEmulator, getFirestore, type Firestore } from "firebase/firestore";

export const firebaseConfig: FirebaseOptions = {
  apiKey: process.env.NEXT_PUBLIC_FIREBASE_API_KEY,
  authDomain: process.env.NEXT_PUBLIC_FIREBASE_AUTH_DOMAIN,
  projectId: process.env.NEXT_PUBLIC_FIREBASE_PROJECT_ID,
  appId: process.env.NEXT_PUBLIC_FIREBASE_APP_ID,
  messagingSenderId: process.env.NEXT_PUBLIC_FIREBASE_MESSAGING_SENDER_ID,
};
export const useEmulators = process.env.NEXT_PUBLIC_FIREBASE_EMULATORS === "1";
export const firebaseConfigured = Boolean(firebaseConfig.apiKey && firebaseConfig.projectId && firebaseConfig.appId);

let wired = false;
export function app(): FirebaseApp {
  if (!firebaseConfigured) throw new Error("Firebase is not configured for this build (NEXT_PUBLIC_FIREBASE_*)");
  const a = getApps().length ? getApp() : initializeApp(firebaseConfig);
  if (useEmulators && !wired) {
    wired = true;
    connectAuthEmulator(getAuth(a), "http://127.0.0.1:9099", { disableWarnings: true });
    connectFirestoreEmulator(getFirestore(a), "127.0.0.1", 8080);
  }
  return a;
}
export const auth = (): Auth => getAuth(app());
export const db = (): Firestore => getFirestore(app());

/** A throw-away secondary app: lets an admin create a runtime's Auth user without replacing the admin's own browser session. */
export function secondaryApp(): FirebaseApp {
  const a = initializeApp(firebaseConfig, `enigma-secondary-${crypto.randomUUID()}`);
  if (useEmulators) connectAuthEmulator(getAuth(a), "http://127.0.0.1:9099", { disableWarnings: true });
  return a;
}
