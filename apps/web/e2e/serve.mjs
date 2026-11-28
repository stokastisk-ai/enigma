// Minimal static server for out-e2e/ with Firebase Hosting's cleanUrls behaviour (/sign-in -> sign-in.html). Test use only.
import { createServer } from "node:http";
import { readFile, stat } from "node:fs/promises";
import { extname, join, normalize } from "node:path";
const ROOT = new URL("../.next-e2e/", import.meta.url).pathname;
const TYPES = { ".html": "text/html; charset=utf-8", ".js": "text/javascript", ".css": "text/css", ".json": "application/json", ".svg": "image/svg+xml", ".ico": "image/x-icon", ".txt": "text/plain", ".woff2": "font/woff2" };
async function file(p) { try { return (await stat(p)).isFile() ? p : null; } catch { return null; } }
createServer(async (req, res) => {
  const url = decodeURIComponent(new URL(req.url, "http://x").pathname);
  const safe = normalize(url).replace(/^(\.\.[/\\])+/, "");
  const base = join(ROOT, safe);
  const hit = (await file(base)) ?? (await file(`${base}.html`)) ?? (await file(join(base, "index.html")));
  if (!hit) { res.writeHead(404, { "content-type": TYPES[".html"] }); res.end(await readFile(join(ROOT, "404.html")).catch(() => "not found")); return; }
  res.writeHead(200, { "content-type": TYPES[extname(hit)] ?? "application/octet-stream" });
  res.end(await readFile(hit));
}).listen(Number(process.env.PORT ?? 3100), "127.0.0.1");
