"""The admin CLI must never disable or delete a person's Auth account because a binding document names it."""
import importlib.util
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"


def load():
    spec = importlib.util.spec_from_file_location("enigma_admin_cli", SCRIPTS / "firebase_admin.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_only_runtime_domain_accounts_without_a_profile_are_runtime_accounts(monkeypatch):
    cli = load()
    emails = {"rt": "rt-1-a@runtimes.demo.firebaseapp.com", "person": "someone@example.test", "profiled": "x@runtimes.demo.firebaseapp.com"}
    monkeypatch.setattr(cli, "gapi", lambda method, url, body: {"users": [{"email": emails[u]} for u in body["localId"] if u in emails]})
    monkeypatch.setattr(cli, "get_doc", lambda path: {} if path == "users/profiled" else None)
    assert cli.is_runtime_account("rt")
    assert not any(cli.is_runtime_account(u) for u in ("person", "profiled", "missing"))
