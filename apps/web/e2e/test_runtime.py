"""TEST ONLY: the real connector against the emulators with a scripted fake model (no GPU). Started by playground.spec.ts.
Prompt words steer it: "long" ends at the token limit; "slow" keeps generating until stopped."""
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "connector"))
from enigma_connector.config import Config                    # noqa: E402
from enigma_connector.firebase import FirebaseApi             # noqa: E402
from enigma_connector.runner import Connector                 # noqa: E402
from enigma_connector.spool import Spool                      # noqa: E402
from enigma_connector.sse import Finish                       # noqa: E402


class ScriptedLlm:
    def stream(self, messages, *, max_tokens, temperature, model):
        prompt = messages[-1]["content"]
        for i in range(400 if "slow" in prompt else 12):
            time.sleep(0.08)
            yield f"word{i} "
        yield Finish("length" if "long" in prompt else "stop")


cfg = Config.from_env()
runner = Connector(cfg, FirebaseApi(cfg), ScriptedLlm(), None, None, Spool(tempfile.mkdtemp()), is_mock=True, features={"heartbeat", "jobs"})
runner.start()
print("READY", flush=True)
try:
    while not runner.stop_event.wait(1.0):
        pass
finally:
    runner.stop()
