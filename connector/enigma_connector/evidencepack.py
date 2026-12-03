"""One compact, sanitized evidence ZIP per attempt, with a SHA-256 manifest. Works after any failure: it packs whatever exists.

Never included: model weights, wheels, source clones, ``.git``, binaries, caches or nested archives. Every text file is redacted; a large log
keeps its head and tail with the cut stated. The manifest covers the bytes actually stored."""
from __future__ import annotations

import hashlib
import json
import re
import zipfile
from pathlib import Path
from typing import Any

MANIFEST = "MANIFEST.sha256.json"
SKIP_DIRS = {"enigma-src", ".git", "__pycache__", ".cache", "hf", "models", "node_modules"}
SKIP_SUFFIXES = {".whl", ".safetensors", ".gguf", ".bin", ".pt", ".pth", ".so", ".pyc", ".zip", ".tar", ".gz", ".model"}
MAX_TEXT_BYTES = 1_000_000
MAX_BINARY_BYTES = 200_000
SECRET = re.compile(r"efb1\.[A-Za-z0-9_-]{16,}|\bhf_[A-Za-z0-9]{20,}|(?:enig_rt_)[a-z0-9]{8}_[A-Za-z0-9_-]{10,}|\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"
                    r"|(?i:bearer)\s+[A-Za-z0-9._~+/=-]{8,}|\beyJ[A-Za-z0-9_-]{6,}\.[A-Za-z0-9_-]{6,}\.[A-Za-z0-9_-]*")


def redact(text: str) -> str:
    return SECRET.sub("<REDACTED>", text)


def _clip(data: bytes) -> bytes:
    if len(data) <= MAX_TEXT_BYTES:
        return data
    half = MAX_TEXT_BYTES // 2
    return data[:half] + f"\n\n[... {len(data) - 2 * half} bytes removed by the evidence exporter ...]\n\n".encode() + data[-half:]


def build(attempt_dir: str | Path, zip_path: str | Path, summary: dict[str, Any]) -> dict[str, Any]:
    root, zip_path = Path(attempt_dir), Path(zip_path)
    entries: dict[str, bytes] = {"summary.json": redact(json.dumps(summary, indent=1, default=str)).encode()}
    skipped: list[str] = []
    redactions = 0
    for p in sorted(root.rglob("*")):
        rel = p.relative_to(root)
        if p.is_dir():
            continue
        if p.is_symlink() or SKIP_DIRS & set(rel.parts[:-1]) or p.suffix.lower() in SKIP_SUFFIXES or rel.as_posix() in (MANIFEST, "summary.json"):
            skipped.append(rel.as_posix())
            continue
        data = p.read_bytes()
        try:
            text = data.decode("utf-8")
            if "\x00" in text:
                raise UnicodeDecodeError("utf-8", b"", 0, 1, "binary")
        except UnicodeDecodeError:
            if len(data) > MAX_BINARY_BYTES:
                skipped.append(rel.as_posix())
                continue
            entries[rel.as_posix()] = data
            continue
        redactions += len(SECRET.findall(text))
        entries[rel.as_posix()] = _clip(redact(text).encode())               # redact BEFORE clipping: a cut can never split a secret past the pattern
    manifest = {"files": {n: {"sha256": hashlib.sha256(d).hexdigest(), "size": len(d)} for n, d in sorted(entries.items())},
                "not_included": skipped[:200], "redactions": redactions}
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as z:
        for n, d in sorted(entries.items()):
            z.writestr(n, d)
        z.writestr(MANIFEST, json.dumps(manifest, indent=1))
    return {"path": str(zip_path), "size": zip_path.stat().st_size, "sha256": hashlib.sha256(zip_path.read_bytes()).hexdigest(),
            "files": len(entries), "redactions": redactions}


def verify(zip_path: str | Path) -> list[str]:
    """Problems with a bundle: missing, extra or altered entries, or anything secret-shaped."""
    bad = []
    with zipfile.ZipFile(zip_path) as z:
        names = set(z.namelist())
        if MANIFEST not in names:
            return ["no manifest"]
        files = json.loads(z.read(MANIFEST))["files"]
        bad += [f"missing: {n}" for n in sorted(set(files) - names)]
        bad += [f"not in manifest: {n}" for n in sorted(names - set(files) - {MANIFEST})]
        for n in sorted(set(files) & names):
            data = z.read(n)
            if hashlib.sha256(data).hexdigest() != files[n]["sha256"]:
                bad.append(f"digest mismatch: {n}")
            if SECRET.search(data.decode("utf-8", "replace")):
                bad.append(f"secret-shaped content: {n}")
    return bad
