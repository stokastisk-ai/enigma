import type { NextConfig } from "next";
import { parseProviders } from "./lib/auth/providers";

// Build-time guards. A production Firebase build must state its sign-in providers explicitly (a forgotten variable must not silently
// hide Google/GitHub), and the emulator switch can only be used with a `demo-` project id, so it can never ship to production.
if (process.env.NEXT_PUBLIC_FIREBASE_API_KEY) parseProviders(process.env.NEXT_PUBLIC_FIREBASE_AUTH_PROVIDERS);
if (process.env.NEXT_PUBLIC_FIREBASE_EMULATORS === "1" && !(process.env.NEXT_PUBLIC_FIREBASE_PROJECT_ID ?? "").startsWith("demo-"))
  throw new Error("NEXT_PUBLIC_FIREBASE_EMULATORS=1 is only allowed with a demo-* project id (never in a production build)");

// Firebase Spark: the console is a fully static export (out/) served by Firebase Hosting; there is no Node server, no route handlers and
// no proxy. Security headers are set in firebase.json (Hosting), not here (headers() is ignored by static export).
const nextConfig: NextConfig = {
  output: "export",
  distDir: process.env.ENIGMA_DIST_DIR || ".next",
  poweredByHeader: false,
  trailingSlash: false,
  images: { unoptimized: true },
  turbopack: {
    rules: {
      "*.css": {
        loaders: ["@tailwindcss/turbopack"],
        as: "*.css",
      },
    },
  },
};

export default nextConfig;
