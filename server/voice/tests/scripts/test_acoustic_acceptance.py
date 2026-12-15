from pathlib import Path

import pytest


@pytest.fixture
def check(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "scripts"))
    import check_acoustic_acceptance
    return check_acoustic_acceptance


def test_recording_gates_are_separate_and_failures_stay_visible(check):
    rows = [dict(scenario=name, result="ok", start_ms=100, end_ms=400)
            for name, count in check.MINIMUM.items() for _ in range(count)]
    assert check.summarize(rows)["ok"]
    loud = next(r for r in rows if r["scenario"] == "interrupt_loud")
    loud["end_ms"] = 1000
    report = check.summarize(rows)
    assert not report["ok"] and report["groups"]["interrupt"]["ok"]
    assert report["groups"]["interrupt_loud"]["latency_ms"]["p95"] > 300
    loud["end_ms"] = 400
    rows.append(dict(scenario="echo", result="failed"))
    assert not check.summarize(rows)["ok"]
    with pytest.raises(ValueError):
        check.summarize([dict(scenario="reply", result="ok", start_ms=100, end_ms=10)])


def test_blank_or_incomplete_trials_never_pass(check, tmp_path, monkeypatch):
    import sys

    path = tmp_path / "trials.csv"
    monkeypatch.setattr(sys, "argv", ["check", str(path), "--template"])
    assert check.main() == 0
    assert len(path.read_text().splitlines()) == 61
    monkeypatch.setattr(sys, "argv", ["check", str(path)])
    assert check.main() == 1
    assert not check.summarize([])["ok"]
