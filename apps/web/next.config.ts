import type { NextConfig } from "next";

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
