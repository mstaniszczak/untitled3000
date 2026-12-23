"""The Live chart page's script ``data/webview/chart/chart.js`` under node with a tiny DOM
stub (skipped without node): a data message builds the legend and draws without a script
error, an empty model draws the hint, the window picker and the buttons post what the host
expects (``ui/micropython/chart.py`` validates them with ``mpy_chart.parse_command``)."""

from __future__ import annotations

import json
import shutil
import subprocess

import pytest

from untitled3000.core.mpy_chart import parse_command
from untitled3000.core.paths import package_data_dir

NODE = shutil.which("node")
PAGE = package_data_dir() / "webview" / "chart" / "chart.js"

SCRIPT = r"""
const fs = require("fs");
const vm = require("vm");
const posted = [];
let onMessage = null;
const draws = {moveTo: 0, lineTo: 0, fillText: 0};
function el(id) {
  const listeners = {};
  const e = {
    id, children: [], dataset: {}, style: {}, value: "0", textContent: "", hidden: false,
    clientWidth: 600, clientHeight: 240, width: 0, height: 0,
    classList: {toggle() {}},
    appendChild(c) { this.children.push(c); return c; },
    setAttribute() {}, getBoundingClientRect() { return {left: 0}; },
    addEventListener(n, f) { listeners[n] = f; },
    fire(n, ev) { return listeners[n] && listeners[n](ev || {}); },
    querySelectorAll() { return this.children.map(c => c.children[2] || {}); },
    get childNodes() { return this.children; },
    getContext() {
      const ctx = new Proxy({}, {get(t, k) {
        if (k in draws) return () => { draws[k]++; };
        return t[k] || (() => {});
      }, set(t, k, v) { t[k] = v; return true; }});
      return ctx;
    },
  };
  Object.defineProperty(e, "textContent", {
    get() { return this._t || ""; },
    set(v) { this._t = v; if (v === "") this.children = []; },
  });
  return e;
}
const els = {};
const ids = ["pause", "window", "clear", "export", "status", "legend", "plot", "canvas", "empty"];
ids.forEach(i => { els[i] = el(i); });
const document = {
  readyState: "complete",
  getElementById: (i) => els[i],
  createElement: (t) => el(t),
  documentElement: {},
};
const u3k = {
  post: (m) => posted.push(m),
  onMessage: (f) => { onMessage = f; },
  onTheme: () => {},
};
const ctx = {
  document, u3k, console,
  getComputedStyle: () => ({getPropertyValue: () => ""}),
  requestAnimationFrame: (f) => f(),
  setTimeout: (f) => f(), clearTimeout: () => {},
  devicePixelRatio: 1, Math, JSON, String, Number, Infinity, Object,
};
ctx.window = ctx; ctx.addEventListener = () => {};
vm.createContext(ctx);
vm.runInContext(fs.readFileSync(process.argv[process.argv.length - 1], "utf8"), ctx);
const out = {};
out.initialPost = posted.slice();
onMessage({type: "data", names: [], t: [], lo: [], hi: [], count: 0, buffered: 0,
           total: 0, dropped: 0, max_points: 100, paused: false});
out.emptyHint = els.empty.hidden === false;
const t = [0, 1, 2, 3];
onMessage({type: "data", names: ["a", "b"], t, lo: [[1, 2, 3, 4], [null, 5, 6, 7]],
           hi: [[1, 2, 3, 4], [null, 5, 6, 7]], count: 4, buffered: 4, total: 9,
           dropped: 0, max_points: 100, paused: false});
out.hintHidden = els.empty.hidden === true;
out.legend = els.legend.children.length;
out.status = els.status.textContent;
out.drew = draws.lineTo > 0 && draws.fillText > 0;
els.window.value = "2";
els.window.fire("change");
els.pause.fire("click");
els.clear.fire("click");
els.export.fire("click");
out.posted = posted.slice(1);
console.log(JSON.stringify(out));
"""


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_the_page_draws_and_posts() -> None:
    proc = subprocess.run(
        [str(NODE), "-e", SCRIPT, "--", str(PAGE)],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    out = json.loads(proc.stdout)
    assert out["initialPost"][0]["op"] == "view" and out["initialPost"][0]["window"] == "all"
    assert out["emptyHint"] and out["hintHidden"]
    assert out["legend"] == 2 and out["drew"]
    assert "4 samples buffered" in out["status"] and "5 dropped" in out["status"]
    ops = [m["op"] for m in out["posted"]]
    assert ops == ["view", "pause", "clear", "export"]
    assert out["posted"][0] == {"op": "view", "window": "seconds", "value": 30, "width": 538}
    for msg in out["posted"]:
        assert parse_command(msg) is not None  # the host accepts everything the page posts
    assert out["posted"][1]["on"] is True
