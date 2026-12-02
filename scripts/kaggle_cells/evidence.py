# Evidence redaction and export (maintained source: scripts/kaggle_cells/evidence.py; inlined into the notebook prelude). Defence in depth:
# credentials are never recorded on purpose, and every MARK line and every exported text file is still scrubbed of anything shaped like an Enigma
# runtime key, a diagnostic key, an AWS key id, a bearer token, a JWT, a Google refresh token or a private key before it is written or archived.
# The archive holds EVIDENCE only: logs, markers, verdicts, reports and a SHA-256 manifest; never wheels, source clones, .git, caches, model
# weights or nested archives.
import hashlib
import json
import pathlib
import re
import zipfile

_SECRET_RE = re.compile(r"efb1\.[A-Za-z0-9_-]{16,}|(?:enig_rt_)[a-z0-9]{8}_[A-Za-z0-9_-]{10,}|\b(?:AKIA|ASIA)[0-9A-Z]{16}\b|(?i:bearer)\s+[A-Za-z0-9._~+/=-]{8,}"
                        r"|\beyJ[A-Za-z0-9_-]{6,}\.[A-Za-z0-9_-]{6,}\.[A-Za-z0-9_-]*|\bAMf-v[A-Za-z0-9_-]{20,}|\bhf_[A-Za-z0-9]{30,}"
                        r"|-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)")
_EXPORT_SKIP_DIRS = frozenset({"enigma-src", "enigma-connector", ".git", "__pycache__", ".cache", "huggingface", "hub", "site-packages", "node_modules", "wheels"})
_EXPORT_SKIP_SUFFIXES = frozenset({".whl", ".zip", ".tar", ".gz", ".so", ".pyc", ".safetensors", ".bin", ".pt", ".pth", ".gguf", ".onnx"})
_EXPORT_MAX_FILE = 8 * 1024 * 1024                    # a larger log keeps its tail (the last thing that happened)


def redact(text):
    return _SECRET_RE.sub("<REDACTED>", text)


def write_redacted_archive(src_dir, zip_path):
    """Zip the evidence under src_dir, scrubbing every text file, and add MANIFEST.json (sha256 of each stored file, and what was left out).
    Returns (files, redactions)."""
    files = hits = 0
    stored, skipped = {}, {}
    src = pathlib.Path(src_dir)
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as z:
        for p in sorted(src.rglob("*")):
            rel = p.relative_to(src)
            if not p.is_file() or p.is_symlink():
                continue
            reason = next((f"directory {part}" for part in rel.parts[:-1] if part in _EXPORT_SKIP_DIRS), None) \
                or (f"suffix {p.suffix}" if p.suffix.lower() in _EXPORT_SKIP_SUFFIXES else None)
            if reason:
                skipped[reason] = skipped.get(reason, 0) + 1
                continue
            data = p.read_bytes()
            truncated = len(data) > _EXPORT_MAX_FILE
            if truncated:
                data = data[-_EXPORT_MAX_FILE:]
            try:
                text = data.decode("utf-8", "replace" if truncated else "strict")
            except UnicodeDecodeError:
                skipped["binary file"] = skipped.get("binary file", 0) + 1            # cannot be scrubbed, so it is not shipped
                continue
            hits += len(_SECRET_RE.findall(text))
            body = redact(text).encode("utf-8")
            z.writestr(str(rel), body)
            stored[str(rel)] = {"sha256": hashlib.sha256(body).hexdigest(), "bytes": len(body), **({"truncated_to_tail": True} if truncated else {})}
            files += 1
        z.writestr("MANIFEST.json", json.dumps({"files": stored, "excluded": skipped, "redactions": hits}, indent=1, sort_keys=True))
    return files, hits
