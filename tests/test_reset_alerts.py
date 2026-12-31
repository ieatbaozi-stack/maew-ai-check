from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from maew.models import SnapshotStatus, UsageMetric, UsageSnapshot
from maew.reset_alerts import ResetTracker, is_weekly_metric


def _snap(
    provider: str,
    pct_7d: float,
    *,
    pct_5h: float = 0.0,
    resets_7d: datetime | None = None,
    group: str = "Claude",
    status: SnapshotStatus = SnapshotStatus.OK,
    stale: bool = False,
) -> UsageSnapshot:
    return UsageSnapshot(
        provider=provider,
        display_name=provider.title(),
        status=status,
        stale=stale,
        metrics=[
            UsageMetric("5h", pct_5h, None, None, window_hours=5.0, group=group),
            UsageMetric("7d", pct_7d, resets_7d, None, window_hours=168.0, group=group),
        ],
    )


def test_is_weekly_metric_matches_label_and_window_hours():
    assert is_weekly_metric(UsageMetric("7d", 10.0))
    assert is_weekly_metric(UsageMetric("Weekly", 10.0))
    assert is_weekly_metric(UsageMetric("custom", 10.0, window_hours=168.0))
    assert not is_weekly_metric(UsageMetric("5h", 10.0, window_hours=5.0))


def test_detects_early_7d_reset_and_persists(tmp_path):
    state_file = tmp_path / "reset_state.json"
    t0 = datetime(2026, 12, 6, 8, 0, 0)
    scheduled = t0 + timedelta(days=4, hours=3)

    tracker = ResetTracker(state_file)
    assert tracker.observe(_snap("claude_web", 100.0, resets_7d=scheduled), now=t0) == []

    # 3 hours later (still ~4 days before scheduled reset), 7d drops to 0%
    t1 = t0 + timedelta(hours=3)
    alerts = tracker.observe(_snap("claude_web", 0.0, resets_7d=None), now=t1)
    assert len(alerts) == 1
    alert = alerts[0]
    assert alert.provider == "claude_web"
    assert alert.prev_percent == pytest.approx(100.0)
    assert alert.early is True
    assert alert.early_remaining == "4d 0h"

    title, msg = alert.format_notification()
    assert "early" in title.lower()
    assert "4d 0h" in msg

    # Reload from disk: alert remains active until dismissed
    reloaded = ResetTracker(state_file)
    assert len(reloaded.active_alerts()) == 1
    assert reloaded.dismiss(alert.id) is True
    assert reloaded.active_alerts() == []

    reloaded_after = ResetTracker(state_file)
    assert reloaded_after.active_alerts() == []


def test_scheduled_reset_near_expiry_not_flagged_early(tmp_path):
    t0 = datetime(2026, 12, 6, 8, 0, 0)
    scheduled = t0 + timedelta(minutes=20)
    tracker = ResetTracker(tmp_path / "reset_state.json")
    tracker.observe(_snap("claude_web", 72.0, resets_7d=scheduled), now=t0)

    alerts = tracker.observe(_snap("claude_web", 0.0), now=t0 + timedelta(minutes=25))
    assert len(alerts) == 1
    assert alerts[0].early is False
    assert alerts[0].early_remaining is None


def test_ignores_5h_resets_and_stale_or_error_snapshots(tmp_path):
    t0 = datetime(2026, 12, 6, 8, 0, 0)
    tracker = ResetTracker(tmp_path / "reset_state.json")
    tracker.observe(_snap("claude_web", 45.0, pct_5h=100.0), now=t0)

    # 5h drops to 0% while 7d stays 45% -> no alert
    assert tracker.observe(_snap("claude_web", 45.0, pct_5h=0.0), now=t0 + timedelta(hours=5)) == []

    # Stale or ERROR snapshots with 0% must not trigger false alerts
    assert (
        tracker.observe(
            _snap("claude_web", 0.0, status=SnapshotStatus.ERROR, stale=True),
            now=t0 + timedelta(hours=6),
        )
        == []
    )
    assert tracker.active_alerts() == []


def test_handles_timezone_aware_resets_at(tmp_path):
    t0 = datetime(2026, 12, 6, 8, 0, 0)
    utc_future = datetime.now(timezone.utc) + timedelta(days=2, hours=5)
    tracker = ResetTracker(tmp_path / "reset_state.json")
    tracker.observe(
        _snap("antigravity", 92.0, resets_7d=utc_future, group="Gemini Models"),
        now=t0,
    )
    alerts = tracker.observe(
        _snap("antigravity", 0.0, resets_7d=None, group="Gemini Models"),
        now=datetime.now(),
    )
    assert len(alerts) == 1
    assert alerts[0].early is True


def test_ignores_transient_dip_above_zero_on_same_window(tmp_path):
    t0 = datetime(2026, 12, 30, 1, 26, 0)
    scheduled = t0 + timedelta(days=4, hours=4)
    tracker = ResetTracker(tmp_path / "reset_state.json")

    tracker.observe(
        _snap("antigravity", 1.0, resets_7d=scheduled, group="Gemini Models"),
        now=t0,
    )
    # 40s later, API reconciles transient 1.0% reservation back to 0.3% on the same window
    alerts = tracker.observe(
        _snap("antigravity", 0.3, resets_7d=scheduled, group="Gemini Models"),
        now=t0 + timedelta(seconds=40),
    )
    assert alerts == []
    assert tracker.active_alerts() == []


def test_ignores_small_reconciliation_drop_to_zero_on_same_window(tmp_path):
    t0 = datetime(2026, 12, 30, 1, 26, 0)
    scheduled = t0 + timedelta(days=4, hours=4)
    tracker = ResetTracker(tmp_path / "reset_state.json")

    tracker.observe(
        _snap("antigravity", 1.0, resets_7d=scheduled, group="Gemini Models"),
        now=t0,
    )
    alerts = tracker.observe(
        _snap("antigravity", 0.0, resets_7d=scheduled, group="Gemini Models"),
        now=t0 + timedelta(minutes=1),
    )
    assert alerts == []


def test_ignores_non_zero_drop_even_without_resets_at(tmp_path):
    t0 = datetime(2026, 12, 30, 1, 26, 0)
    tracker = ResetTracker(tmp_path / "reset_state.json")

    tracker.observe(
        _snap("antigravity", 2.0, resets_7d=None, group="Gemini Models"),
        now=t0,
    )
    alerts = tracker.observe(
        _snap("antigravity", 0.4, resets_7d=None, group="Gemini Models"),
        now=t0 + timedelta(minutes=1),
    )
    assert alerts == []


def test_detects_large_mid_cycle_refund_to_zero_on_same_window(tmp_path):
    t0 = datetime(2026, 12, 30, 1, 26, 0)
    scheduled = t0 + timedelta(days=4, hours=4)
    tracker = ResetTracker(tmp_path / "reset_state.json")

    tracker.observe(
        _snap("antigravity", 40.0, resets_7d=scheduled, group="Gemini Models"),
        now=t0,
    )
    alerts = tracker.observe(
        _snap("antigravity", 0.0, resets_7d=scheduled, group="Gemini Models"),
        now=t0 + timedelta(minutes=5),
    )
    assert len(alerts) == 1
    assert alerts[0].early is True
    assert alerts[0].prev_percent == pytest.approx(40.0)


def test_detects_reset_when_cycle_rolls_forward_to_new_resets_at(tmp_path):
    t0 = datetime(2026, 12, 30, 1, 26, 0)
    prev_scheduled = t0 + timedelta(days=3)
    new_scheduled = t0 + timedelta(days=7)
    tracker = ResetTracker(tmp_path / "reset_state.json")

    tracker.observe(
        _snap("antigravity", 25.0, resets_7d=prev_scheduled, group="Gemini Models"),
        now=t0,
    )
    alerts = tracker.observe(
        _snap("antigravity", 0.0, resets_7d=new_scheduled, group="Gemini Models"),
        now=t0 + timedelta(minutes=5),
    )
    assert len(alerts) == 1
    assert alerts[0].early is True
