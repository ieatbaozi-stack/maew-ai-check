from __future__ import annotations

import json
import shutil
import subprocess
from datetime import datetime

import pytest

from maew.models import SnapshotStatus
from maew.providers.claude_web import (
    EXTRACTOR_JS as CLAUDE_EXTRACTOR_JS,
    ClaudeWebProvider,
    build_claude_web_snapshot,
    parse_reset_text,
)
from maew.providers.codex import (
    EXTRACTOR_JS as CODEX_EXTRACTOR_JS,
    CodexProvider,
    build_codex_snapshot,
)

_DOM_HARNESS_JS = r"""
const fs = require('fs');
const payload = JSON.parse(fs.readFileSync(0, 'utf8'));

const BLOCK_TAGS = new Set([
  'ADDRESS', 'ARTICLE', 'ASIDE', 'BLOCKQUOTE', 'BR', 'DD', 'DETAILS', 'DIV',
  'DL', 'DT', 'FIELDSET', 'FIGCAPTION', 'FIGURE', 'FOOTER', 'FORM', 'H1',
  'H2', 'H3', 'H4', 'H5', 'H6', 'HEADER', 'HR', 'LI', 'MAIN', 'NAV', 'OL',
  'P', 'PRE', 'SECTION', 'SUMMARY', 'TABLE', 'TBODY', 'TD', 'TFOOT', 'TH',
  'THEAD', 'TR', 'UL'
]);

function makeText(value) {
  return { nodeType: 3, nodeValue: String(value), parentNode: null, nextSibling: null };
}

function makeEl(spec) {
  if (typeof spec === 'string') return makeText(spec);
  const tag = String(spec.tag || 'div').toUpperCase();
  const attrs = Object.assign({}, spec.attrs || {});
  const rect = Object.assign({ width: 400, height: 48 }, spec.rect || {});
  const style = Object.assign({}, spec.style || {});
  const el = {
    nodeType: 1,
    tagName: tag,
    attrs,
    hidden: Boolean(spec.hidden),
    style,
    childNodes: [],
    parentNode: null,
    nextSibling: null,
    get firstChild() {
      return this.childNodes.length ? this.childNodes[0] : null;
    },
    getAttribute(name) {
      return Object.prototype.hasOwnProperty.call(this.attrs, name) ? String(this.attrs[name]) : null;
    },
    getBoundingClientRect() {
      return rect;
    },
    closest(selector) {
      let cur = this;
      while (cur) {
        if (matchesSelector(cur, selector)) return cur;
        cur = cur.parentNode;
      }
      return null;
    },
    click() {},
    get textContent() {
      // Exact browser behavior: concatenates descendant text with ZERO separator.
      let out = '';
      for (const ch of this.childNodes) {
        out += ch.nodeType === 3 ? ch.nodeValue : ch.textContent;
      }
      return out;
    },
    get innerText() {
      if (payload.disableInnerText) return '';
      function render(node) {
        if (node.nodeType === 3) return node.nodeValue;
        if (node.hidden || node.style.display === 'none' || node.style.visibility === 'hidden') return '';
        if (node.tagName === 'BR') return '\n';
        const isBlock = BLOCK_TAGS.has(node.tagName) ||
          (node.style.display && node.style.display !== 'inline' && node.style.display !== 'contents');
        let inner = '';
        for (const ch of node.childNodes) inner += render(ch);
        return isBlock ? `\n${inner}\n` : inner;
      }
      return render(this).replace(/\n{2,}/g, '\n').trim();
    },
  };
  const children = (spec.children || []).map(makeEl);
  for (let i = 0; i < children.length; i++) {
    children[i].parentNode = el;
    children[i].nextSibling = i + 1 < children.length ? children[i + 1] : null;
    el.childNodes.push(children[i]);
  }
  return el;
}

function matchesSingle(el, sel) {
  sel = sel.trim();
  if (!sel || el.nodeType !== 1) return false;
  const attrMatch = sel.match(/^([a-z0-9_-]*)\[([^\]=]+)(?:(\*?=)"([^"]*)")?\]$/i);
  if (attrMatch) {
    const [, tag, attr, op, val] = attrMatch;
    if (tag && el.tagName !== tag.toUpperCase()) return false;
    const actual = el.getAttribute(attr);
    if (actual === null) return false;
    if (!op) return true;
    return op === '*=' ? actual.includes(val) : actual === val;
  }
  return el.tagName === sel.toUpperCase();
}

function matchesSelector(el, selector) {
  return selector.split(',').some(part => matchesSingle(el, part));
}

function collect(root, selector, out) {
  if (root.nodeType !== 1) return;
  if (matchesSelector(root, selector)) out.push(root);
  for (const ch of root.childNodes) {
    if (ch.nodeType === 1) collect(ch, selector, out);
  }
}

const body = makeEl(payload.body);
const urlObj = new URL(payload.url);

global.location = {
  href: urlObj.href,
  hostname: urlObj.hostname,
  pathname: urlObj.pathname,
  hash: urlObj.hash,
};
global.document = {
  title: payload.title || '',
  body,
  querySelectorAll(selector) {
    const out = [];
    collect(body, selector, out);
    return out;
  },
  querySelector(selector) {
    const out = [];
    collect(body, selector, out);
    return out[0] || null;
  },
};
global.window = {
  getComputedStyle(node) {
    return node && node.style ? node.style : {};
  },
};

const result = eval(payload.script);
process.stdout.write(JSON.stringify(result));
"""


def _run_extractor(
    script: str,
    body_spec: dict,
    *,
    url: str = "https://claude.ai/settings/usage",
    title: str = "Settings - Claude",
    disable_inner_text: bool = False,
) -> dict:
    node = shutil.which("node")
    if not node:
        pytest.skip("node.exe not installed")
    stdin_payload = json.dumps(
        {
            "script": script,
            "body": body_spec,
            "url": url,
            "title": title,
            "disableInnerText": disable_inner_text,
        }
    )
    proc = subprocess.run(
        [node, "-e", _DOM_HARNESS_JS],
        input=stdin_payload,
        text=True,
        capture_output=True,
        check=True,
        timeout=15,
    )
    return json.loads(proc.stdout)


def test_build_claude_web_snapshot_normal():
    payload = {
        "logged_out": False,
        "url": "https://claude.ai/settings/usage",
        "title": "Settings - Claude",
        "body_text": "Plan usage limits Current session 42% used All models 18% used",
        "session": {"percent": 42, "kind": "used", "reset_text": "2 hr 30 min"},
        "weekly_all": {"percent": 18, "kind": "used", "reset_text": "Mon 6:00 PM"},
        "weekly_fable": None,
    }
    snap = build_claude_web_snapshot(payload)
    assert snap.status == SnapshotStatus.OK
    assert [m.label for m in snap.metrics] == ["5h", "7d"]
    assert snap.metrics[0].percent_used == 42.0
    assert snap.metrics[1].percent_used == 18.0
    assert snap.metrics[0].resets_at is not None


def test_build_claude_web_snapshot_logged_out():
    snap = build_claude_web_snapshot({"logged_out": True, "url": "https://claude.ai/login"})
    assert snap.status == SnapshotStatus.AUTH_REQUIRED


def test_build_claude_web_snapshot_cloudflare():
    snap = build_claude_web_snapshot(
        {
            "logged_out": False,
            "url": "https://claude.ai/settings/usage",
            "title": "Just a moment...",
            "body_text": "Performance & security by Cloudflare",
        }
    )
    assert snap.status == SnapshotStatus.AUTH_REQUIRED


def test_parse_reset_text_relative():
    now = datetime(2026, 11, 27, 12, 0, 0)
    dt = parse_reset_text("2 hr 15 min", now=now)
    assert dt == datetime(2026, 11, 27, 14, 15, 0)
    assert parse_reset_text("2 hr, 15 min", now=now) == datetime(2026, 11, 27, 14, 15, 0)
    assert parse_reset_text("1d 4h 30m", now=now) == datetime(2026, 11, 28, 16, 30, 0)


def test_parse_reset_text_month_day_time_and_year_rollover():
    now = datetime(2026, 12, 13, 6, 25, 0)
    assert parse_reset_text("Dec 20, 3:00 AM", now=now) == datetime(2026, 12, 20, 3, 0, 0)
    assert parse_reset_text("Dec 20 3:00 AM", now=now) == datetime(2026, 12, 20, 3, 0, 0)
    assert parse_reset_text("December 20, 3:00 AM", now=now) == datetime(2026, 12, 20, 3, 0, 0)
    assert parse_reset_text("Dec 20, 3 AM", now=now) == datetime(2026, 12, 20, 3, 0, 0)
    assert parse_reset_text("20 Dec, 15:00", now=now) == datetime(2026, 12, 20, 15, 0, 0)
    assert parse_reset_text("Mon, 6:00 PM", now=now) == datetime(2026, 12, 14, 18, 0, 0)
    assert parse_reset_text("Tomorrow at 3:00 AM", now=now) == datetime(2026, 12, 14, 3, 0, 0)

    # Across New Year boundary -> rolls forward to next year
    late_dec = datetime(2026, 12, 29, 10, 0, 0)
    assert parse_reset_text("Jan 4, 3:00 AM", now=late_dec) == datetime(2027, 1, 4, 3, 0, 0)

    # Just a few minutes past reset -> stays in current year (shows "soon", not 365d)
    just_passed = datetime(2026, 12, 20, 3, 5, 0)
    assert parse_reset_text("Dec 20, 3:00 AM", now=just_passed) == datetime(2026, 12, 20, 3, 0, 0)

    # Non-date status note -> None
    assert parse_reset_text("Paused until weekly limit resets", now=now) is None


def test_claude_extractor_does_not_glue_day_of_7_into_percent():
    """Regression: 'Now: day 1 of 7' next to '0%' must NOT be read as 70%."""
    dom = {
        "tag": "body",
        "rect": {"width": 1200, "height": 900},
        "children": [
            {
                "tag": "div",
                "attrs": {"data-usage-bars": "usage_page"},
                "rect": {"width": 800, "height": 600},
                "children": [
                    {"tag": "h2", "children": ["Your usage"]},
                    {"tag": "p", "children": ["No usage yet. 100% of your weekly limit is available."]},
                    {
                        "tag": "div",
                        "rect": {"width": 700, "height": 56},
                        "children": [
                            {
                                "tag": "div",
                                "children": [
                                    {"tag": "div", "children": ["Current session"]},
                                    {"tag": "div", "children": ["Starts with your first message"]},
                                ],
                            },
                            {"tag": "div", "children": ["0%"]},
                        ],
                    },
                    {
                        "tag": "div",
                        "rect": {"width": 700, "height": 72},
                        "children": [
                            {
                                "tag": "div",
                                "children": [
                                    {"tag": "div", "children": ["This week"]},
                                    {"tag": "div", "children": ["Resets Dec 20, 3:00 AM"]},
                                ],
                            },
                            {
                                "tag": "div",
                                "children": [
                                    {"tag": "div", "children": []},
                                    {"tag": "div", "children": ["Now: day 1 of 7"]},
                                ],
                            },
                            {"tag": "div", "children": ["0%"]},
                        ],
                    },
                    {
                        "tag": "div",
                        "rect": {"width": 700, "height": 120},
                        "children": [
                            {"tag": "h3", "children": ["Limit resets"]},
                            {"tag": "div", "children": ["No resets right now"]},
                        ],
                    },
                    {
                        "tag": "div",
                        "rect": {"width": 700, "height": 120},
                        "children": [
                            {"tag": "h3", "children": ["Usage credits"]},
                            {"tag": "button", "children": ["Buy usage credits · Up to 30% off"]},
                        ],
                    },
                ],
            }
        ],
    }

    for disable_inner_text in (False, True):
        payload = _run_extractor(
            CLAUDE_EXTRACTOR_JS, dom, disable_inner_text=disable_inner_text
        )
        assert not payload.get("__retry")
        assert payload["session"]["percent"] == 0
        assert payload["session"]["reset_text"] is None
        assert payload["weekly_all"]["percent"] == 0
        assert payload["weekly_all"]["reset_text"] == "Dec 20, 3:00 AM"

        snap = build_claude_web_snapshot(payload)
        assert snap.status == SnapshotStatus.OK
        assert [(m.label, m.percent_used) for m in snap.metrics] == [("5h", 0.0), ("7d", 0.0)]
        assert snap.metrics[0].reset_label == "idle"
        assert snap.metrics[1].resets_at is not None
        assert snap.metrics[1].resets_at.month == 12 and snap.metrics[1].resets_at.day == 20


def test_claude_extractor_active_usage_with_pacing_and_inline_spans():
    """Active 15% beside 'Now: day 3 of 7' must read 15%, never 715% -> 100%."""
    dom = {
        "tag": "body",
        "rect": {"width": 1200, "height": 900},
        "children": [
            {
                "tag": "section",
                "rect": {"width": 800, "height": 500},
                "children": [
                    {"tag": "h2", "children": ["Your usage"]},
                    {
                        "tag": "div",
                        "rect": {"width": 700, "height": 60},
                        "children": [
                            {"tag": "div", "children": ["Current session"]},
                            {"tag": "div", "children": ["Resets in 3 hr 42 min"]},
                            {
                                "tag": "div",
                                "children": [
                                    {"tag": "span", "children": ["24"]},
                                    {"tag": "span", "children": ["% used"]},
                                ],
                            },
                        ],
                    },
                    {
                        "tag": "div",
                        "rect": {"width": 700, "height": 76},
                        "children": [
                            {"tag": "span", "children": ["This week"]},
                            {"tag": "span", "children": ["Resets Dec 20, 3:00 AM"]},
                            {"tag": "span", "children": ["Now: day 3 of 7"]},
                            {"tag": "span", "children": ["15%"]},
                        ],
                    },
                    {"tag": "button", "children": ["Buy usage credits · Up to 30% off"]},
                ],
            }
        ],
    }

    payload = _run_extractor(CLAUDE_EXTRACTOR_JS, dom)
    assert payload["session"]["percent"] == 24
    assert payload["session"]["kind"] == "used"
    assert payload["session"]["reset_text"] == "3 hr 42 min"
    assert payload["weekly_all"]["percent"] == 15
    assert payload["weekly_all"]["reset_text"] == "Dec 20, 3:00 AM"


def test_claude_extractor_legacy_layout_fable_and_paused_session():
    dom = {
        "tag": "body",
        "rect": {"width": 1200, "height": 900},
        "children": [
            {
                "tag": "section",
                "rect": {"width": 800, "height": 600},
                "children": [
                    {"tag": "h2", "children": ["Plan usage limits"]},
                    {
                        "tag": "div",
                        "rect": {"width": 700, "height": 60},
                        "children": [
                            {"tag": "div", "children": ["Current session"]},
                            {"tag": "div", "children": ["Paused until weekly limit resets"]},
                            {"tag": "div", "children": ["100% used"]},
                        ],
                    },
                    {
                        "tag": "div",
                        "rect": {"width": 700, "height": 60},
                        "children": [
                            {"tag": "div", "children": ["All models"]},
                            {"tag": "div", "children": ["Resets Mon, 6:00 PM"]},
                            {"tag": "div", "children": ["100% used"]},
                        ],
                    },
                    {
                        "tag": "div",
                        "rect": {"width": 700, "height": 60},
                        "children": [
                            {"tag": "div", "children": ["Fable this week"]},
                            {"tag": "div", "children": ["Resets Mon, 6:00 PM"]},
                            {"tag": "div", "children": ["5% used"]},
                        ],
                    },
                    {"tag": "button", "children": ["Buy usage credits · Up to 30% off"]},
                ],
            }
        ],
    }

    payload = _run_extractor(CLAUDE_EXTRACTOR_JS, dom)
    assert payload["session"]["percent"] == 100
    assert payload["session"]["reset_text"] == "Paused until weekly limit resets"
    assert payload["weekly_all"]["percent"] == 100
    assert payload["weekly_all"]["reset_text"] == "Mon, 6:00 PM"
    assert payload["weekly_fable"]["percent"] == 5
    assert payload["weekly_fable"]["reset_text"] == "Mon, 6:00 PM"


def test_codex_extractor_keeps_reset_text_isolated_per_line():
    dom = {
        "tag": "body",
        "rect": {"width": 1200, "height": 900},
        "children": [
            {"tag": "h2", "children": ["Plan limits"]},
            {
                "tag": "div",
                "children": [
                    {"tag": "div", "children": ["5-hour limit"]},
                    {"tag": "div", "children": ["Resets in 2 hr 10 min"]},
                    {"tag": "div", "children": ["80% left"]},
                ],
            },
            {
                "tag": "div",
                "children": [
                    {"tag": "div", "children": ["Weekly limit"]},
                    {"tag": "div", "children": ["Resets Dec 20, 3:00 AM"]},
                    {"tag": "div", "children": ["Now: day 1 of 7"]},
                    {"tag": "div", "children": ["100% left"]},
                ],
            },
            {"tag": "h2", "children": ["Credits"]},
        ],
    }

    payload = _run_extractor(
        CODEX_EXTRACTOR_JS,
        dom,
        url="https://chatgpt.com/settings/usage?tab=overview",
        title="Usage - ChatGPT",
    )
    assert not payload.get("__retry")
    assert payload["session"]["percent"] == 80
    assert payload["session"]["reset_text"] == "2 hr 10 min"
    assert payload["weekly"]["percent"] == 100
    assert payload["weekly"]["reset_text"] == "Dec 20, 3:00 AM"

    snap = build_codex_snapshot(payload)
    assert snap.status == SnapshotStatus.OK
    assert [(m.label, m.percent_used) for m in snap.metrics] == [("5h", 20.0), ("7d", 0.0)]
    assert snap.metrics[1].resets_at is not None


def test_web_providers_treat_none_and_retry_as_error_not_auth_required():
    assert ClaudeWebProvider(lambda _u, _js: None).fetch().status == SnapshotStatus.ERROR
    assert CodexProvider(lambda _u, _js: None).fetch().status == SnapshotStatus.ERROR

    claude_retry = build_claude_web_snapshot(
        {"__retry": True, "url": "https://claude.ai/settings/usage", "title": "Claude", "body_text": ""}
    )
    codex_retry = build_codex_snapshot(
        {"__retry": True, "url": "https://chatgpt.com/settings/usage", "title": "ChatGPT", "body_text": ""}
    )
    assert claude_retry.status == SnapshotStatus.ERROR
    assert codex_retry.status == SnapshotStatus.ERROR
