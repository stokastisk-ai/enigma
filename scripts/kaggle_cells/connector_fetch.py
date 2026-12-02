# Connector checkout and import provenance (maintained source: scripts/kaggle_cells/connector_fetch.py; inlined into the notebooks).
# Standard library only. The checkout is keyed by the FULL commit SHA, so re-running cells in one kernel reuses the same path; a checkout that
# is interrupted, incomplete or modified is rebuilt in a staging directory and renamed into place; an enigma_connector already imported from
# anywhere else is removed ONLY when nothing in the notebook holds an object from it, otherwise a kernel restart is required.
import importlib
import os
import re
import shutil
import subprocess
import sys
import threading

CONNECTOR_REMOTE = "https://github.com/stokastisk-ai/enigma.git"
CONNECTOR_ROOT = "/kaggle/working/enigma-connector"          # outside the evidence directory: a source clone is not evidence


class ConnectorFetchError(RuntimeError):
    pass


def _git(repo, *args, timeout=300):
    return subprocess.run(["git", "-C", repo, *args], capture_output=True, text=True, timeout=timeout)


def checkout_problem(repo, rev):
    """None if ``repo`` is a complete, unmodified checkout of exactly ``rev``; otherwise why not."""
    if not os.path.isdir(os.path.join(repo, ".git")):
        return "not a git checkout"
    head = _git(repo, "rev-parse", "--verify", "HEAD").stdout.strip()
    if head != rev:
        return f"HEAD is {head[:12] or 'missing'}, expected {rev[:12]}"
    if not os.path.isfile(os.path.join(repo, "connector", "enigma_connector", "__init__.py")):
        return "connector package missing (incomplete checkout)"
    st = _git(repo, "status", "--porcelain", "--untracked-files=all", "--", "connector")
    dirty = [x for x in st.stdout.splitlines() if x.strip() and "__pycache__" not in x]
    if st.returncode != 0 or dirty:
        return f"connector sources differ from the commit ({len(dirty)} path(s))"
    return None


def checkout_connector(rev, root=CONNECTOR_ROOT, remote=CONNECTOR_REMOTE):
    """Path of a verified checkout of the exact commit ``rev``, fetching it if needed. Never leaves a half-written checkout at that path."""
    if not re.fullmatch(r"[0-9a-f]{40}", rev or ""):
        raise ConnectorFetchError("connector revision must be a full 40-hex commit SHA")
    repo = os.path.join(root, rev)
    if os.path.exists(repo) and checkout_problem(repo, rev) is None:
        return repo
    os.makedirs(root, exist_ok=True)
    staging = f"{repo}.partial-{os.getpid()}"
    shutil.rmtree(staging, ignore_errors=True)
    try:
        os.makedirs(staging)
        for args in (("init", "-q"), ("fetch", "-q", "--depth", "1", remote, rev), ("checkout", "-q", "--detach", "FETCH_HEAD")):
            r = _git(staging, *args)
            if r.returncode != 0:
                raise ConnectorFetchError(f"git {args[0]} failed (rc={r.returncode}): {r.stderr.strip()[-200:]}")
        problem = checkout_problem(staging, rev)
        if problem:
            raise ConnectorFetchError(f"fresh checkout rejected: {problem}")
        shutil.rmtree(repo, ignore_errors=True)                  # only ever our own directory for this exact revision
        os.replace(staging, repo)
    finally:
        shutil.rmtree(staging, ignore_errors=True)
    return repo


def _inside(path, directory):
    return bool(path) and os.path.realpath(path).startswith(os.path.realpath(directory) + os.sep)


def foreign_connector_modules(pkg_dir):
    """Names of imported enigma_connector modules that do NOT come from ``pkg_dir``."""
    return sorted(n for n, m in list(sys.modules.items())
                  if (n == "enigma_connector" or n.startswith("enigma_connector.")) and not _inside(getattr(m, "__file__", None), pkg_dir))


def holders_of(modules, namespace):
    """Notebook names that still reference an object (instance, class, function, module) from one of ``modules``, plus live connector threads."""
    held = []
    for name, value in list((namespace or {}).items()):
        if name.startswith("_") and name != "_API":
            continue
        owners = {getattr(value, "__module__", None), getattr(type(value), "__module__", None), getattr(value, "__name__", None) if type(value) is type(sys) else None}
        if owners & set(modules):
            held.append(name)
    held += [f"thread:{t.name}" for t in threading.enumerate() if t.name.startswith("enigma-")]
    return sorted(held)


def import_connector(repo, namespace=None):
    """Import enigma_connector from exactly ``repo``/connector. Returns a provenance record. Raises ConnectorFetchError if mixing revisions
    cannot be ruled out."""
    pkg_parent = os.path.join(repo, "connector")
    pkg_dir = os.path.join(pkg_parent, "enigma_connector")
    stale = foreign_connector_modules(pkg_dir)
    if stale:
        origin = getattr(sys.modules.get("enigma_connector"), "__file__", None)
        held = holders_of(stale, namespace)
        if held:
            raise ConnectorFetchError(f"enigma_connector is already imported from another checkout ({origin}) and is still referenced by {held[:6]}: "
                                      "restart the kernel (Run > Restart session) and run from P0")
        for n in stale:
            del sys.modules[n]
    sys.path[:] = [p for p in sys.path if not (p.rstrip("/").endswith("/connector") and os.path.isdir(os.path.join(p, "enigma_connector")) and p != pkg_parent)]
    if pkg_parent in sys.path:
        sys.path.remove(pkg_parent)
    sys.path.insert(0, pkg_parent)
    importlib.invalidate_caches()
    mod = importlib.import_module("enigma_connector")
    expected = os.path.realpath(os.path.join(pkg_dir, "__init__.py"))
    actual = os.path.realpath(getattr(mod, "__file__", "") or "")
    if actual != expected or foreign_connector_modules(pkg_dir):
        raise ConnectorFetchError(f"enigma_connector resolved to {actual}, expected {expected}")
    return {"actual_module_path": actual, "expected_module_path": expected, "replaced_stale_modules": len(stale)}
