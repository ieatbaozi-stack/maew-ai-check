"""Claude.ai web usage provider (5-hour session & weekly limits).

Uses an isolated Edge WebView2 profile (%APPDATA%/maew-ai-check/webview2) —
NEVER touches the user's main Edge/Chrome browser profile and NEVER sends
cookies outside claude.ai.
"""

from __future__ import annotations

import logging
import re
from datetime import datetime, timedelta
from typing import Any, Callable
from urllib.parse import urlparse

from ..models import SnapshotStatus, UsageMetric, UsageSnapshot
from .base import Provider, format_scrape_error

log = logging.getLogger("maew.providers.claude_web")

CLAUDE_LOGIN_URL = "https://claude.ai/login"
CLAUDE_USAGE_URL = "https://claude.ai/settings/usage"

_WEEKDAYS = {
    "mon": 0, "monday": 0,
    "tue": 1, "tues": 1, "tuesday": 1,
    "wed": 2, "wednesday": 2,
    "thu": 3, "thur": 3, "thurs": 3, "thursday": 3,
    "fri": 4, "friday": 4,
    "sat": 5, "saturday": 5,
    "sun": 6, "sunday": 6,
}

_MONTHS = {
    "jan": 1, "january": 1,
    "feb": 2, "february": 2,
    "mar": 3, "march": 3,
    "apr": 4, "april": 4,
    "may": 5,
    "jun": 6, "june": 6,
    "jul": 7, "july": 7,
    "aug": 8, "august": 8,
    "sep": 9, "sept": 9, "september": 9,
    "oct": 10, "october": 10,
    "nov": 11, "november": 11,
    "dec": 12, "december": 12,
}

_SECURITY_MARKERS = (
    "verify you are human",
    "verifying you are human",
    "security verification",
    "checking if the site connection is secure",
    "performance & security by cloudflare",
)

# Injected into https://claude.ai/settings/usage inside an isolated hidden WebView2 window.
EXTRACTOR_JS = r"""
(() => {
  const ROW_LABEL_GROUPS = [
    ['Current session'],
    ['All models', 'This week'],
    ['Fable this week', 'Fable'],
    ['Daily included routine runs']
  ];
  const STOP_SECTION_LABELS = [
    'Limit resets',
    'Usage credits',
    'Extra usage',
    'Additional usage',
    'Overages',
    'Buy usage credits',
    'Last updated',
    'Learn more'
  ];
  const ALL_BOUNDARY_LABELS = ROW_LABEL_GROUPS.flat().concat(STOP_SECTION_LABELS);

  const BLOCK_TAGS = new Set([
    'ADDRESS', 'ARTICLE', 'ASIDE', 'BLOCKQUOTE', 'BR', 'DD', 'DETAILS', 'DIV',
    'DL', 'DT', 'FIELDSET', 'FIGCAPTION', 'FIGURE', 'FOOTER', 'FORM', 'H1',
    'H2', 'H3', 'H4', 'H5', 'H6', 'HEADER', 'HR', 'LI', 'MAIN', 'NAV', 'OL',
    'P', 'PRE', 'SECTION', 'SUMMARY', 'TABLE', 'TBODY', 'TD', 'TFOOT', 'TH',
    'THEAD', 'TR', 'UL'
  ]);
  const SKIP_TAGS = new Set(['SCRIPT', 'STYLE', 'NOSCRIPT', 'TEMPLATE', 'SVG']);

  function isHidden(node) {
    if (!node || node.nodeType !== 1) return false;
    if (node.hidden) return true;
    if (typeof window !== 'undefined' && typeof window.getComputedStyle === 'function') {
      try {
        const cs = window.getComputedStyle(node);
        if (cs && (cs.display === 'none' || cs.visibility === 'hidden')) return true;
      } catch (_) {}
    }
    return false;
  }

  function isBlockLike(node) {
    if (!node || node.nodeType !== 1) return false;
    if (BLOCK_TAGS.has(node.tagName)) return true;
    if (typeof window !== 'undefined' && typeof window.getComputedStyle === 'function') {
      try {
        const cs = window.getComputedStyle(node);
        if (cs && cs.display && cs.display !== 'inline' && cs.display !== 'contents') {
          return true;
        }
      } catch (_) {}
    }
    return false;
  }

  function extractLines(root) {
    const rawLines = [];
    let buf = '';

    function flush() {
      const cleaned = buf.replace(/\s+/g, ' ').trim();
      if (cleaned) rawLines.push(cleaned);
      buf = '';
    }

    function walk(node) {
      if (!node) return;
      if (node.nodeType === 3) {
        const txt = (node.nodeValue || '').replace(/\s+/g, ' ');
        if (!txt.trim()) {
          if (buf && !buf.endsWith(' ')) buf += ' ';
          return;
        }
        const trimmed = txt.trim();
        if (buf && !buf.endsWith(' ')) {
          const lastCh = buf[buf.length - 1];
          const firstCh = trimmed[0];
          // Separate adjacent inline text nodes unless joining a number to '%' or punctuation
          if (/[A-Za-z0-9]/.test(lastCh) && /[A-Za-z0-9]/.test(firstCh)) {
            buf += ' ';
          }
        }
        buf += trimmed;
        if (/\s$/.test(txt) && !buf.endsWith(' ')) buf += ' ';
        return;
      }
      if (node.nodeType !== 1) return;
      if (SKIP_TAGS.has(node.tagName) || isHidden(node)) return;
      if (node.tagName === 'BR') {
        flush();
        return;
      }
      const block = isBlockLike(node);
      if (block) flush();
      for (let child = node.firstChild; child; child = child.nextSibling) {
        walk(child);
      }
      if (block) flush();
    }

    walk(root);
    flush();

    // Rejoin split percentage tokens only when previous line is a pure number (e.g. "0" + "%")
    const lines = [];
    for (const line of rawLines) {
      if (
        lines.length > 0 &&
        /^%(?:\s*(?:used|remaining))?$/i.test(line) &&
        /^\d+(?:\.\d+)?$/.test(lines[lines.length - 1])
      ) {
        lines[lines.length - 1] += line;
      } else {
        lines.push(line);
      }
    }
    return lines;
  }

  function withoutVersion(after) {
    return after.replace(/^\d+(?:\.\d+)?\s+/, '');
  }

  function isIdleText(text) {
    const tail = withoutVersion((text || '').trim());
    return /^resets?\s+when\b/i.test(tail) ||
      /^starts\s+when\b.*\bmessage\b/i.test(tail) ||
      /^starts\s+with\b.*\b(?:first\s+)?message\b/i.test(tail) ||
      /^you\s+haven['’]t\s+used\b.*\byet\b/i.test(tail);
  }

  function isPromoLine(line) {
    return /\b(?:off|available|discount)\b/i.test(line);
  }

  function parsePercentFromLine(line, needsReading) {
    const trimmed = (line || '').trim();
    if (!trimmed) return null;

    // Priority 1: standalone percentage reading on its own line (e.g. "0%", "42% used", "18% remaining")
    const exact = trimmed.match(/^(?:(used|remaining)\s*:?\s*)?(\d+(?:\.\d+)?)\s*%(?:\s*(used|remaining))?$/i);
    if (exact) {
      const value = parseFloat(exact[2]);
      const tag = (exact[1] || exact[3] || '').toLowerCase();
      if (Number.isFinite(value) && value >= 0 && value <= 100) {
        if (!needsReading || tag || trimmed === `${exact[2]}%`) {
          return { value, kind: tag || 'unknown', exact: true };
        }
      }
    }

    if (isPromoLine(trimmed)) return null;

    // Priority 2: explicit "42% used" / "used: 42%" inline reading
    const explicitAfter = trimmed.match(/(?:^|[^\d.])(\d+(?:\.\d+)?)\s*%\s*(used|remaining)\b/i);
    if (explicitAfter) {
      const value = parseFloat(explicitAfter[1]);
      if (Number.isFinite(value) && value >= 0 && value <= 100) {
        return { value, kind: explicitAfter[2].toLowerCase(), exact: false };
      }
    }
    const explicitBefore = trimmed.match(/\b(used|remaining)\s*:?\s*(\d+(?:\.\d+)?)\s*%/i);
    if (explicitBefore) {
      const value = parseFloat(explicitBefore[2]);
      if (Number.isFinite(value) && value >= 0 && value <= 100) {
        return { value, kind: explicitBefore[1].toLowerCase(), exact: false };
      }
    }

    if (needsReading) return null;

    // Priority 3: bare inline percentage with word boundary, strictly 0..100
    const matches = Array.from(trimmed.matchAll(/(?:^|[^A-Za-z0-9.])(\d+(?:\.\d+)?)\s*%/g));
    for (let i = matches.length - 1; i >= 0; i--) {
      const value = parseFloat(matches[i][1]);
      if (Number.isFinite(value) && value >= 0 && value <= 100) {
        return { value, kind: 'unknown', exact: false };
      }
    }
    return null;
  }

  function parsePercentFromLines(lines, needsReading) {
    let fallback = null;
    for (let i = lines.length - 1; i >= 0; i--) {
      const hit = parsePercentFromLine(lines[i], needsReading);
      if (!hit) continue;
      if (hit.exact) return hit;
      if (!fallback) fallback = hit;
    }
    return fallback;
  }

  function isEmbeddedLabel(text, index, label) {
    return label.toLowerCase() === 'this week' &&
      text.slice(Math.max(0, index - 6), index).toLowerCase() === 'fable ';
  }

  function lineStartsWithLabel(line, label) {
    const lower = line.toLowerCase();
    const needle = label.toLowerCase();
    if (!lower.startsWith(needle)) return false;
    const nextCh = lower[needle.length];
    return !nextCh || /[\s:·\-–—(0-9]/.test(nextCh);
  }

  function isBoundaryLine(line) {
    for (const label of ALL_BOUNDARY_LABELS) {
      if (lineStartsWithLabel(line, label)) return true;
    }
    return false;
  }

  function truncateAtInlineBoundary(text, startPos) {
    const lower = text.toLowerCase();
    let end = text.length;
    for (const label of ALL_BOUNDARY_LABELS) {
      let index = lower.indexOf(label.toLowerCase(), startPos);
      while (index !== -1 && isEmbeddedLabel(text, index, label)) {
        index = lower.indexOf(label.toLowerCase(), index + 1);
      }
      if (index !== -1 && index < end) end = index;
    }
    return text.slice(0, end).trim();
  }

  function sliceRowFromLines(lines, labels) {
    let best = null;
    for (const label of labels) {
      const needsReading = label.toLowerCase() === 'fable';
      for (let i = 0; i < lines.length; i++) {
        const line = lines[i];
        const lower = line.toLowerCase();
        const needle = label.toLowerCase();
        let idx = lower.indexOf(needle);
        while (idx !== -1) {
          const validStart = idx === 0 || !/[A-Za-z0-9]/.test(line[idx - 1]);
          const afterIdx = idx + label.length;
          const validEnd = afterIdx === line.length || /[\s:·\-–—(0-9]/.test(line[afterIdx]);
          if (validStart && validEnd && !isEmbeddedLabel(line, idx, label)) {
            const firstLine = truncateAtInlineBoundary(line.slice(idx), label.length);
            const firstTail = firstLine.slice(label.length).trim();
            const tailLines = [];
            if (firstTail) tailLines.push(firstTail);
            for (let j = i + 1; j < lines.length; j++) {
              if (isBoundaryLine(lines[j])) break;
              tailLines.push(lines[j]);
            }
            const idle = tailLines.some(isIdleText);
            const pct = parsePercentFromLines(tailLines, needsReading);
            if (idle || pct) {
              const rowLines = [label].concat(tailLines);
              const totalLen = rowLines.join(' ').length;
              if (!best || totalLen < best.totalLen) {
                best = { label, tailLines, rowLines, idle, pct, totalLen };
              }
            }
          }
          idx = lower.indexOf(needle, idx + 1);
        }
      }
    }
    return best;
  }

  function extractResetText(tailLines, idle) {
    for (const line of tailLines) {
      const pausedMatch = line.match(/\b((?:paused|unavailable|blocked)\b.+?\b(?:resets?|renews?))(?=\s*\d+(?:\.\d+)?\s*%|\s*$)/i);
      if (pausedMatch) return pausedMatch[1].trim();
    }
    if (idle) return null;
    for (const line of tailLines) {
      if (isIdleText(line)) continue;
      const resetMatch = line.match(/\bResets?\s+(?:(?:in|at|on)\s+)?(.+?)(?=\s*$|\s+Now\s*:|\s+(?:day\s+\d+\s+of|Daily|Weekly|All|Current|Claude|Fable|You|Limit|Usage|Buy)\b|\s*\d+(?:\.\d+)?\s*%)/i);
      if (resetMatch && resetMatch[1].trim()) {
        return resetMatch[1].trim();
      }
    }
    return null;
  }

  function countBoundaryLabels(lines) {
    let count = 0;
    for (const line of lines) {
      if (isBoundaryLine(line)) count++;
    }
    return count;
  }

  function findRowByLabels(labels) {
    const needles = labels.map(l => l.toLowerCase());
    const candidates = Array.from(document.querySelectorAll('div, section, li'));
    let best = null;
    let bestScore = Infinity;
    for (const el of candidates) {
      if (isHidden(el)) continue;
      const rawLower = (el.textContent || '').toLowerCase();
      if (!needles.some(n => rawLower.includes(n))) continue;
      const lines = extractLines(el);
      const sliced = sliceRowFromLines(lines, labels);
      if (!sliced) continue;
      let score = sliced.totalLen;
      const boundaries = countBoundaryLabels(lines);
      if (boundaries > 1) score += (boundaries - 1) * 2000;
      const rect = el.getBoundingClientRect();
      if (rect && rect.height > 240) score += 5000;
      if (score < bestScore) {
        best = sliced;
        bestScore = score;
      }
    }
    return best;
  }

  function readRow(labels) {
    const row = findRowByLabels(labels);
    if (!row) return null;
    const pct = row.pct;
    const raw = row.rowLines.join(' | ');
    return {
      raw: raw.slice(0, 300),
      percent: row.idle ? 0 : (pct ? pct.value : null),
      kind: row.idle ? 'used' : (pct ? pct.kind : 'unknown'),
      reset_text: extractResetText(row.tailLines, row.idle),
    };
  }

  function onUsageRoute() {
    return /\/settings\/usage/.test(location.pathname) ||
      /settings\/usage/i.test(location.hash);
  }

  const bodyLines = document.body ? extractLines(document.body) : [];
  const bodyText = bodyLines.join(' ');
  const isLoggedOut =
    (location.hostname === 'claude.ai' &&
      (/^\/(?:login|logout)(?:\/|$)/.test(location.pathname) ||
        /^Sign in\s*[-–—]\s*Claude$/i.test(document.title))) ||
    (!!document.querySelector('a[href*="/login"]') &&
      !/Plan usage limits|Your usage/i.test(bodyText));

  const session = readRow(ROW_LABEL_GROUPS[0]);
  const weeklyAll = readRow(ROW_LABEL_GROUPS[1]);
  const weeklyFable = readRow(ROW_LABEL_GROUPS[2]);

  const usagePageVisible = !!document.querySelector('[data-usage-bars="usage_page"]') ||
    /Your usage/i.test(bodyText);
  const emptySession = !session && !!weeklyAll && weeklyAll.percent === 0 &&
    weeklyAll.kind !== 'remaining' && onUsageRoute() && usagePageVisible &&
    /No usage yet\.\s*100%\s+of your weekly limit is available/i.test(bodyText);
  const sessionResult = session || (emptySession ? {
    raw: 'No usage yet', percent: 0, kind: 'used', reset_text: null
  } : null);

  const usagePanelSignals = /Plan usage limits|Your usage|Current session|All models|This week/i.test(bodyText);
  const idleUsagePanel = /Plan usage limits|Your usage/i.test(bodyText) &&
    /Current session/i.test(bodyText) &&
    /All models|This week/i.test(bodyText) &&
    !/%/.test(bodyText);
  const requiredRowsReady = !!sessionResult && !!weeklyAll;

  if (!isLoggedOut && (onUsageRoute() || usagePanelSignals) && !requiredRowsReady && !idleUsagePanel) {
    return {
      __retry: true,
      url: location.href,
      title: document.title,
      body_text: bodyText.slice(0, 2000),
    };
  }

  return {
    logged_out: isLoggedOut,
    session: sessionResult,
    weekly_all: weeklyAll,
    weekly_fable: weeklyFable,
    url: location.href,
    title: document.title,
    body_text: bodyText.slice(0, 2000),
  };
})()
"""


def _parse_clock_time(time_text: str) -> tuple[int, int] | None:
    cleaned = re.sub(r"\s+", " ", time_text.strip())
    m_ampm = re.fullmatch(r"(\d{1,2})(?::(\d{2}))?\s*([ap]m)", cleaned, re.IGNORECASE)
    if m_ampm:
        hour = int(m_ampm.group(1))
        minute = int(m_ampm.group(2) or 0)
        meridiem = m_ampm.group(3).lower()
        if not (1 <= hour <= 12 and 0 <= minute <= 59):
            return None
        if meridiem == "am":
            hour = 0 if hour == 12 else hour
        else:
            hour = 12 if hour == 12 else hour + 12
        return hour, minute

    m_24h = re.fullmatch(r"(\d{1,2}):(\d{2})", cleaned)
    if m_24h:
        hour, minute = int(m_24h.group(1)), int(m_24h.group(2))
        if 0 <= hour <= 23 and 0 <= minute <= 59:
            return hour, minute
    return None


def _build_month_day_datetime(
    month: int,
    day: int,
    hour: int,
    minute: int,
    year: int | None,
    now: datetime,
) -> datetime | None:
    if year is not None:
        try:
            return datetime(year, month, day, hour, minute)
        except ValueError:
            return None

    for candidate_year in (now.year, now.year + 1):
        try:
            candidate = datetime(candidate_year, month, day, hour, minute)
        except ValueError:
            continue
        # Roll forward only when the date is genuinely in the next calendar year
        # (e.g. late December displaying a January reset), not when a reset passed minutes ago.
        if candidate_year == now.year and (now - candidate) > timedelta(days=7):
            continue
        return candidate
    return None


def parse_reset_text(text: str | None, now: datetime | None = None) -> datetime | None:
    if not text:
        return None
    now = now or datetime.now()
    cleaned = re.sub(r"\s+", " ", text.strip()).rstrip(".")
    cleaned = re.sub(r"^(?:at|on)\s+", "", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"\s+at\s+", " ", cleaned, count=1, flags=re.IGNORECASE)

    if re.fullmatch(r"(?:less\s+than\s+a\s+min(?:ute)?|<\s*1\s*min(?:ute)?)", cleaned, re.IGNORECASE):
        return now + timedelta(minutes=1)

    rel = re.fullmatch(
        r"(?:in\s+)?"
        r"(?:(\d+)\s*(?:days?|d)(?:,\s*|\s+and\s+|\s+)?)?"
        r"(?:(\d+)\s*(?:hours?|hrs?|h)(?:,\s*|\s+and\s+|\s+)?)?"
        r"(?:(\d+)\s*(?:minutes?|mins?|m)(?:,\s*|\s+and\s+|\s+)?)?"
        r"(?:(\d+)\s*(?:seconds?|secs?|s))?",
        cleaned,
        re.IGNORECASE,
    )
    if rel and any(g is not None for g in rel.groups()):
        days, hours, minutes, seconds = (int(g or 0) for g in rel.groups())
        return now + timedelta(days=days, hours=hours, minutes=minutes, seconds=seconds)

    # Month Day[, Year][,] Time (e.g. "Dec 20, 3:00 AM", "December 20, 2026 3:00 AM")
    mdy = re.fullmatch(
        r"([A-Za-z]+)\.?\s+(\d{1,2})(?:st|nd|rd|th)?(?:,\s*(\d{4})|\s+(\d{4}))?,?\s+(.+)",
        cleaned,
        re.IGNORECASE,
    )
    if mdy:
        month = _MONTHS.get(mdy.group(1).lower())
        if month is not None:
            day = int(mdy.group(2))
            year_str = mdy.group(3) or mdy.group(4)
            hm = _parse_clock_time(mdy.group(5))
            if hm is not None:
                return _build_month_day_datetime(
                    month, day, hm[0], hm[1], int(year_str) if year_str else None, now
                )

    # Day Month[, Year][,] Time (e.g. "20 Dec, 15:00", "20 December 2026 3:00 AM")
    dmy = re.fullmatch(
        r"(\d{1,2})(?:st|nd|rd|th)?\s+([A-Za-z]+)\.?(?:,?\s+(\d{4}))?,?\s+(.+)",
        cleaned,
        re.IGNORECASE,
    )
    if dmy:
        month = _MONTHS.get(dmy.group(2).lower())
        if month is not None:
            day = int(dmy.group(1))
            year_str = dmy.group(3)
            hm = _parse_clock_time(dmy.group(4))
            if hm is not None:
                return _build_month_day_datetime(
                    month, day, hm[0], hm[1], int(year_str) if year_str else None, now
                )

    # Today / Tomorrow + Time
    rel_day = re.fullmatch(r"(today|tomorrow),?\s+(.+)", cleaned, re.IGNORECASE)
    if rel_day:
        hm = _parse_clock_time(rel_day.group(2))
        if hm is not None:
            offset = 0 if rel_day.group(1).lower() == "today" else 1
            target_date = now.date() + timedelta(days=offset)
            return datetime(target_date.year, target_date.month, target_date.day, hm[0], hm[1])

    # Weekday[, ] Time (e.g. "Mon 6:00 PM", "Mon, 6:00 PM", "Monday 6 PM")
    weekday_match = re.fullmatch(r"([A-Za-z]+),?\s+(.+)", cleaned)
    if weekday_match:
        weekday = _WEEKDAYS.get(weekday_match.group(1).lower())
        if weekday is not None:
            hm = _parse_clock_time(weekday_match.group(2))
            if hm is not None:
                days_ahead = (weekday - now.weekday()) % 7
                target_date = now.date() + timedelta(days=days_ahead)
                candidate = datetime(target_date.year, target_date.month, target_date.day, hm[0], hm[1])
                if candidate <= now:
                    candidate += timedelta(days=7)
                return candidate

    # Time only (e.g. "3:00 AM", "3 AM", "15:00")
    hm = _parse_clock_time(cleaned)
    if hm is not None:
        candidate = datetime(now.year, now.month, now.day, hm[0], hm[1])
        if candidate < now:
            candidate += timedelta(days=1)
        return candidate

    return None


def _normalize_percent(percent: Any, kind: str) -> float | None:
    if isinstance(percent, bool) or not isinstance(percent, (int, float)):
        return None
    val = float(percent)
    if kind == "remaining":
        val = 100.0 - val
    return max(0.0, min(100.0, val))


def build_claude_web_snapshot(payload: dict[str, Any]) -> UsageSnapshot:
    url = str(payload.get("url") or "").lower()
    title = str(payload.get("title") or "").lower()
    body = str(payload.get("body_text") or "").lower()
    combined = f"{title} {body}"

    if payload.get("logged_out") or "/login" in url or "/logout" in url:
        return UsageSnapshot(
            provider="claude_web",
            display_name="Claude.ai",
            status=SnapshotStatus.AUTH_REQUIRED,
            error="Not signed in — click Connect to sign in via isolated WebView2",
        )

    if any(marker in combined for marker in _SECURITY_MARKERS) or (
        "just a moment" in title and "cloudflare" in combined
    ):
        return UsageSnapshot(
            provider="claude_web",
            display_name="Claude.ai",
            status=SnapshotStatus.AUTH_REQUIRED,
            error="Cloudflare check needed — click Connect to verify",
        )

    if payload.get("__retry"):
        return UsageSnapshot(
            provider="claude_web",
            display_name="Claude.ai",
            status=SnapshotStatus.ERROR,
            error="Claude usage page still loading — will retry",
        )

    row_defs = (
        ("session", "5h", 5.0),
        ("weekly_all", "7d", 168.0),
        ("weekly_fable", "Fable", 168.0),
    )
    metrics: list[UsageMetric] = []
    for key, label, hours in row_defs:
        card = payload.get(key)
        if not isinstance(card, dict):
            continue
        pct = _normalize_percent(card.get("percent"), str(card.get("kind") or ""))
        if pct is None:
            continue
        reset_text = card.get("reset_text")
        resets_at = parse_reset_text(reset_text if isinstance(reset_text, str) else None)
        reset_label = (
            "idle"
            if pct == 0.0
            and resets_at is None
            and not (isinstance(reset_text, str) and reset_text.strip())
            else None
        )
        metrics.append(
            UsageMetric(
                label=label,
                percent_used=pct,
                resets_at=resets_at,
                reset_label=reset_label,
                note=reset_text if isinstance(reset_text, str) else None,
                window_hours=hours,
                group="Claude",
            )
        )

    if not metrics:
        parsed_url = urlparse(url)
        if (
            parsed_url.netloc == "claude.ai"
            and ("plan usage limits" in body or "your usage" in body)
            and "%" not in body
        ):
            metrics = [
                UsageMetric("5h", 0.0, None, "idle", window_hours=5.0, group="Claude"),
                UsageMetric("7d", 0.0, None, "idle", window_hours=168.0, group="Claude"),
            ]
        else:
            return UsageSnapshot(
                provider="claude_web",
                display_name="Claude.ai",
                status=SnapshotStatus.ERROR,
                error="Could not read usage rows (layout may have changed or session expired)",
            )

    return UsageSnapshot(
        provider="claude_web",
        display_name="Claude.ai",
        status=SnapshotStatus.OK,
        metrics=metrics,
    )


class ClaudeWebProvider(Provider):
    id = "claude_web"
    display_name = "Claude.ai"
    short_label = "CL"
    kind = "web"

    def __init__(self, scraper_fn: Callable[[str, str], dict[str, Any] | None]) -> None:
        self._scraper_fn = scraper_fn

    def fetch(self) -> UsageSnapshot:
        try:
            payload = self._scraper_fn(CLAUDE_USAGE_URL, EXTRACTOR_JS)
        except Exception as exc:  # noqa: BLE001
            return UsageSnapshot(
                provider=self.id,
                display_name=self.display_name,
                status=SnapshotStatus.ERROR,
                error=format_scrape_error("Claude", exc),
            )
        if not isinstance(payload, dict):
            return UsageSnapshot(
                provider=self.id,
                display_name=self.display_name,
                status=SnapshotStatus.ERROR,
                error="Claude scrape unavailable — will retry",
            )
        return build_claude_web_snapshot(payload)
