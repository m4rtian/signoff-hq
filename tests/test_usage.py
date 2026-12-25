import json
import time

from hq import usage


def write(tmp_path, monkeypatch, updated, fh, fh_reset=1000, sd=40):
    p = tmp_path / "limits.json"
    p.write_text(json.dumps({"updated": updated, "five_hour": {"pct": fh, "resets_at": fh_reset},
                             "seven_day": {"pct": sd, "resets_at": 2000}}))
    monkeypatch.setenv("HQ_LIMITS", str(p))
    return usage.read()


def test_share_when_both_readings_are_fresh(tmp_path, monkeypatch):
    t = time.time()
    before = write(tmp_path, monkeypatch, t - 60, 20)
    after = write(tmp_path, monkeypatch, t + 600, 26)
    assert usage.share_of_window(before, after, t, t + 650) == 6


def test_no_share_when_a_reading_is_stale_or_the_window_reset(tmp_path, monkeypatch):
    t = time.time()
    stale = write(tmp_path, monkeypatch, t - 3600, 20)
    after = write(tmp_path, monkeypatch, t + 600, 26)
    assert usage.share_of_window(stale, after, t, t + 650) is None
    before = write(tmp_path, monkeypatch, t - 60, 20)
    same = write(tmp_path, monkeypatch, t - 60, 20)  # nobody refreshed it during the run
    assert usage.share_of_window(before, same, t, t + 1800) is None
    reset = write(tmp_path, monkeypatch, t + 600, 3, fh_reset=9999)
    assert usage.share_of_window(before, reset, t, t + 650) is None


def test_describe_shows_age_and_missing_reading(tmp_path, monkeypatch):
    monkeypatch.setenv("HQ_LIMITS", str(tmp_path / "missing.json"))
    assert "no reading yet" in usage.describe(usage.read())
    r = write(tmp_path, monkeypatch, time.time() - 1200, 74)
    text = usage.describe(r)
    assert "5h 74%" in text and "7d 40%" in text and "20 min ago" in text
