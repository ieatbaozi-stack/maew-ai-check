"""Tracks weekly (7d) quota snapshots across refreshes and emits reset alerts."""

from __future__ import annotations

import json
import logging
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from .models import SnapshotStatus, UsageMetric, UsageSnapshot

log = logging.getLogger("maew.reset_alerts")

_PERCENT_ACTIVE_THRESHOLD = 0.5
_PERCENT_ZERO_THRESHOLD = 0.001
_SAME_WINDOW_MIN_DROP_PERCENT = 5.0
_SAME_WINDOW_TOLERANCE_SECONDS = 300.0
_DEFAULT_EARLY_THRESHOLD_SECONDS = 3600.0


def is_weekly_metric(metric: UsageMetric) -> bool:
    """Return True when the metric represents a 7-day / weekly quota window."""
    label = (metric.label or "").strip().lower()
    return label in {"7d", "weekly"} or metric.window_hours == 168


def format_duration(delta: timedelta) -> str:
    """Format a positive timedelta concisely (e.g. '5d 16h', '3h 20m', '45m')."""
    total_mins = max(1, int(delta.total_seconds() // 60))
    days, rem_mins = divmod(total_mins, 1440)
    hours, mins = divmod(rem_mins, 60)
    if days > 0:
        return f"{days}d {hours}h"
    if hours > 0:
        return f"{hours}h {mins}m"
    return f"{mins}m"


def _parse_iso(value: str | None) -> datetime | None:
    if not value or not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


def _remaining_before(resets_iso: str | None, now: datetime) -> timedelta | None:
    target = _parse_iso(resets_iso)
    if target is None:
        return None
    ref = now
    if target.tzinfo is not None and ref.tzinfo is None:
        ref = ref.astimezone()
    elif target.tzinfo is None and ref.tzinfo is not None:
        ref = ref.replace(tzinfo=None)
    return target - ref


def _same_reset_window(prev_resets_iso: str | None, cur_resets_at: datetime | None) -> bool:
    prev_dt = _parse_iso(prev_resets_iso)
    if prev_dt is None or cur_resets_at is None:
        return False
    cur_dt = cur_resets_at
    if prev_dt.tzinfo is not None and cur_dt.tzinfo is None:
        cur_dt = cur_dt.astimezone()
    elif prev_dt.tzinfo is None and cur_dt.tzinfo is not None:
        prev_dt = prev_dt.astimezone()
    return abs((cur_dt - prev_dt).total_seconds()) <= _SAME_WINDOW_TOLERANCE_SECONDS


@dataclass
class ResetAlert:
    id: str
    provider: str
    display_name: str
    group: str | None
    metric_label: str
    prev_percent: float
    early: bool
    early_remaining: str | None
    detected_at: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ResetAlert | None:
        try:
            return cls(
                id=str(data["id"]),
                provider=str(data["provider"]),
                display_name=str(data["display_name"]),
                group=str(data["group"]) if data.get("group") else None,
                metric_label=str(data["metric_label"]),
                prev_percent=float(data["prev_percent"]),
                early=bool(data.get("early", False)),
                early_remaining=str(data["early_remaining"]) if data.get("early_remaining") else None,
                detected_at=str(data["detected_at"]),
            )
        except (KeyError, TypeError, ValueError):
            return None

    def format_notification(self) -> tuple[str, str]:
        """Return (title, message) suitable for Windows tray notifications."""
        who = self.display_name
        if self.group and not self.display_name.lower().startswith(self.group.lower()):
            who = f"{self.display_name} ({self.group})"
        prev_int = int(round(self.prev_percent))
        if self.early and self.early_remaining:
            title = f"{who} quota reset early!"
            msg = f"{self.metric_label} reset to 0% (was {prev_int}%, {self.early_remaining} ahead of schedule)"
        else:
            title = f"{who} quota reset"
            msg = f"{self.metric_label} reset to 0% (was {prev_int}%)"
        return title, msg


class ResetTracker:
    """Persists last-seen 7d usage and raises alerts when a 7d metric drops to 0%."""

    def __init__(
        self,
        state_path: Path | None = None,
        *,
        early_threshold_seconds: float = _DEFAULT_EARLY_THRESHOLD_SECONDS,
    ) -> None:
        self._path = state_path
        self._early_threshold_seconds = early_threshold_seconds
        self._last_seen: dict[str, dict[str, Any]] = {}
        self._active_alerts: list[ResetAlert] = []
        self._load()

    def _load(self) -> None:
        if self._path is None or not self._path.exists():
            return
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            log.debug("Could not load reset state from %s", self._path)
            return
        if not isinstance(raw, dict):
            return
        seen = raw.get("last_seen")
        if isinstance(seen, dict):
            for key, entry in seen.items():
                if isinstance(key, str) and isinstance(entry, dict) and "percent_used" in entry:
                    self._last_seen[key] = dict(entry)
        alerts = raw.get("active_alerts")
        if isinstance(alerts, list):
            for item in alerts:
                if isinstance(item, dict):
                    parsed = ResetAlert.from_dict(item)
                    if parsed is not None:
                        self._active_alerts.append(parsed)

    def _save(self) -> None:
        if self._path is None:
            return
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            payload = {
                "last_seen": self._last_seen,
                "active_alerts": [a.to_dict() for a in self._active_alerts],
            }
            self._path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        except Exception:  # noqa: BLE001
            log.debug("Failed to persist reset state to %s", self._path)

    def observe(
        self,
        snapshot: UsageSnapshot,
        *,
        now: datetime | None = None,
    ) -> list[ResetAlert]:
        if snapshot.status != SnapshotStatus.OK or snapshot.stale:
            return []

        ref_now = now or datetime.now()
        triggered: list[ResetAlert] = []
        changed = False

        for metric in snapshot.metrics:
            if not is_weekly_metric(metric) or metric.percent_used is None:
                continue

            key = f"{snapshot.provider}::{metric.group or ''}::{metric.label}"
            prev = self._last_seen.get(key)
            cur_pct = float(metric.percent_used)

            if prev is not None:
                try:
                    prev_pct = float(prev.get("percent_used", 0.0))
                except (TypeError, ValueError):
                    prev_pct = 0.0

                same_window = _same_reset_window(prev.get("resets_at"), metric.resets_at)
                min_prev = (
                    _SAME_WINDOW_MIN_DROP_PERCENT
                    if same_window
                    else _PERCENT_ACTIVE_THRESHOLD
                )
                if prev_pct > min_prev and cur_pct <= _PERCENT_ZERO_THRESHOLD:
                    remaining = _remaining_before(prev.get("resets_at"), ref_now)
                    early = (
                        remaining is not None
                        and remaining.total_seconds() > self._early_threshold_seconds
                    )
                    early_label = format_duration(remaining) if early and remaining is not None else None
                    alert = ResetAlert(
                        id=key,
                        provider=snapshot.provider,
                        display_name=snapshot.display_name,
                        group=metric.group,
                        metric_label=metric.label,
                        prev_percent=round(prev_pct, 1),
                        early=early,
                        early_remaining=early_label,
                        detected_at=ref_now.isoformat(),
                    )
                    self._active_alerts = [a for a in self._active_alerts if a.id != key]
                    self._active_alerts.append(alert)
                    triggered.append(alert)

            new_entry = {
                "percent_used": round(cur_pct, 1),
                "resets_at": metric.resets_at.isoformat() if metric.resets_at else None,
                "updated_at": ref_now.isoformat(),
            }
            if (
                prev is None
                or prev.get("percent_used") != new_entry["percent_used"]
                or prev.get("resets_at") != new_entry["resets_at"]
            ):
                changed = True
            self._last_seen[key] = new_entry

        if triggered or changed:
            self._save()
        return triggered

    def active_alerts(self) -> list[ResetAlert]:
        return list(self._active_alerts)

    def dismiss(self, alert_id: str | None = None) -> bool:
        before = len(self._active_alerts)
        if alert_id is None or alert_id == "":
            self._active_alerts.clear()
        else:
            self._active_alerts = [a for a in self._active_alerts if a.id != alert_id]
        removed = len(self._active_alerts) != before
        if removed:
            self._save()
        return removed

    def prune_disabled(self, enabled_ids: set[str]) -> None:
        before = len(self._active_alerts)
        self._active_alerts = [a for a in self._active_alerts if a.provider in enabled_ids]
        if len(self._active_alerts) != before:
            self._save()
