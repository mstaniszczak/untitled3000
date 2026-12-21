/*
 * Untitled 3000 — the diff page's minimap: a narrow strip at the right edge of the page with
 * the whole diff scaled to the page height (added lines green, removed red, the review
 * assist's line marks on top), a box for the visible part, click / drag to scroll.
 * Contract: docs/dev/diffview.md ("The minimap"). Plain JS, no build step; loaded after
 * model.js / review.js and before diff.js (window.DiffMinimap), and by the node tests
 * (module.exports).
 *
 * Two parts. The pure part (`plan`, `boxOf`, `scrollFor`, `needed`) turns chunk heights and
 * per-line kinds into rectangles and positions — no DOM, tested under node. `create(env)`
 * is the DOM part: one <canvas> redrawn (debounced) when the document, the layout, the folds
 * or the marks change — never on a scroll, which only moves the box.
 */
(function (root) {
  "use strict";

  var REMOVED = 1; // line kind bits: a removed row on the old side ...
  var ADDED = 2; // ... an added row on the new side
  var MIN_H = 1; // the least height of a drawn run (CSS px)
  var DEBOUNCE = 150; // ms of quiet before a redraw ...
  var MAX_WAIT = 700; // ... but never later than this after the first change

  /**
   * What to draw. `o`: n (lines), chunk (lines per chunk), count (chunks), top(ci) / size(ci)
   * (a chunk's top and height in the scrolled content, px), offset (the lines' top in the
   * scrolled content), scrollHeight, height (the strip's height, px), kind(line) (0 or a
   * mix of REMOVED / ADDED), hidden(line) (folded away: not drawn), mark(line) (null or
   * `{bar, sign}` kinds). A line sits at its share of its chunk (lines folded away take no
   * room), so blocks between lines (threads, hunk bars) stretch the chunk, not one line.
   * Returns `{runs: [{y, h, k}], marks: [{y, h, lane, kind}]}` in strip px; adjacent
   * lines of one kind are one run.
   */
  function plan(o) {
    var runs = [];
    var marks = [];
    if (!(o.scrollHeight > 0) || !(o.height > 0)) return { runs: runs, marks: marks };
    var s = o.height / o.scrollHeight;
    var open = { run: null, bar: null, sign: null };

    function add(list, slot, y, h, extra) {
      var cur = open[slot];
      if (cur && cur.k === extra.k && cur.kind === extra.kind && y <= cur.y + cur.h + 0.5) {
        cur.h = Math.max(cur.h, y + h - cur.y);
        return;
      }
      var item = { y: y, h: h };
      for (var key in extra) item[key] = extra[key];
      list.push(item);
      open[slot] = item;
    }

    for (var ci = 0; ci < o.count; ci++) {
      var first = ci * o.chunk;
      var last = Math.min(o.n, first + o.chunk);
      var visible = 0;
      var l;
      for (l = first; l < last; l++) if (!o.hidden(l)) visible++;
      if (!visible) continue;
      var size = o.size(ci);
      var each = (size / visible) * s;
      var base = (o.offset + o.top(ci)) * s;
      var idx = 0;
      for (l = first; l < last; l++) {
        if (o.hidden(l)) continue;
        var y = base + idx * each;
        idx++;
        var k = o.kind(l);
        var h = Math.max(MIN_H, each);
        if (k) add(runs, "run", y, h, { k: k });
        var m = o.mark ? o.mark(l) : null;
        if (m) {
          if (m.bar) add(marks, "bar", y, h, { lane: "bar", kind: m.bar, k: 0 });
          if (m.sign) add(marks, "sign", y, h, { lane: "sign", kind: m.sign, k: 0 });
        }
      }
    }
    return { runs: runs, marks: marks };
  }


  /**
   * The strip's mark of each row: `{bar, sign}` kinds (the highest rank of each lane) — what
   * the strip draws, no tooltips. One sweep per hunk and side: the rows' numbers rise inside a
   * hunk, so marks are activated by their first line and retired by their last, with a count
   * per kind (no scan of all marks per row; a diagnostic over 1..1e6 costs one step per
   * row). `a`: `{rows, hunks, ann (hunk -> {marks}), old, new (the columns of the line
   * numbers), info (kind -> {lane, rank})}`. Returns `{row: {bar, sign}}` (rows without marks
   * are absent).
   */
  function rowMarks(a) {
    var out = {};
    Object.keys(a.ann).forEach(function (i) {
      var an = a.ann[i];
      var h = a.hunks[i];
      if (!an || !h || !an.marks || !an.marks.length) return;
      ["old", "new"].forEach(function (side) {
        var col = side === "old" ? a.old : a.new;
        var list = an.marks.filter(function (m) {
          return m.side === side && a.info[m.kind];
        });
        if (!list.length) return;
        var byFirst = list.slice().sort(function (x, y) {
          return x.first - y.first;
        });
        var byLast = list.slice().sort(function (x, y) {
          return x.last - y.last;
        });
        var counts = {};
        var kinds = {};
        var up = 0;
        var down = 0;
        var live = 0;
        for (var r = h.first; r <= h.last && r < a.rows.length; r++) {
          var n = a.rows[r][col];
          if (n == null) continue;
          while (up < byFirst.length && byFirst[up].first <= n) {
            var k = byFirst[up++].kind;
            counts[k] = (counts[k] || 0) + 1;
            kinds[k] = 1;
            live++;
          }
          while (down < byLast.length && byLast[down].last < n) {
            counts[byLast[down++].kind]--;
            live--;
          }
          if (live <= 0) continue;
          var best = { bar: "", sign: "" };
          var rank = { bar: 0, sign: 0 };
          for (var kind in kinds) {
            var inf = a.info[kind];
            if (counts[kind] > 0 && inf.rank > rank[inf.lane]) {
              rank[inf.lane] = inf.rank;
              best[inf.lane] = kind;
            }
          }
          out[r] = mergeMark(a.info, out[r], best);
        }
      });
    });
    return out;
  }

  /** Two marks of one line (the two sides of a split pair, old and new numbers): the higher rank of each lane. */
  function mergeMark(info, x, y) {
    if (!x) return y;
    if (!y) return x;
    function pick(a, b) {
      if (!a) return b;
      if (!b) return a;
      return info[b].rank > info[a].rank ? b : a;
    }
    return { bar: pick(x.bar, y.bar), sign: pick(x.sign, y.sign) };
  }

  /** The box of the visible part in strip px (at least 6 px tall, inside the strip). */
  function boxOf(scrollTop, clientHeight, scrollHeight, height) {
    if (!(scrollHeight > 0)) return { y: 0, h: height };
    var h = Math.min(height, Math.max(6, (clientHeight / scrollHeight) * height));
    var y = (scrollTop / scrollHeight) * height;
    return { y: Math.max(0, Math.min(height - h, y)), h: h };
  }

  /** The scrollTop that puts the middle of the visible part at strip position `y`. */
  function scrollFor(y, clientHeight, scrollHeight, height) {
    if (!(height > 0)) return 0;
    var want = (y / height) * scrollHeight - clientHeight / 2;
    return Math.max(0, Math.min(Math.max(0, scrollHeight - clientHeight), want));
  }

  /** The strip is only there when the page scrolls. */
  function needed(scrollHeight, clientHeight) {
    return scrollHeight > clientHeight + 1;
  }

  // -- the DOM part -----------------------------------------------------------------------------
  /**
   * `env`: scroller, strip (the container, `hidden` toggled), canvas, box (elements); the
   * `plan` getters (n, chunk, count, top, size, offset, kind, hidden, mark, see `plan`; chunk is a
   * value, the rest functions), prepare() (before a draw); split() (bool: removed on the left half, added on the right);
   * focus() (give the page the keyboard focus), colors() ({added, removed, error, warning, info, uncovered, stale, back}); onShown()
   * (the strip appeared / went: the page's width changed). Returns {enable, dirty, refit}.
   */
  function create(env) {
    var on = false;
    var timer = 0;
    var since = 0;
    var frame = 0;
    var frameTimer = 0;
    var drag = false;
    var shown = false;
    var last = { height: 0, width: 0 };
    var scroller = env.scroller;

    function scrollHeight() {
      return scroller.scrollHeight;
    }

    function stripHeight() {
      return env.strip.clientHeight || scroller.clientHeight;
    }

    function setShown(v) {
      if (v === shown) return;
      shown = v;
      if (!v) drag = false;
      env.strip.hidden = !v;
      if (env.onShown) env.onShown(v);
    }

    function placeBox() {
      if (frame) cancelAnimationFrame(frame);
      clearTimeout(frameTimer);
      frame = 0;
      frameTimer = 0;
      if (!shown) return;
      var b = boxOf(scroller.scrollTop, scroller.clientHeight, scrollHeight(), stripHeight());
      env.box.style.top = b.y + "px";
      env.box.style.height = b.h + "px";
    }

    /** The page scrolled. The timer: a page that is not on screen gets no animation frames. */
    function moved() {
      if (frame || frameTimer) return;
      frame = requestAnimationFrame(placeBox);
      frameTimer = setTimeout(placeBox, 60);
    }

    /** Show / hide by whether the page scrolls; redraw when shown. */
    function paint() {
      timer = 0;
      if (!on || !env.count()) {
        setShown(false);
        return;
      }
      setShown(needed(scrollHeight(), scroller.clientHeight));
      if (!shown) return;
      var cv = env.canvas;
      var h = stripHeight();
      var w = env.strip.clientWidth;
      var dpr = window.devicePixelRatio || 1;
      cv.width = Math.max(1, Math.round(w * dpr));
      cv.height = Math.max(1, Math.round(h * dpr));
      last = { height: h, width: w };
      var ctx = cv.getContext("2d");
      ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
      if (env.prepare) env.prepare();
      var c = env.colors();
      ctx.clearRect(0, 0, w, h);
      var p = plan({
        n: env.n(),
        chunk: env.chunk,
        count: env.count(),
        top: env.top,
        size: env.size,
        offset: env.offset(),
        scrollHeight: scrollHeight(),
        height: h,
        kind: env.kind,
        hidden: env.hidden,
        mark: env.mark,
      });
      var split = env.split();
      var half = Math.floor(w / 2);
      p.runs.forEach(function (r) {
        var rm = r.k & REMOVED;
        var ad = r.k & ADDED;
        if (split) {
          if (rm) fill(ctx, c.removed, 0, r.y, half, r.h);
          if (ad) fill(ctx, c.added, half, r.y, w - half, r.h);
        } else {
          fill(ctx, rm ? c.removed : c.added, 0, r.y, w, r.h);
        }
      });
      var lane = 4;
      p.marks.forEach(function (m) {
        var col = c[m.kind] || c.info;
        if (m.lane === "bar") fill(ctx, col, 0, m.y, lane, m.h);
        else fill(ctx, col, w - lane, m.y, lane, m.h);
      });
      placeBox();
    }

    function fill(ctx, color, x, y, w, h) {
      ctx.fillStyle = color;
      ctx.fillRect(x, y, w, Math.max(MIN_H, h));
    }

    /** Redraw soon (debounced): many changes in a row (chunks measured while scrolling) cost one draw. */
    function dirty(now) {
      if (!on) return;
      if (now) {
        clearTimeout(timer);
        paint();
        return;
      }
      var t = Date.now();
      if (!timer) since = t;
      clearTimeout(timer);
      timer = setTimeout(paint, Math.max(0, Math.min(DEBOUNCE, since + MAX_WAIT - t)));
    }

    function enable(v) {
      v = !!v;
      if (v === on) return;
      on = v;
      if (on) dirty(true);
      else {
        clearTimeout(timer);
        timer = 0;
        setShown(false);
      }
    }

    function jump(e) {
      var rect = env.strip.getBoundingClientRect();
      var y = e.clientY - rect.top;
      scroller.scrollTop = scrollFor(y, scroller.clientHeight, scrollHeight(), stripHeight());
    }

    env.strip.addEventListener("pointerdown", function (e) {
      if (e.button !== 0 || !shown) return;
      e.preventDefault(); // no text selection
      if (env.focus) env.focus(); // the page keeps the keyboard, like a click on the code
      drag = true;
      if (env.strip.setPointerCapture) {
        try {
          env.strip.setPointerCapture(e.pointerId);
        } catch (err) {
          /* a synthetic pointer: the drag still works while it stays over the strip */
        }
      }
      jump(e);
    });
    env.strip.addEventListener("mousedown", function (e) {
      e.preventDefault(); // no focus change, no text selection (engines that send mouse events too)
    });
    env.strip.addEventListener("pointermove", function (e) {
      if (!drag) return;
      if (e.buttons === 0) drag = false; // the button was released where we saw no event
      else jump(e);
    });
    env.strip.addEventListener("lostpointercapture", function () {
      drag = false;
    });
    function end(e) {
      if (!drag) return;
      drag = false;
      if (env.strip.releasePointerCapture) {
        try {
          env.strip.releasePointerCapture(e.pointerId);
        } catch (err) {
          /* already released */
        }
      }
    }
    env.strip.addEventListener("pointerup", end);
    env.strip.addEventListener("pointercancel", end);
    env.strip.addEventListener(
      "wheel",
      function (e) {
        e.preventDefault();
        var unit = e.deltaMode === 1 ? 40 : e.deltaMode === 2 ? scroller.clientHeight : 1;
        scroller.scrollTop += e.deltaY * unit;
      },
      { passive: false },
    );
    scroller.addEventListener("scroll", moved);

    return {
      enable: enable,
      dirty: dirty,
      moved: moved,
      state: function () {
        return { on: on, shown: shown, height: last.height, width: last.width };
      },
    };
  }

  var api = {
    REMOVED: REMOVED,
    ADDED: ADDED,
    plan: plan,
    rowMarks: rowMarks,
    mergeMark: mergeMark,
    boxOf: boxOf,
    scrollFor: scrollFor,
    needed: needed,
    create: create,
  };
  if (typeof module === "object" && module.exports) module.exports = api;
  else root.DiffMinimap = api;
})(typeof window !== "undefined" ? window : this);
