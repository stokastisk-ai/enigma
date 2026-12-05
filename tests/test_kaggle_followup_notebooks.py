"""Notebooks 05-07: structure only (no GPU, no network). Nothing here is evidence that they pass on Kaggle."""
import ast
import json
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
DIR = ROOT / "docs" / "kaggle" / "diagnostics"
N5, N6, N7 = ("05_stokastisk_candidate_qwen25_regression_t4", "06_enigma_stokastisk_candidate_tp1_live_health", "07_enigma_stokastisk_interactive_playground")


def cells(name):
    nb = json.loads((DIR / f"{name}.ipynb").read_text())
    assert all(c["outputs"] == [] and c["execution_count"] is None for c in nb["cells"] if c["cell_type"] == "code")
    return ["".join(c["source"]) for c in nb["cells"] if c["cell_type"] == "code"]


def one(name, prefix):
    hits = [c for c in cells(name) if c.startswith(prefix)]
    assert len(hits) == 1, (name, prefix, len(hits))
    return hits[0]


@pytest.mark.parametrize("name", [N5, N6, N7])
def test_clean_pinned_and_free_of_secrets_and_mock_mode(name):
    text = "\n".join(cells(name))
    for src in cells(name):
        ast.parse(src)
    assert re.search(r'CONNECTOR_REV = "[0-9a-f]{40}"', text) and "__REV__" not in text and "__CONNECTOR_FETCH__" not in text
    assert "fe80d7c36fa78cf8a26feb1e00bb5f1f006ca45a027450353603976320ae0b3e" in text
    assert not re.search(r"hf_[A-Za-z0-9]{20,}|efb1\.[A-Za-z0-9_-]{16,}", text)
    assert 'mode="mock"' not in text and "ENIGMA_MODE\": \"mock" not in text
    assert not re.search(r"^\s*(import|from) (torch|vllm)\b", text, re.M)


def test_05_is_standalone_unattended_and_pins_model_revisions():
    text = "\n".join(cells(N5))
    config = one(N5, "# 05-0.")
    assert len(re.findall(r'"[0-9a-f]{40}"', config)) == 3
    assert 'VALIDATION_MODE = "standalone"' in text and "LiveConnector" not in text and 'get_secret("HF_TOKEN")' not in text
    run = one(N5, "# 05-5.")
    assert "revision=revision" in run and "token=False" in run
    assert "NOT_TESTED" in one(N5, "# 05-6.")


def test_06_is_finite_tp1_with_an_independent_health_check_before_the_window():
    config = one(N6, "# 04-0.")
    for line in ('SELECTED_MODES = "TP1"', 'LIVE_MODE = "TP1"', 'SESSION_MODE = "FINITE_ACCEPTANCE"', "SESSION_MINUTES = 40"):
        assert line in config
    text = "\n".join(cells(N6))
    assert text.index("# 04-12.") < text.index("# 06-H.") < text.index("# 04-13.") < text.index("# 04-14.")
    assert "# 04-8." not in text and "independent_health" in one(N6, "# 04-15.")


def test_07_holds_until_the_explicit_switch_and_serves_pp2():
    config = one(N7, "# 04-0.")
    for line in ('SELECTED_MODES = "PP2"', 'LIVE_MODE = "PP2"', 'SESSION_MODE = "INTERACTIVE_PLAYGROUND"', "SESSION_MINUTES = 120"):
        assert line in config
    shutdown = one(N7, "# 04-14.")
    assert 'SESSION_MODE == "INTERACTIVE_PLAYGROUND" and not STOP_CONNECTOR_NOW):' in shutdown and "STOP_CONNECTOR_NOW = False" in shutdown
    assert one(N7, "# 04-9.") and "# 04-7. TP=1" not in "\n".join(cells(N7))


@pytest.mark.parametrize("name", [N5, N6, N7])
def test_pin_contains_what_the_notebook_imports(name):
    import subprocess
    git = lambda *a: subprocess.run(["git", "-C", str(ROOT), *a], capture_output=True, text=True)  # noqa: E731
    if git("rev-parse", "--is-shallow-repository").stdout.strip() != "false":
        pytest.skip("needs a full git checkout")
    rev = re.search(r'CONNECTOR_REV = "([0-9a-f]{40})"', "\n".join(cells(name))).group(1)
    assert git("merge-base", "--is-ancestor", rev, "HEAD").returncode == 0
    for module in ("bench", "parallel", "serverctl", "experiment", "ncclcheck", "evidencepack", "healthcheck", "live", "gemma", "rankprobe", "firebase"):
        pinned = git("show", f"{rev}:connector/enigma_connector/{module}.py")
        assert pinned.returncode == 0 and pinned.stdout == (ROOT / f"connector/enigma_connector/{module}.py").read_text(), module
