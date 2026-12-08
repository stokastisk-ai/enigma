"""Notebook 08's decisions, on synthetic job documents (no GPU, no network)."""
import json
from datetime import datetime, timedelta, timezone

import pytest

from enigma_connector import __version__, latencyrun as lr

T = datetime(2026, 1, 1, tzinfo=timezone.utc)


def ms(n):
    return T + timedelta(milliseconds=n)


def doc(prompt=lr.PROMPTS[0], profile="interactive", **over):
    d = {"status": "succeeded", "attempt": 1, "createdAt": ms(1000), "claimedAt": ms(1300), "firstTokenAt": ms(1600), "finishedAt": ms(3000),
         "request": {"messages": [{"role": "user", "content": prompt}], "maxTokens": 256, "temperature": 0.2},
         "result": {"ttft_ms": 90, "finish_reason": "stop", "timing": {"profile": profile, "flush_interval_ms": lr.EXPECTED_FLUSH_MS[profile],
                                                                      "connector_version": "0.1.0", "first_commit_ms": 40, "commits": 3}}}
    d.update(over)
    return d


def classify(d, job="j1", profile="interactive", taken=None):
    return lr.classify_job(d, job, profile=profile, ready_at=ms(0), max_tokens=256, temperature=0.2, version="0.1.0", taken=set() if taken is None else taken)


def test_versions_and_pseudonym_are_the_ones_the_browser_uses():
    assert __version__ == "0.1.0"
    assert lr.pseudonym("job-1") == "026ab639c21d"
    assert len(set(lr.PROMPTS)) == len(lr.PROMPTS) == 20


def test_a_matching_job_is_counted_and_holds_no_text():
    row = classify(doc())
    assert (row["excluded"], row["prompt_id"], row["cohort"], row["queue_wait_ms"], row["stream_ms"]) == (None, 1, "single_turn", 300.0, 1400.0)
    assert lr.PROMPTS[0] not in json.dumps(row, default=str)


@pytest.mark.parametrize("change,reason", [
    ({"status": "failed"}, "status failed"), ({"attempt": 2}, "retried"), ({"createdAt": ms(-60000)}, "sent before"),
    ({"request": {"messages": [{"role": "user", "content": "something else"}], "maxTokens": 256, "temperature": 0.2}}, "not one of the listed"),
    ({"request": {"messages": [{"role": "user", "content": lr.PROMPTS[0]}], "maxTokens": 64, "temperature": 0.2}}, "different max tokens"),
    ({"result": {"timing": {"profile": "conservative", "flush_interval_ms": 1000}}}, "another profile"), ({"result": None}, "another profile"),
])
def test_unrelated_or_unpaired_jobs_are_excluded(change, reason):
    assert reason in classify(doc(**change))["excluded"]


def test_one_prompt_counts_once_per_profile_and_history_is_labelled():
    taken = set()
    assert classify(doc(), taken=taken)["excluded"] is None
    assert "already counted" in classify(doc(), "j2", taken=taken)["excluded"]
    assert classify(doc(profile="conservative"), "j3", profile="conservative", taken=taken)["excluded"] is None
    longer = doc()
    longer["request"]["messages"].insert(0, {"role": "assistant", "content": "earlier"})
    assert classify(longer)["cohort"] == "with_history"


def test_missing_values_are_not_zero():
    assert lr.spread([None, None]) == {"n": 0, "p50": None, "p95": None, "p99": None}
    assert lr.spread([None, 10, 30])["n"] == 2


def test_pass_needs_enough_counted_jobs_and_a_closed_run():
    rows = [classify(doc())]
    summary = lr.summarize(rows, ["interactive"])
    assert lr.execution_verdict(summary, {"interactive": {"run_closed": True}}, 1)[0] == "PASS"
    assert lr.execution_verdict(summary, {"interactive": {"run_closed": False}}, 1)[0] == "INCONCLUSIVE"
    assert lr.execution_verdict(summary, {"interactive": {"run_closed": True}}, 2)[0] == "INCONCLUSIVE"
    assert lr.execution_verdict({}, {}, 1)[0] == "INCONCLUSIVE"


def export(**over):
    sample = {"job": lr.pseudonym("j1"), "status": "succeeded", "profile": "interactive", "connector_version": "0.1.0", "model": "Qwen/Qwen2.5-0.5B-Instruct",
              "values": {"ttft": 800, "first_received": 780, "complete": None, "max_gap": -1}, "update_gaps_ms": [250, "x", 260], "email": "someone@example.com"}
    return json.dumps({"schema": "enigma-latency-export", "schema_version": 1, "samples": [{**sample, **over}]})


def test_the_browser_export_is_reduced_to_checked_fields_and_merged_by_pseudonym():
    samples = lr.load_browser_export(export())
    assert "email" not in samples[0] and samples[0]["values"]["max_gap"] is None and samples[0]["update_gaps_ms"] == [250, 260]
    rows = [classify(doc()), classify(doc(lr.PROMPTS[1]), "j-not-in-browser")]
    summary = lr.merge_browser(rows, samples)["interactive"]
    assert (summary["matched"], summary["counted"], summary["browser_ttft_ms"]["p50"], summary["browser_complete_ms"]["n"]) == (1, 2, 800, 0)
    assert rows[0]["browser_ttft_ms"] == 800 and "browser_ttft_ms" not in rows[1]


@pytest.mark.parametrize("bad", ["[]", '{"schema":"other","schema_version":1,"samples":[]}', export(job="not-a-hash"), export(values=None)])
def test_other_files_are_rejected(bad):
    with pytest.raises(ValueError):
        lr.load_browser_export(bad)
