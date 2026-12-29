/*
 * Untitled 3000 — the Live chart page (docs/dev/micropython.md, "Live chart").
 * Host -> page: u3k.onMessage({type: "data", names, t, lo, hi, count, buffered, total,
 * dropped, max_points, paused, decimated}) — built by ui/micropython/chart.py from core/mpy_chart.py.
 * t: seconds per bucket; lo[s][i] / hi[s][i]: min / max of series s in bucket i (null = gap);
 * hi is sent only when decimated (else every sample is a bucket and hi is lo).
 * Page -> host: u3k.post({op: "view", window: "all|seconds|samples", value, width}),
 * {op: "pause", on}, {op: "clear"}, {op: "export"}.
 * Series names come from the board's output: they go into the DOM through textContent only.
 * Own small canvas renderer, no library; colours from the --u3k-* theme variables.
 */
(function () {
  "use strict";

  var WINDOWS = [
    ["all", "all", 0, "Everything buffered"],
    ["seconds", "10 s", 10],
    ["seconds", "30 s", 30],
    ["seconds", "1 min", 60],
    ["seconds", "5 min", 300],
    ["samples", "100 samples", 100],
    ["samples", "1000 samples", 1000],
    ["samples", "10000 samples", 10000],
  ];
  var PALETTE_VARS = ["--u3k-accent", "--u3k-success", "--u3k-warning", "--u3k-error", "--u3k-info"];
  var PAD = { left: 52, right: 10, top: 8, bottom: 22 };

  var model = null;
  var off = {}; // series name -> hidden
  var hoverX = null;
  var paused = false;
  var viewTimer = null;
  var drawQueued = false;
  var lastView = "";

  function $(id) {
    return document.getElementById(id);
  }

  function cssVar(name, fallback) {
    var v = getComputedStyle(document.documentElement).getPropertyValue(name).trim();
    return v || fallback;
  }

  function colorOf(i) {
    if (i < PALETTE_VARS.length) {
      var fb = ["#4fa6ff", "#2ea043", "#cca700", "#f14c4c", "#3794ff"][i];
      return cssVar(PALETTE_VARS[i], fb);
    }
    return "hsl(" + ((i * 137.508) % 360).toFixed(0) + ", 60%, 62%)";
  }

  // -- header ------------------------------------------------------------------------------
  function initWindowPicker() {
    var sel = $("window");
    WINDOWS.forEach(function (w, i) {
      var o = document.createElement("option");
      o.value = String(i);
      o.textContent = w[1] === "all" ? "All" : "Last " + w[1];
      sel.appendChild(o);
    });
    sel.value = "0";
  }

  function plotWidth() {
    return Math.max(50, Math.round($("plot").clientWidth - PAD.left - PAD.right));
  }

  function postView() {
    var w = WINDOWS[Number($("window").value)] || WINDOWS[0];
    var msg = { op: "view", window: w[0], value: w[2] || 0, width: plotWidth() };
    var key = JSON.stringify(msg);
    if (key === lastView) return;
    lastView = key;
    u3k.post(msg);
  }

  function postViewSoon() {
    if (viewTimer) clearTimeout(viewTimer);
    viewTimer = setTimeout(function () {
      viewTimer = null;
      postView();
    }, 150);
  }

  function setPaused(on) {
    paused = on;
    var b = $("pause");
    b.textContent = on ? "Resume" : "Pause";
    b.setAttribute("aria-pressed", on ? "true" : "false");
    u3k.post({ op: "pause", on: on });
  }

  // -- legend ------------------------------------------------------------------------------
  function lastValue(s, at) {
    var hi = model.hi[s];
    var lo = model.lo[s];
    var i = at == null ? hi.length - 1 : at;
    for (; i >= 0; i--) {
      if (hi[i] != null) return (hi[i] + lo[i]) / 2;
      if (at != null) return null;
    }
    return null;
  }

  function fmt(v) {
    if (v == null) return "";
    var a = Math.abs(v);
    if (a !== 0 && (a >= 1e6 || a < 1e-3)) return v.toExponential(2);
    return String(Math.round(v * 1e4) / 1e4);
  }

  function renderLegend() {
    var box = $("legend");
    var names = model.names;
    if (box.childNodes.length !== names.length || box.dataset.names !== names.join("\u0001")) {
      box.textContent = "";
      box.dataset.names = names.join("\u0001");
      names.forEach(function (name, s) {
        var chip = document.createElement("span");
        chip.className = "series" + (off[name] ? " off" : "");
        chip.tabIndex = 0;
        chip.setAttribute("role", "checkbox");
        chip.setAttribute("aria-checked", off[name] ? "false" : "true");
        chip.title = "Show / hide this series";
        var sw = document.createElement("span");
        sw.className = "swatch";
        sw.style.background = colorOf(s);
        var label = document.createElement("span");
        label.textContent = name;
        var val = document.createElement("span");
        val.className = "value";
        chip.appendChild(sw);
        chip.appendChild(label);
        chip.appendChild(val);
        function toggle() {
          off[name] = !off[name];
          chip.classList.toggle("off", !!off[name]);
          chip.setAttribute("aria-checked", off[name] ? "false" : "true");
          draw();
        }
        chip.addEventListener("click", toggle);
        chip.addEventListener("keydown", function (e) {
          if (e.key === " " || e.key === "Enter") {
            e.preventDefault();
            toggle();
          }
        });
        box.appendChild(chip);
      });
    }
    updateValues();
  }

  function hoverIndex() {
    if (hoverX == null || !model || !model.t.length) return null;
    var n = model.t.length;
    var x0 = PAD.left;
    var w = $("plot").clientWidth - PAD.left - PAD.right;
    var span = xSpan();
    var t = span.t0 + ((hoverX - x0) / w) * (span.t1 - span.t0);
    var best = 0;
    for (var i = 0; i < n; i++) if (Math.abs(model.t[i] - t) < Math.abs(model.t[best] - t)) best = i;
    return best;
  }

  function updateValues() {
    if (!model) return;
    var at = hoverIndex();
    var vals = $("legend").querySelectorAll(".value");
    for (var s = 0; s < vals.length; s++) vals[s].textContent = fmt(lastValue(s, at));
  }

  // -- drawing -----------------------------------------------------------------------------
  function xSpan() {
    var t = model.t;
    var t1 = t[t.length - 1];
    var t0 = t[0];
    if (t1 === t0) t1 = t0 + 1;
    return { t0: t0, t1: t1 };
  }

  function niceStep(range, ticks) {
    var raw = range / Math.max(1, ticks);
    var mag = Math.pow(10, Math.floor(Math.log10(raw)));
    var f = raw / mag;
    return (f < 1.5 ? 1 : f < 3 ? 2 : f < 7 ? 5 : 10) * mag;
  }

  function schedule() {
    if (drawQueued) return;
    drawQueued = true;
    requestAnimationFrame(function () {
      drawQueued = false;
      draw();
    });
  }

  function draw() {
    var canvas = $("canvas");
    var plot = $("plot");
    var dpr = window.devicePixelRatio || 1;
    var cw = plot.clientWidth;
    var ch = plot.clientHeight;
    if (canvas.width !== Math.round(cw * dpr) || canvas.height !== Math.round(ch * dpr)) {
      canvas.width = Math.round(cw * dpr);
      canvas.height = Math.round(ch * dpr);
    }
    var g = canvas.getContext("2d");
    g.setTransform(dpr, 0, 0, dpr, 0, 0);
    g.clearRect(0, 0, cw, ch);
    var has = model && model.t.length > 0 && model.names.length > 0;
    $("empty").hidden = !!has;
    if (!has) return;
    var x0 = PAD.left;
    var y0 = PAD.top;
    var w = cw - PAD.left - PAD.right;
    var h = ch - PAD.top - PAD.bottom;
    if (w < 10 || h < 10) return;
    var span = xSpan();
    var n = model.t.length;

    var ymin = Infinity;
    var ymax = -Infinity;
    model.names.forEach(function (name, s) {
      if (off[name]) return;
      for (var i = 0; i < n; i++) {
        var a = model.lo[s][i];
        var b = model.hi[s][i];
        if (a != null && a < ymin) ymin = a;
        if (b != null && b > ymax) ymax = b;
      }
    });
    if (ymin === Infinity) {
      ymin = 0;
      ymax = 1;
    }
    if (ymin === ymax) {
      ymin -= 1;
      ymax += 1;
    }
    var pad = (ymax - ymin) * 0.05;
    ymin -= pad;
    ymax += pad;

    function X(t) {
      return x0 + ((t - span.t0) / (span.t1 - span.t0)) * w;
    }
    function Y(v) {
      return y0 + h - ((v - ymin) / (ymax - ymin)) * h;
    }

    var fg = cssVar("--u3k-muted", "#8b8f97");
    var grid = cssVar("--u3k-border", "#3c3f45");
    g.font = "11px " + cssVar("--u3k-mono", "monospace");
    g.lineWidth = 1;
    g.textBaseline = "middle";
    g.textAlign = "right";
    var step = niceStep(ymax - ymin, Math.max(2, Math.floor(h / 40)));
    for (var v = Math.ceil(ymin / step) * step; v <= ymax; v += step) {
      var y = Math.round(Y(v)) + 0.5;
      g.strokeStyle = grid;
      g.beginPath();
      g.moveTo(x0, y);
      g.lineTo(x0 + w, y);
      g.stroke();
      g.fillStyle = fg;
      g.fillText(fmt(Math.round(v / step) * step), x0 - 6, y);
    }
    g.textBaseline = "top";
    g.textAlign = "center";
    var tstep = niceStep(span.t1 - span.t0, Math.max(2, Math.floor(w / 90)));
    for (var t = Math.ceil(span.t0 / tstep) * tstep; t <= span.t1; t += tstep) {
      var x = Math.round(X(t)) + 0.5;
      g.strokeStyle = grid;
      g.beginPath();
      g.moveTo(x, y0);
      g.lineTo(x, y0 + h);
      g.stroke();
      g.fillStyle = fg;
      g.fillText(fmt(Math.round(t * 1e6) / 1e6) + " s", x, y0 + h + 5);
    }

    g.save();
    g.beginPath();
    g.rect(x0, y0, w, h);
    g.clip();
    g.lineJoin = "round";
    g.lineWidth = 1.5;
    model.names.forEach(function (name, s) {
      if (off[name]) return;
      var col = colorOf(s);
      var lo = model.lo[s];
      var hi = model.hi[s];
      g.strokeStyle = col;
      g.beginPath();
      var open = false;
      for (var i = 0; i < n; i++) {
        if (hi[i] == null) {
          open = false;
          continue;
        }
        var px = X(model.t[i]);
        var py = Y((hi[i] + lo[i]) / 2);
        if (open) g.lineTo(px, py);
        else g.moveTo(px, py);
        open = true;
      }
      g.stroke();
      if (n > 1 && lo !== hi) {
        // decimated: the min / max of every bucket as a thin vertical bar
        g.globalAlpha = 0.45;
        g.beginPath();
        for (var j = 0; j < n; j++) {
          if (hi[j] == null || hi[j] === lo[j]) continue;
          var bx = Math.round(X(model.t[j])) + 0.5;
          g.moveTo(bx, Y(lo[j]));
          g.lineTo(bx, Y(hi[j]));
        }
        g.stroke();
        g.globalAlpha = 1;
      }
      if (n === 1 && hi[0] != null) {
        g.fillStyle = col;
        g.fillRect(X(model.t[0]) - 2, Y(hi[0]) - 2, 4, 4);
      }
    });
    g.restore();

    var at = hoverIndex();
    if (at != null) {
      var hx = Math.round(X(model.t[at])) + 0.5;
      g.strokeStyle = fg;
      g.setLineDash([3, 3]);
      g.beginPath();
      g.moveTo(hx, y0);
      g.lineTo(hx, y0 + h);
      g.stroke();
      g.setLineDash([]);
    }
  }

  // -- data --------------------------------------------------------------------------------
  function status() {
    var m = model;
    var parts = [m.buffered + " samples buffered"];
    if (m.total > m.buffered) parts.push(m.total - m.buffered + " dropped (oldest)");
    if (m.dropped) parts.push("input too fast: part of it skipped");
    if (m.paused) parts.push("paused");
    $("status").textContent = parts.join(" · ");
  }

  function setModel(m) {
    if (!m.decimated) m.hi = m.lo; // the host sends hi only for decimated data
    model = m;
    if (paused !== !!m.paused) {
      paused = !!m.paused;
      $("pause").textContent = paused ? "Resume" : "Pause";
      $("pause").setAttribute("aria-pressed", paused ? "true" : "false");
    }
    renderLegend();
    status();
    schedule();
  }

  function init() {
    initWindowPicker();
    $("pause").addEventListener("click", function () {
      setPaused(!paused);
    });
    $("clear").addEventListener("click", function () {
      u3k.post({ op: "clear" });
    });
    $("export").addEventListener("click", function () {
      u3k.post({ op: "export" });
    });
    $("window").addEventListener("change", postView);
    var plot = $("plot");
    plot.addEventListener("mousemove", function (e) {
      hoverX = e.clientX - plot.getBoundingClientRect().left;
      if (model) {
        updateValues();
        schedule();
      }
    });
    plot.addEventListener("mouseleave", function () {
      hoverX = null;
      if (model) {
        updateValues();
        schedule();
      }
    });
    if (typeof ResizeObserver !== "undefined") {
      new ResizeObserver(function () {
        postViewSoon();
        schedule();
      }).observe(plot);
    } else {
      window.addEventListener("resize", postViewSoon);
    }
    u3k.onTheme(function () {
      if (model) {
        $("legend").dataset.names = "";
        renderLegend();
      }
      schedule();
    });
    u3k.onMessage(function (msg) {
      if (msg && msg.type === "data") setModel(msg);
    });
    postView();
  }

  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", init);
  else init();
})();
