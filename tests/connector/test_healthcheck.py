from datetime import datetime, timedelta, timezone

from enigma_connector import healthcheck

T0 = datetime(2026, 12, 5, tzinfo=timezone.utc)


class Api:
    base = "workspaces/w"

    def __init__(self, beats, *, status="active", active="r"):
        self.beats, self.status, self.active, self.t = list(beats), status, active, 0.0
        self.s = self

    def whoami(self):
        b = self.beats[0] if len(self.beats) == 1 else self.beats.pop(0)
        return {"active_run_id": self.active, "disabled": False, "last_heartbeat_at": b}

    def get(self, path):
        assert path == "workspaces/w/runs/r"
        return None if self.status is None else {"status": self.status}

    def now(self):
        return T0 + timedelta(seconds=self.t)

    def sleep(self, s):
        self.t += s


def watch(api, healthy=True):
    return healthcheck.watch(api, "r", server_health=lambda: healthy, clock=lambda: api.t, sleep=api.sleep, timeout_s=100)


def test_pass_needs_an_advancing_heartbeat():
    r = watch(Api([T0, T0, T0 + timedelta(seconds=20)]))
    assert r["problems"] == [] and r["heartbeat_advanced"]
    assert "heartbeat_at" not in r["first"]


def test_a_recent_but_frozen_heartbeat_fails():
    r = watch(Api([T0]))
    assert "did not advance" in r["problems"][0]


def test_each_independent_signal_can_fail_the_check():
    assert "health" in watch(Api([T0]), healthy=False)["problems"][0]
    assert "not active" in " ".join(watch(Api([T0], status="ended"))["problems"])
    assert "missing" in " ".join(watch(Api([T0], status=None))["problems"])
    assert "does not name" in " ".join(watch(Api([T0], active="other"))["problems"])
    assert "old" in " ".join(watch(Api([T0 - timedelta(seconds=500)]))["problems"])
    assert "no server-set" in " ".join(watch(Api([None]))["problems"])
