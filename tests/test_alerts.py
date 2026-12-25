from datetime import date, datetime

import pytest

from hq import alerts


@pytest.fixture
def sent(monkeypatch):
    out = {"banner": [], "slack": []}
    monkeypatch.setattr(alerts, "send_banner", lambda project, msg: out["banner"].append(msg))
    monkeypatch.setattr(alerts, "send_slack", lambda text: out["slack"].append(text) or "HTTP 200")
    return out


def test_window_wraps_midnight():
    w = alerts.parse_window("21:00-08:00")
    assert alerts.in_window(datetime(2026, 12, 12, 23, 0), w)
    assert alerts.in_window(datetime(2026, 12, 12, 7, 59), w)
    assert not alerts.in_window(datetime(2026, 12, 12, 8, 0), w)
    assert not alerts.in_window(datetime(2026, 12, 12, 14, 0), w)
    assert alerts.in_window(datetime(2026, 12, 12, 13, 0), alerts.parse_window("12:00-14:00"))
    assert not alerts.in_window(datetime(2026, 12, 12, 13, 0), alerts.parse_window(""))
    with pytest.raises(ValueError):
        alerts.parse_window("late")


def test_daytime_alert_sends_banner_with_title_and_slack_without(tmp_path, sent):
    status = alerts.alert(tmp_path, "21:00-08:00", datetime(2026, 12, 12, 14, 0), 7, "web-app",
                          "rotate the private api thing", "ready for review")
    assert status == "HTTP 200"
    assert sent["banner"] == ["HQ #7 ready for review: rotate the private api thing"]
    assert sent["slack"] == ["HQ #7 · web-app · ready for review"]
    assert alerts.held(tmp_path) == []


def test_quiet_hours_and_leave_mode_hold_everything(tmp_path, sent):
    assert alerts.alert(tmp_path, "21:00-08:00", datetime(2026, 12, 12, 23, 0), 7, "demo", "t", "blocked") \
        == "held (quiet hours)"
    alerts.set_mode(tmp_path, "leave")
    assert alerts.alert(tmp_path, "", datetime(2026, 12, 12, 14, 0), 8, "demo", "t", "has questions") \
        == "held (leave mode)"
    assert sent == {"banner": [], "slack": []}
    assert alerts.held_lines(tmp_path) == ["23:00 #7 blocked (demo)", "14:00 #8 has questions (demo)"]
    assert alerts.clear_held(tmp_path) == 2 and alerts.held(tmp_path) == []
    alerts.set_mode(tmp_path, "normal")
    assert alerts.mode(tmp_path) == "normal"
    with pytest.raises(ValueError):
        alerts.set_mode(tmp_path, "vacation")


def test_slack_refuses_secret_looking_text(monkeypatch):
    monkeypatch.setenv("HQ_NOTIFY", "1")
    assert alerts.send_slack("HQ #1 · demo · " + "sk-ant-" + "x" * 30).startswith("refused")


def test_daily_summary_is_counts_only():
    s = {"needs_you": [object()] * 2, "running": [], "blocked": [object()], "done": [object()] * 3,
         "inbox": [], "cost_today": 0.35}
    text = alerts.daily_summary(s, ["23:00 #7 blocked (demo)"], "5h 40% · 7d 50% (read just now)",
                                date(2026, 12, 13))
    assert text == ("*HQ daily* · Sun 2026-12-13\n"
                    "\n"
                    "🙋 *Needs you:* 2\n"
                    "\u2699\ufe0f *Running:* 0\n"
                    "⛔ *Blocked:* 1\n"
                    "✅ *Done:* 3\n"
                    "📥 *Inbox:* 0\n"
                    "📊 *Usage:* 5h 40% · 7d 50% (read just now) · HQ runs $0.35 est.\n"
                    "\n"
                    "*Held overnight*\n"
                    "• 23:00 #7 blocked (demo)")


def test_daily_summary_without_held_usage_or_date():
    s = {"needs_you": [], "running": [], "blocked": [], "done": [], "inbox": [object()]}
    text = alerts.daily_summary(s, [], "no reading yet")
    assert text.splitlines()[0] == "*HQ daily*"
    assert "📊 *Usage:* no reading yet" in text
    assert "Held" not in text
    assert text.endswith("📊 *Usage:* no reading yet")


def test_daily_summary_caps_held_alerts():
    s = {"needs_you": [], "running": [], "blocked": [], "done": [], "inbox": []}
    items = [f"23:{i:02d} #{i} done (demo)" for i in range(20)]
    lines = alerts.daily_summary(s, items, "").splitlines()
    assert sum(line.startswith("• ") for line in lines) == 16
    assert lines[-1] == "• …and 5 more (hq today)"


def test_run_alert_stays_one_line():
    assert alerts.slack_text(7, "demo", "blocked") == "HQ #7 · demo · blocked"
