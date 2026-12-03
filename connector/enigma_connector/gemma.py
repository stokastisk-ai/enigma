"""The one Gemma checkpoint Notebook 04 may serve: the ORIGINAL ``google/gemma-3-1b-it`` safetensors, at a pinned immutable revision.

Nothing here imports torch, CUDA or vLLM, and nothing substitutes another model: an unavailable (gated) checkpoint raises
:class:`ModelAccessBlocked`; a checkpoint that differs from the pin, or that is quantized, raises :class:`ModelSourceError`.

The sizes and digests below are the public Hugging Face repository metadata of the pinned revision (LFS files: SHA-256 of the content;
other files: the git blob id, SHA-1 of ``blob <size>\\0<content>``)."""
from __future__ import annotations

import ast
import hashlib
import json
import re
import struct
from pathlib import Path
from typing import Any, Callable

REPO_ID = "google/gemma-3-1b-it"
REVISION = "dcc83ea841ab6100d6b47a070329e1ba4cf78752"
ARCHITECTURE, MODEL_TYPE, SOURCE_DTYPE = "Gemma3ForCausalLM", "gemma3_text", "BF16"
PARAMETERS = 999_885_952
LICENSE_URL = "https://huggingface.co/google/gemma-3-1b-it"
FILES: dict[str, tuple[int, str, str]] = {                           # name -> (size, digest kind, digest)
    "added_tokens.json": (35, "git", "e17bde03d42feda32d1abfca6d3b598b9a020df7"),
    "config.json": (899, "git", "06ab0678bc32d4f1474f31b35914512b1f9edaf7"),
    "generation_config.json": (215, "git", "37a4c871d263a349f50e4a313db3e72164950702"),
    "model.safetensors": (1_999_811_208, "sha256", "3d4ef8d71c14db7e448a09ebe891cfb6bf32c57a9b44499ae0d1c098e48516b6"),
    "special_tokens_map.json": (662, "git", "1a6193244714d3d78be48666cb02cdbfac62ad86"),
    "tokenizer.json": (33_384_568, "sha256", "4667f2089529e8e7657cfb6d1c19910ae71ff5f28aa7ab2ff2763330affad795"),
    "tokenizer.model": (4_689_074, "sha256", "1299c11d7cf632ef3b4e11937501358ada021bbdf7c47638d13c0ee982f2e79c"),
    "tokenizer_config.json": (1_156_999, "git", "7bdd14f0eaec30c8d2c56bc9d543587676e19c0f"),
}
_REV = re.compile(r"^[0-9a-f]{40}$")
_FOREIGN_WEIGHTS = (".gguf", ".bin", ".pt", ".pth", ".ckpt", ".onnx", ".msgpack", ".h5")


class ModelAccessBlocked(RuntimeError):
    """HF_MODEL_ACCESS_BLOCKED: license not accepted, or the token is missing or not allowed to read the gated repository."""
    status = "HF_MODEL_ACCESS_BLOCKED"


class ModelSourceError(RuntimeError):
    pass


def require_revision(revision: str) -> str:
    """A full immutable commit id; branch names, tags and abbreviations are refused."""
    if not isinstance(revision, str) or not _REV.fullmatch(revision):
        raise ModelSourceError(f"the model revision must be a 40-hex commit id, got {str(revision)[:60]!r}")
    return revision


def _is_access_error(e: BaseException) -> bool:
    names = {c.__name__ for c in type(e).__mro__}
    status = getattr(getattr(e, "response", None), "status_code", None)
    return bool(names & {"GatedRepoError", "RepositoryNotFoundError"}) or status in (401, 403)


def download(token: str, dest: str | Path, *, revision: str = REVISION, snapshot_download: Callable[..., str] | None = None) -> Path:
    """Download exactly the pinned files once. The token is passed to the library call only: never to a command line, a log or an error."""
    require_revision(revision)
    if not (token or "").strip():
        raise ModelAccessBlocked(f"HF_TOKEN is missing. Accept the Gemma license at {LICENSE_URL} and add a read token as the Kaggle secret HF_TOKEN.")
    if snapshot_download is None:
        from huggingface_hub import snapshot_download
    dest = Path(dest)
    try:
        snapshot_download(repo_id=REPO_ID, revision=revision, local_dir=str(dest), allow_patterns=sorted(FILES), token=token.strip())
    except Exception as e:                                                     # noqa: BLE001 - classified; the message may quote headers, so it is dropped
        if _is_access_error(e):
            raise ModelAccessBlocked(f"Hugging Face refused access to {REPO_ID} ({type(e).__name__}). Accept the license at {LICENSE_URL} "
                                     "with the account that owns HF_TOKEN, and use a token with read access to gated repositories.") from None
        raise ModelSourceError(f"download of {REPO_ID}@{revision[:12]} failed: {type(e).__name__}") from None
    return dest


def file_digest(path: Path, kind: str) -> str:
    h = hashlib.sha256() if kind == "sha256" else hashlib.sha1(b"blob %d\x00" % path.stat().st_size)   # noqa: S324 - git object id, not a security hash
    with open(path, "rb") as fh:
        while chunk := fh.read(1 << 20):
            h.update(chunk)
    return h.hexdigest()


def safetensors_dtypes(path: Path) -> tuple[dict[str, int], int]:
    """(parameters per dtype, tensor count) from the safetensors header alone."""
    with open(path, "rb") as fh:
        raw = fh.read(8)
        n = struct.unpack("<Q", raw)[0] if len(raw) == 8 else 0
        if not 2 <= n <= 100_000_000:
            raise ModelSourceError(f"{path.name}: not a safetensors file")
        header = json.loads(fh.read(n))
    per: dict[str, int] = {}
    tensors = 0
    for name, t in header.items():
        if name == "__metadata__":
            continue
        count = 1
        for d in t["shape"]:
            count *= d
        per[t["dtype"]] = per.get(t["dtype"], 0) + count
        tensors += 1
    return per, tensors


def checkpoint_problems(config: dict[str, Any], filenames: list[str], dtypes: dict[str, int]) -> list[str]:
    """Why this directory is not the original, unquantized checkpoint. Empty list = acceptable."""
    bad = []
    if config.get("architectures") != [ARCHITECTURE]:
        bad.append(f"architectures {config.get('architectures')} != [{ARCHITECTURE!r}]")
    if config.get("model_type") != MODEL_TYPE:
        bad.append(f"model_type {config.get('model_type')!r} != {MODEL_TYPE!r}")
    for key in ("quantization_config", "compression_config"):
        if config.get(key) is not None:
            bad.append(f"config.json declares {key}: quantized checkpoints are not allowed")
    foreign = sorted(f for f in filenames if f.lower().endswith(_FOREIGN_WEIGHTS) and f != "tokenizer.model")
    if foreign:
        bad.append(f"unexpected weight files {foreign}")
    if set(dtypes) != {SOURCE_DTYPE}:
        bad.append(f"weights are stored as {sorted(dtypes)}, expected only {SOURCE_DTYPE}")
    return bad


def verify_snapshot(directory: str | Path, *, files: dict[str, tuple[int, str, str]] | None = None, revision: str = REVISION) -> dict[str, Any]:
    """Check every pinned file's size and digest, then the checkpoint itself. Returns the provenance record (no secrets, no weights)."""
    d = Path(directory)
    files = FILES if files is None else files
    records = {}
    for name, (size, kind, digest) in sorted(files.items()):
        p = d / name
        if not p.is_file():
            raise ModelSourceError(f"pinned file missing: {name}")
        if p.stat().st_size != size:
            raise ModelSourceError(f"{name}: size {p.stat().st_size} != pinned {size}")
        if file_digest(p, kind) != digest:
            raise ModelSourceError(f"{name}: {kind} digest differs from the pinned revision")
        records[name] = {"size": size, "digest_kind": kind, "digest": digest}
    config = json.loads((d / "config.json").read_text(encoding="utf-8"))
    dtypes, tensors = safetensors_dtypes(d / "model.safetensors")
    problems = checkpoint_problems(config, [p.name for p in d.iterdir() if p.is_file()], dtypes)
    if problems:
        raise ModelSourceError("; ".join(problems))
    text = config.get("text_config") or config
    return {"model_id": REPO_ID, "revision": revision, "architecture": ARCHITECTURE, "model_type": MODEL_TYPE, "source_dtype": SOURCE_DTYPE,
            "source_parameters": sum(dtypes.values()), "tensors": tensors, "quantization": None, "files": records,
            "config": {k: text.get(k) for k in ("num_hidden_layers", "num_attention_heads", "num_key_value_heads", "hidden_size", "head_dim",
                                                "intermediate_size", "sliding_window", "max_position_embeddings", "vocab_size", "torch_dtype")},
            "tokenizer": {"source": f"{REPO_ID}@{revision}", "files": sorted(n for n in records if "token" in n)}}


def engine_fp16_refusal(config_model_py: str | Path, model_type: str = MODEL_TYPE) -> str | None:
    """The reason the INSTALLED vLLM gives for refusing float16 for ``model_type``, read from its source without importing it.
    None = no refusal found there (which is not evidence that float16 works)."""
    tree = ast.parse(Path(config_model_py).read_text(encoding="utf-8"))
    for node in tree.body:
        targets = node.targets if isinstance(node, ast.Assign) else [node.target] if isinstance(node, ast.AnnAssign) else []
        if any(isinstance(t, ast.Name) and t.id == "_FLOAT16_NOT_SUPPORTED_MODELS" for t in targets):
            return ast.literal_eval(node.value).get(model_type)
    return None


def dtype_decision(requested: str, *, engine_refusal: str | None, capability: tuple[int, int]) -> tuple[str, str]:
    """(status, reason) for running this checkpoint with ``requested`` dtype. "ALLOWED" is permission to try, not evidence that it works."""
    d = (requested or "").lower()
    if d in ("bfloat16", "bf16"):
        if capability < (8, 0):
            return "BLOCKED_MODEL_COMPATIBILITY", f"native bfloat16 needs compute capability 8.0; this GPU is {capability[0]}.{capability[1]}"
        return "ALLOWED", "native bfloat16 is supported by the hardware"
    if d in ("half", "float16", "fp16"):
        if engine_refusal:
            return "BLOCKED_MODEL_COMPATIBILITY", f"the installed vLLM refuses float16 for {MODEL_TYPE}: {engine_refusal}"
        return "ALLOWED", "the installed vLLM has no float16 refusal for this model type"
    if d in ("float32", "float"):
        return "ALLOWED", "unquantized float32: every BF16 value is represented exactly; twice the weight and KV-cache memory of FP16"
    return "BLOCKED_MODEL_COMPATIBILITY", f"the dtype must be explicit (float16, float32 or bfloat16), got {requested!r}"
