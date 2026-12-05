"""Cells of notebooks 06 (finite TP=1 Playground + independent health acceptance) and 07 (interactive Playground runtime). Both reuse the
notebook 04 procedure; only these texts and the substitutions in scripts/build_kaggle_firebase_notebooks.py differ."""

_COMMON = ("Accelerator = **GPU T4 x2**, Internet **on**. Kaggle Secrets: `ENIGMA_RUNTIME_TOKEN` (a REAL runtime key) and `HF_TOKEN`; accept the "
           "Gemma license with that Hugging Face account. Run All in a new session; nothing needs editing. The experimental `7rc1` candidate is "
           "derived in-session from build 5 (build 5 cannot start Gemma 3 on a T4). Gemma 3 1B IT runs unquantized in float32. The session "
           "downgrades `pydantic-settings` 2.16.3 → 2.16.2 (2.16.3 is a security release): use a disposable session.\n\n"
           "Cells shared with notebook 04 keep their `04-n` labels.\n\n")

INTRO_06 = ("# 06. Follow-up acceptance: TP=1 Enigma Playground and independent live health\n" + _COMMON +
            "Closes the two gaps of the 2026-12-04 run: the **TP=1 Playground** and an **independent live health check** (server `/health` plus "
            "a Firestore read showing the heartbeat advance, without trusting the connector's own report). When `ACCEPTANCE WINDOW OPEN` "
            "appears, send **two** different short prompts at https://engima-60fb0.web.app/app/playground. The session then stops its own "
            "connector and server. Without prompts the Playground verdict stays `PLAYGROUND_NOT_TESTED`.")

INTRO_07 = ("# 07. Interactive Enigma Playground runtime\n" + _COMMON +
            "Serves Gemma 3 1B IT with TP=1/PP=2 to the Playground. This is a **serving session, not an acceptance run**. `Run All` stops "
            "deliberately at 04-14 (`SHUTDOWN_HELD`) and the connector keeps serving while the Kaggle session is alive, for at most "
            "`SESSION_MINUTES`. **To shut down:** set `STOP_CONNECTOR_NOW = True` in 04-14, run it, then run 04-15. Kaggle's own session and "
            "idle limits apply; nothing here tries to extend them.")

HEALTH = r'''# 06-H. INDEPENDENT live health check from this kernel, not from the connector's report: the vLLM server's /health, and a Firestore read with
# the runtime identity showing that this run is active and that the stored heartbeat ADVANCES while it is watched.
require("live_registration")
from enigma_connector import healthcheck
_health = healthcheck.watch(api, live.status()["run_id"], server_health=server.health)
record("live_health", "PASS" if not _health["problems"] else "FAIL", "; ".join(_health["problems"]) or
       f"server healthy, run active, heartbeat advanced within {_health['watched_s']}s", observation=_health)
'''
