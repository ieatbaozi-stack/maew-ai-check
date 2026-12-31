from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

APP_JS = Path(__file__).resolve().parents[1] / "src" / "maew" / "frontend" / "app.js"


def _run_app_js_scenario(payload: dict) -> dict:
    node = shutil.which("node")
    if not node:
        pytest.skip("node not available for frontend JS verification")

    driver = r"""
const fs = require("fs");
const vm = require("vm");

function makeElement(tag = "div") {
  const classes = new Set();
  const el = {
    tagName: tag.toUpperCase(),
    children: [],
    style: {},
    textContent: "",
    _innerHTML: "",
    title: "",
    disabled: false,
    className: "",
    classList: {
      add: (...c) => c.forEach((x) => classes.add(x)),
      remove: (...c) => c.forEach((x) => classes.delete(x)),
      toggle: (c, force) => {
        if (force === undefined) {
          if (classes.has(c)) classes.delete(c);
          else classes.add(c);
        } else if (force) classes.add(c);
        else classes.delete(c);
      },
      contains: (c) => classes.has(c),
    },
    setAttribute: () => {},
    addEventListener: () => {},
    appendChild(child) {
      this.children.push(child);
      return child;
    },
    get innerHTML() {
      return this._innerHTML;
    },
    set innerHTML(v) {
      this._innerHTML = String(v);
      if (v === "") this.children = [];
    },
  };
  return el;
}

const byId = {};
const document = {
  body: makeElement("body"),
  getElementById(id) {
    if (!byId[id]) byId[id] = makeElement("div");
    return byId[id];
  },
  createElement(tag) {
    return makeElement(tag);
  },
};

const windowObj = {
  document,
  addEventListener: () => {},
  MaewSprites: {
    CAT_SKINS: { orange: { name: "Orange" } },
    renderCatCanvas: () => {},
    renderCatHead: () => {},
  },
};

const ctx = vm.createContext({
  window: windowObj,
  document,
  setInterval: () => 1,
  setTimeout: () => 1,
  clearTimeout: () => {},
  Date,
  Math,
  Number,
  String,
  Array,
  Object,
  Map,
  Set,
  Boolean,
  JSON,
  console,
});

const code = fs.readFileSync(process.argv[1], "utf8");
vm.runInContext(code, ctx);

const payload = JSON.parse(process.argv[2]);
windowObj.maewReceiveState(payload);

function collectHtml(node) {
  const out = [];
  if (node._innerHTML) out.push(node._innerHTML);
  for (const child of node.children) out.push(...collectHtml(child));
  return out;
}

const result = {
  shelfState: byId.shelfState.textContent,
  shelfSub: byId.shelfSub.textContent,
  compactHtml: collectHtml(byId.compactReadout),
  compactTitles: byId.compactReadout.children.map((c) => c.title),
  providersHtml: collectHtml(byId.providersContainer),
};
process.stdout.write(JSON.stringify(result));
"""
    proc = subprocess.run(
        [node, "-e", driver, str(APP_JS), json.dumps(payload)],
        capture_output=True,
        text=True,
        check=True,
    )
    return json.loads(proc.stdout)


def test_sub_one_percent_displays_less_than_one_percent_across_dashboard_and_compact():
    payload = {
        "snapshots": {
            "antigravity": {
                "provider": "antigravity",
                "display_name": "Antigravity",
                "status": "ok",
                "metrics": [
                    {
                        "label": "5h",
                        "percent_used": 0.4,
                        "resets_at": "2099-01-01T05:00:00",
                        "reset_label": None,
                        "window_hours": 5.0,
                        "group": "Gemini Models",
                    },
                    {
                        "label": "7d",
                        "percent_used": 0.3,
                        "resets_at": "2099-01-05T06:15:27",
                        "reset_label": None,
                        "window_hours": 168.0,
                        "group": "Gemini Models",
                    },
                ],
            }
        },
        "reset_alerts": [],
    }

    res = _run_app_js_scenario(payload)
    assert res["shelfState"] == "All clear"
    assert res["shelfSub"] == "Peak <1%"

    joined_providers = "\n".join(res["providersHtml"])
    assert "&lt;1%" in joined_providers or "<1%" in joined_providers
    assert ">0%<" not in joined_providers
    assert "width:1%" in joined_providers

    joined_compact = "\n".join(res["compactHtml"])
    assert "&lt;1%" in joined_compact or "<1%" in joined_compact
    assert any("<1%" in t for t in res["compactTitles"])


def test_exact_zero_percent_still_displays_idle_and_zero():
    payload = {
        "snapshots": {
            "antigravity": {
                "provider": "antigravity",
                "display_name": "Antigravity",
                "status": "ok",
                "metrics": [
                    {
                        "label": "5h",
                        "percent_used": 0.0,
                        "resets_at": None,
                        "reset_label": "idle",
                        "window_hours": 5.0,
                        "group": "Gemini Models",
                    },
                    {
                        "label": "7d",
                        "percent_used": 0.0,
                        "resets_at": None,
                        "reset_label": "idle",
                        "window_hours": 168.0,
                        "group": "Gemini Models",
                    },
                ],
            }
        },
        "reset_alerts": [],
    }

    res = _run_app_js_scenario(payload)
    assert res["shelfState"] == "Idle"
    assert res["shelfSub"] == "0% used"

    joined_providers = "\n".join(res["providersHtml"])
    assert ">0%<" in joined_providers
    assert "width:0%" in joined_providers
