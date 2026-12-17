/*
 * Untitled 3000 — the diff view page: a GitHub / GitLab-like diff of one file (unified /
 * split), virtualised, with staging actions, review threads and the comment composer.
 * Contract: docs/dev/diffview.md ("Page <-> host protocol", "The page"). Plain JS, no build
 * step, no network; pure helpers in model.js (window.DiffModel).
 *
 * Rendering: the lines (unified: rows, split: doc.split pairs) are cut into chunks of
 * CHUNK lines; a chunk holds its lines and the blocks between them (hunk bars, threads,
 * composers) in normal flow and sits absolutely at its offset from the height index
 * (DiffModel.Heights: lines at --row-h, blocks measured after render, estimated before).
 * Only the chunks within the viewport ± one screen are in the DOM.
 */
(function () {
  "use strict";

  var M = window.DiffModel;
  var K = M.ROW_KIND;
  var OLD = M.ROW_OLD;
  var NEW = M.ROW_NEW;
  var HUNK = M.ROW_HUNK;
  var FLAGS = M.ROW_FLAGS;
  var TEXT = M.ROW_TEXT;
  var RUNS = M.ROW_RUNS;
  var WORDS = M.ROW_WORDS;
  var CHUNK = 100;
  var esc = M.esc;
  var R = window.DiffReview; // review.js: the review assist's annotations (docs/dev/review-assist.md)

  function $(id) {
    return document.getElementById(id);
  }

  var root = document.documentElement;
  var scroller = $("scroller");
  var head = $("head");
  var vbox = $("vbox");
  var selbar = $("selbar");
  var hbarBox = $("hbars");
  var hbars = [$("hbar-0"), $("hbar-1")];
  var toastEl = $("toast");
  var reviewEl = $("review");

  var S = {
    loaded: false,
    title: "",
    source: {},
    file: {},
    caps: {},
    rows: [],
    hunks: [],
    split: [],
    styles: [],
    threads: [],
    orphans: [],
    review: null,
    viewed: null,
    layout: "unified",
    wordDiff: true,
    ignoreWhitespace: false,
    complete: true,
    L: null, // DiffModel.Layout
    H: 20, // row height (px)
    chW: 8, // mono character width (px)
    before: {}, // line -> blocks above it
    after: {}, // line -> blocks below it
    chunks: [], // {first, last, sig}
    heights: null,
    rendered: {}, // chunk index -> element
    ver: {}, // block key -> version (a change re-renders the block's chunk)
    threadVer: {}, // thread id -> JSON (to see which threads changed)
    ann: {}, // hunk index -> the review assist's annotations of the shown version (review.js)
    annJson: {}, // hunk index -> R.blockState (to see which hunks changed)
    marked: false, // some hunk has marks on its lines
    hunkOpen: {}, // R.openKey -> the user's Show (true) / Collapse (false) of a collapsed hunk
    hidden: {}, // line -> hunk index: lines of a collapsed hunk (not rendered)
    threadById: {},
    commentThread: {}, // comment id -> thread id
    expanded: {}, // thread id -> shown (the user's choice)
    composers: {}, // key -> composer state
    cursor: -1, // line
    side: null, // split: the side the user works on ("old" / "new"), null: either
    sel: null, // {a, b, side}: an explicit row range (lines)
    drag: null,
    // random start: after a page reload an old answer must not match a new request
    reqSeq: Math.floor(Math.random() * 1e9),
    pending: {}, // req -> {kind, ...}
    busy: null,
    nav: null, // cached targets
    widths: [0, 0], // content width of the code column(s), px
    sx: [0, 0],
    sent: { cursor: undefined, selection: undefined },
    version: null, // the shown init's version: every message carries it (rows refer to it)
    submit: null, // the review submit panel {verdict, body, req, err}
    stats: { initMs: 0, paintMs: 0, inits: 0 },
    // find (Ctrl+F): the query survives a reload / layout switch; `list` = DiffModel.findMatches
    find: { open: false, active: false, query: "", cs: false, list: [], by: {}, cur: -1, curRow: -1, truncated: false, timer: 0 },
  };

  var ro =
    typeof ResizeObserver === "function"
      ? new ResizeObserver(function (entries) {
          var changed = false;
          entries.forEach(function (e) {
            var ci = +e.target.getAttribute("data-c");
            if (S.rendered[ci] === e.target && measure(ci)) changed = true;
          });
          if (changed) relayout();
        })
      : null;

  // -- messages -----------------------------------------------------------------------------
  function post(msg) {
    if (S.version != null) msg.version = S.version; // the host refuses rows of an older doc
    if (window.u3k) window.u3k.post(msg);
  }

  function request(msg, info) {
    var req = ++S.reqSeq;
    msg.req = req;
    S.pending[req] = info || { kind: msg.op };
    post(msg);
    return req;
  }

  function status(text) {
    post({ op: "status", text: text });
  }

  var unknown = {};

  function onMessage(msg) {
    if (!msg || typeof msg !== "object") return;
    switch (msg.op) {
      case "init":
        onInit(msg);
        break;
      case "styles":
        onStyles(msg);
        break;
      case "threads":
        onThreads(msg);
        break;
      case "review":
        S.review = msg.review || null;
        renderReview();
        bumpAllComposers();
        refreshBlocks();
        break;
      case "viewed":
        S.viewed = msg.viewed || null;
        renderViewed();
        break;
      case "annotations":
        onAnnotations(msg);
        break;
      case "layout":
        if (msg.layout === "unified" || msg.layout === "split") setLayout(msg.layout, false);
        break;
      case "nav":
        nav(msg.what, msg.dir < 0 ? -1 : 1);
        break;
      case "reveal":
        reveal(msg.side, msg.line);
        break;
      case "find":
        onFind(msg.action);
        break;
      case "minimap":
        MM.enable(msg.value !== false);
        break;
      case "openFolds":
        openAllFolds();
        break;
      case "compose":
        selectionComment(); // diff.comment_selection: like the c key
        break;
      case "rendered":
        onRendered(msg);
        break;
      case "result":
        onResult(msg);
        break;
      case "busy":
        setBusy(msg.text || null);
        break;
      default:
        if (!unknown[msg.op]) {
          unknown[msg.op] = true;
          if (window.console) console.warn("diff view: unknown op", msg.op);
        }
    }
  }

  // -- init / refresh --------------------------------------------------------------------------
  function rowNums(r) {
    var row = S.rows[r];
    return row ? { old: row[OLD], new: row[NEW], kind: row[K] } : null;
  }

  function rowByNums(nums) {
    if (!nums) return -1;
    var r = -1;
    if (nums.new != null && nums.kind !== "-") r = M.rowOfNumber(S.rows, "new", nums.new);
    if (r < 0 && nums.old != null) r = M.rowOfNumber(S.rows, "old", nums.old);
    if (r < 0 && nums.new != null) r = M.rowOfNumber(S.rows, "new", nums.new);
    return r;
  }

  /** Where the view is, in line numbers (survives a new doc / layout). */
  function savePosition() {
    if (!S.L || !S.heights) return null;
    var top = topLine();
    var pos = { scroll: scroller.scrollTop, top: null, off: 0, cursor: null, sel: null };
    if (top.line >= 0) {
      pos.top = rowNums(S.L.rowOf(top.line, S.side));
      pos.off = top.off;
    }
    if (S.cursor >= 0) pos.cursor = rowNums(S.L.rowOf(S.cursor, S.side));
    if (S.sel) {
      var rs = S.L.rowsOf(S.sel.a, S.sel.b, S.sel.side);
      if (rs) pos.sel = { a: rowNums(rs[0]), b: rowNums(rs[1]), side: S.sel.side };
    }
    return pos;
  }

  function restorePosition(pos, sameDoc) {
    if (!pos) return;
    var side = S.side;
    if (pos.cursor) {
      var cr = rowByNums(pos.cursor);
      S.cursor = cr >= 0 ? S.L.lineOf(cr, side) : -1;
    }
    if (pos.sel) {
      var a = rowByNums(pos.sel.a);
      var b = rowByNums(pos.sel.b);
      S.sel = a >= 0 && b >= 0 ? { a: S.L.lineOf(a, pos.sel.side), b: S.L.lineOf(b, pos.sel.side), side: pos.sel.side } : null;
    }
    var line = -1;
    if (pos.top) {
      var tr = rowByNums(pos.top);
      if (tr >= 0) line = S.L.lineOf(tr, side);
    }
    if (line >= 0) scrollToLine(line, "top", pos.off);
    else if (sameDoc) scroller.scrollTop = pos.scroll;
  }

  function onInit(msg) {
    var t0 = performance.now();
    var keep = !!msg.keepPosition && S.loaded;
    var pos = keep ? savePosition() : null;
    var drafts = keep ? saveDrafts() : null;
    var discarded = keep ? 0 : countDrafts();
    var doc = msg.doc || {};
    S.version = typeof msg.version === "number" ? msg.version : null;
    S.sent = { cursor: undefined, selection: undefined }; // the host forgot them: send again
    S.title = msg.title || "";
    S.source = msg.source || {};
    S.file = msg.file || {};
    S.caps = msg.caps || {};
    S.layout = msg.layout === "split" ? "split" : "unified";
    S.ignoreWhitespace = !!msg.ignoreWhitespace;
    S.wordDiff = msg.wordDiff !== false;
    S.rows = Array.isArray(doc.rows) ? doc.rows : [];
    S.hunks = Array.isArray(doc.hunks) ? doc.hunks : [];
    S.split = Array.isArray(doc.split) ? doc.split : [];
    S.complete = doc.complete !== false;
    S.styles = Array.isArray(msg.styles) ? msg.styles : [];
    S.review = msg.review || null;
    S.viewed = msg.viewed || null;
    S.notice = msg.notice && typeof msg.notice.text === "string" ? msg.notice : null;
    S.composers = {};
    S.ver = {};
    S.threadVer = {};
    S.annJson = {};
    S.sel = null;
    S.drag = null;
    if (!keep) {
      S.cursor = -1;
      S.side = null;
      S.expanded = {};
      S.hunkOpen = {};
      S.sx = [0, 0];
    }
    setThreads(msg.threads, msg.orphans);
    setAnnotations(msg.annotations);
    restoreDrafts(drafts);
    S.loaded = true;
    S.stats.inits++;
    root.style.setProperty("--tab", String(S.file.tabSize > 0 ? S.file.tabSize : 4));
    $("syntax").textContent = M.styleSheet(S.styles);
    measureFont();
    computeWidths();
    renderBar();
    renderReview();
    renderHead();
    S.L = new M.Layout(S.rows, S.split, S.layout);
    rebuild(true);
    if (pos) restorePosition(pos, true);
    else scroller.scrollTop = 0;
    if (S.find.active) {
      findRefresh(false); // a new document: start from the cursor, not from the old row
      findMarks();
    }
    if (S.cursor >= S.L.n) S.cursor = S.L.n - 1;
    openFoldsAtCaret();
    update();
    decorate();
    syncHbars();
    MM.enable(msg.minimap !== false);
    MM.dirty();
    if (discarded) toast(discarded === 1 ? "An unsent comment was discarded." : "Unsent comments were discarded.");
    S.stats.initMs = performance.now() - t0;
    var inits = S.stats.inits;
    requestAnimationFrame(function () {
      if (S.stats.inits === inits) S.stats.paintMs = performance.now() - t0;
    });
    sendCursor();
    sendSelection();
  }

  /** The code a new comment hangs on (to see whether it is still there after a refresh). */
  function anchorText(a, b) {
    var out = [];
    for (var r = a; r <= b && r < a + 200; r++) out.push(S.rows[r] ? String(S.rows[r][TEXT]) : "");
    return out.join("\n");
  }

  function countDrafts() {
    return Object.keys(S.composers).filter(function (k) {
      return !!S.composers[k].text;
    }).length;
  }

  function saveDrafts() {
    var out = [];
    Object.keys(S.composers).forEach(function (k) {
      var c = S.composers[k];
      if (!c.text && c.kind === "new") return;
      var d = { c: c };
      if (c.kind === "new") {
        d.start = rowNums(c.startRow);
        d.end = rowNums(c.endRow);
      }
      out.push(d);
    });
    return out;
  }

  function restoreDrafts(drafts) {
    if (!drafts) return;
    var lost = 0;
    var changed = 0;
    drafts.forEach(function (d) {
      var c = d.c; // c.req stays: its result may still come (the composer is found by it)
      if (c.kind === "new") {
        var a = rowByNums(d.start);
        var b = rowByNums(d.end);
        if (a < 0 || b < 0) {
          if (c.text) lost++;
          return;
        }
        c.startRow = a;
        c.endRow = b;
        // line numbers followed the draft, not its code: say so, never move it silently
        if (c.anchor != null && anchorText(a, b) !== c.anchor) {
          c.moved = true;
          changed++;
        }
        var key = newKey(a, b, c.side);
        c.key = key;
        S.composers[key] = c;
      } else if (c.kind === "reply" ? S.threadById[c.thread] : S.commentThread[c.comment]) {
        S.composers[c.key] = c;
      } else if (c.text) {
        lost++;
      }
    });
    if (changed) toast(changed === 1 ? "A draft comment now sits on different code." : changed + " draft comments now sit on different code.");
    if (lost) toast(lost === 1 ? "A draft comment was dropped: the code or thread it belonged to is gone." : lost + " draft comments were dropped: the code or thread they belonged to is gone.");
  }

  function onStyles(msg) {
    if (Array.isArray(msg.styles)) {
      S.styles = msg.styles;
      $("syntax").textContent = M.styleSheet(S.styles);
    }
    (msg.runs || []).forEach(function (item) {
      var row = S.rows[item && item[0]];
      if (row && row[K] !== "gap") row[RUNS] = item[1] || [];
    });
    rerenderAll();
  }

  function setThreads(threads, orphans) {
    S.threads = Array.isArray(threads) ? threads : [];
    S.orphans = Array.isArray(orphans) ? orphans : [];
    S.threadById = {};
    S.commentThread = {};
    var seen = {};
    S.threads.concat(S.orphans).forEach(function (t) {
      if (!t || t.id == null) return;
      S.threadById[t.id] = t;
      (t.comments || []).forEach(function (c) {
        S.commentThread[c.id] = t.id;
      });
      var json = JSON.stringify(t);
      if (S.threadVer[t.id] !== json) bump("t:" + t.id);
      S.threadVer[t.id] = json;
      seen[t.id] = true;
    });
    Object.keys(S.threadVer).forEach(function (id) {
      if (!seen[id]) delete S.threadVer[id];
    });
    S.nav = null;
  }

  function onThreads(msg) {
    var orphans = msg.orphans === undefined ? S.orphans : msg.orphans;
    setThreads(msg.threads, orphans);
    Object.keys(S.composers).forEach(function (k) {
      var c = S.composers[k];
      if (c.kind === "reply" && !S.threadById[c.thread]) delete S.composers[k];
      if (c.kind === "edit" && !S.commentThread[c.comment]) delete S.composers[k];
    });
    renderHead();
    refreshBlocks();
  }

  // -- review assist: per-hunk annotations (review.js) -----------------------------------------------
  /** The annotations of the shown version; a hunk whose annotations changed gets its blocks
   *  (hunk bar, notes) re-rendered. The marks on its lines are no block: see marksIn. */
  function setAnnotations(list) {
    S.ann = R.normalize(list, S.hunks.length);
    S.marked = false;
    var json = {};
    Object.keys(S.ann).forEach(function (i) {
      if (S.ann[i].marks.length) S.marked = true;
      json[i] = R.blockState(S.ann[i]);
    });
    Object.keys(json)
      .concat(Object.keys(S.annJson))
      .forEach(function (i) {
        if ((json[i] || "") !== (S.annJson[i] || "")) {
          bump("h:" + i);
          bump("n:" + i);
        }
      });
    S.annJson = json;
    S.nav = null;
  }

  function onAnnotations(msg) {
    if (msg.version !== S.version || !S.L) return; // for another document
    var marked = S.marked;
    setAnnotations(msg.hunks);
    refreshBlocks();
    if (marked || S.marked) {
      // the chunks that stayed: in place, so a text selection in them survives
      Object.keys(S.rendered).forEach(function (k) {
        marksIn(S.rendered[k]);
      });
    }
    MM.dirty();
    openFoldsAtCaret();
  }

  /** The review assist's marks on the rendered lines of a chunk: a letter in the comment
   *  gutter, a strip at the +/- column, the texts as the tooltip of the gutter cells. Nothing
   *  in the flow of the line (no text shifts) and nothing in the code (copy, find). */
  function marksIn(el) {
    var lines = el.querySelectorAll(".ln");
    for (var i = 0; i < lines.length; i++) {
      var l = +lines[i].getAttribute("data-l");
      if (S.L.mode === "split") {
        var sides = lines[i].querySelectorAll(".side");
        for (var j = 0; j < sides.length; j++) {
          var old = sides[j].getAttribute("data-side") === "old";
          var row = S.rows[S.L.rowOf(l, old ? "old" : "new")];
          markLine(sides[j], row, row && old ? row[OLD] : null, row && !old ? row[NEW] : null);
        }
      } else {
        var r = S.rows[l];
        markLine(lines[i], r, r[OLD], r[NEW]);
      }
    }
  }

  /** The marks of one line (unified) / one side of it (split): `o` / `n` its line numbers. */
  function markLine(el, row, o, n) {
    var gp = el.querySelector(".gp");
    var mk = el.querySelector(".mk");
    if (!gp || !mk) return; // a gap, the empty side of a pair
    var ann = row && row[HUNK] != null ? S.ann[row[HUNK]] : null;
    var look = R.markLook(R.lineMarks(ann, o, n));
    var i;
    var had = el.querySelectorAll(".lm");
    if (!look && !had.length) return;
    for (i = 0; i < had.length; i++) had[i].parentNode.removeChild(had[i]);
    gp.classList.toggle("lm-on", !!(look && look.sign));
    var cells = el.querySelectorAll(".g, .mk");
    for (i = 0; i < cells.length; i++) {
      if (look) cells[i].title = look.title;
      else cells[i].removeAttribute("title");
    }
    if (!look) return;
    if (look.bar) addMark(mk, "bar", look.bar, look.title);
    if (look.sign) addMark(gp, "sign", look.sign, look.title);
  }

  function addMark(cell, lane, kind, title) {
    var m = document.createElement("span");
    m.className = "lm lm-" + lane + " k-" + kind;
    m.title = title;
    m.setAttribute("role", "img");
    m.setAttribute("aria-label", title);
    cell.appendChild(m);
  }

  function hunkOpen(i) {
    var k = R.openKey(S.ann[i], (S.hunks[i] || {}).header);
    return Object.prototype.hasOwnProperty.call(S.hunkOpen, k) ? S.hunkOpen[k] : false;
  }

  function setHunkOpen(i, open) {
    S.hunkOpen[R.openKey(S.ann[i], (S.hunks[i] || {}).header)] = open;
    bump("h:" + i);
  }

  /** First and last line of hunk i in the layout ([-1, -1]: none). */
  function hunkSpan(i) {
    var h = S.hunks[i];
    var lo = -1;
    var hi = -1;
    if (!h || !S.L) return [lo, hi];
    for (var r = h.first; r <= h.last && r < S.rows.length; r++) {
      var a = S.L.lineOf(r, "old");
      var b = S.L.lineOf(r, "new");
      if (a < 0 && b < 0) continue;
      var x = Math.min(a < 0 ? b : a, b < 0 ? a : b);
      var y = Math.max(a, b);
      if (lo < 0 || x < lo) lo = x;
      if (y > hi) hi = y;
    }
    return [lo, hi];
  }

  /** The nearest line from `line` in direction `dir` that is not folded away (the line
   *  itself when there is none that way: scrollToLine then shows its hunk). */
  function skipHidden(line, dir) {
    var l = line;
    while (l >= 0 && l < S.L.n && S.hidden[l] !== undefined) l += dir < 0 ? -1 : 1;
    return l >= 0 && l < S.L.n ? l : line;
  }

  /** The hunks folded under the cursor or inside the selection. */
  function caretFolds() {
    var out = S.cursor >= 0 ? R.foldedIn(S.hidden, S.cursor, S.cursor) : [];
    if (S.sel) {
      R.foldedIn(S.hidden, Math.min(S.sel.a, S.sel.b), Math.max(S.sel.a, S.sel.b)).forEach(function (h) {
        if (out.indexOf(h) < 0) out.push(h);
      });
    }
    return out;
  }

  /** A fold that comes with annotations never hides the cursor or the selection: those hunks
   *  stay open (so the hunk shortcuts never act on a hunk the user cannot see). */
  function openFoldsAtCaret() {
    if (!S.L) return;
    var hs = caretFolds();
    if (!hs.length) return;
    hs.forEach(function (i) {
      setHunkOpen(i, true);
    });
    refreshBlocks();
  }

  /** review.mark_file: every folded hunk opens, so nothing is marked reviewed unseen. */
  function openAllFolds() {
    if (!S.L) return;
    var seen = {};
    var n = 0;
    Object.keys(S.hidden).forEach(function (l) {
      var h = S.hidden[l];
      if (seen[h]) return;
      seen[h] = true;
      n++;
      setHunkOpen(h, true);
    });
    if (!n) return;
    refreshBlocks();
    decorate();
  }

  /** The user folded a hunk: the cursor leaves its lines, a selection over them is dropped. */
  function caretOffFolds() {
    if (!S.L) return;
    if (S.cursor >= 0 && S.hidden[S.cursor] !== undefined) S.cursor = R.nearestShown(S.hidden, S.L.n, S.cursor, -1);
    if (S.sel && R.foldedIn(S.hidden, Math.min(S.sel.a, S.sel.b), Math.max(S.sel.a, S.sel.b)).length) S.sel = null;
    decorate();
    sendCursor();
    sendSelection();
  }

  /** Folded hunks inside the selection open before a line operation acts on it: nothing is
   *  staged, discarded or reverted unseen. true: opened, the user looks and presses again. */
  function revealFoldedSelection() {
    if (!S.sel || !S.L) return false;
    var hs = R.foldedIn(S.hidden, Math.min(S.sel.a, S.sel.b), Math.max(S.sel.a, S.sel.b));
    if (!hs.length) return false;
    hs.forEach(function (i) {
      setHunkOpen(i, true);
    });
    refreshBlocks();
    decorate();
    status((hs.length === 1 ? "A folded hunk" : hs.length + " folded hunks") + " in the selection shown: check the lines, then press again");
    return true;
  }

  // -- layout of lines and blocks ----------------------------------------------------------------
  function bump(key) {
    S.ver[key] = (S.ver[key] || 0) + 1;
  }

  function addBlock(map, line, block) {
    if (line < 0) return;
    (map[line] || (map[line] = [])).push(block);
  }

  function buildBlocks() {
    var L = S.L;
    S.before = {};
    S.after = {};
    S.hidden = {};
    S.hunks.forEach(function (h, i) {
      addBlock(S.before, L.lineOf(h.first, null), { type: "hunk", key: "h:" + i, hunk: i });
      var ann = S.ann[i];
      if (!ann) return;
      var span = hunkSpan(i);
      if (R.folded(ann, hunkOpen(i))) {
        for (var l = span[0]; l >= 0 && l <= span[1]; l++) S.hidden[l] = i;
      }
      if (ann.notes.length) addBlock(S.after, span[1], { type: "notes", key: "n:" + i, hunk: i });
    });
    S.threads
      .filter(function (t) {
        return t && t.row != null && t.row >= 0 && t.row < S.rows.length;
      })
      .sort(function (a, b) {
        return a.row - b.row;
      })
      .forEach(function (t) {
        addBlock(S.after, L.lineOf(t.row, t.side), { type: "thread", key: "t:" + t.id, thread: t });
      });
    Object.keys(S.composers).forEach(function (k) {
      var c = S.composers[k];
      if (c.kind !== "new") return;
      addBlock(S.after, L.lineOf(c.endRow, c.side), { type: "composer", key: "c:" + c.key, composer: c });
    });
  }

  function blockSig(list) {
    var s = "";
    if (list) for (var i = 0; i < list.length; i++) s += list[i].key + "#" + (S.ver[list[i].key] || 0) + ";";
    return s;
  }

  function estimate(b) {
    if (b.type === "hunk") return S.H + 8;
    if (b.type === "composer") return 190;
    if (b.type === "notes") return 34 + 52 * ((S.ann[b.hunk] || {}).notes || []).length;
    var t = b.thread;
    if (!threadOpen(t)) return 36;
    var h = 80;
    (t.comments || []).forEach(function (c) {
      h += 70 + (c.suggestions || []).length * 70;
    });
    return h;
  }

  /** Chunks from the blocks; `full`: forget every measured height and rendered chunk. */
  function rebuild(full) {
    buildBlocks();
    var n = S.L.n;
    var count = Math.ceil(n / CHUNK);
    var old = S.chunks;
    var oldHeights = S.heights;
    var chunks = [];
    var sizes = [];
    for (var ci = 0; ci < count; ci++) {
      var first = ci * CHUNK;
      var last = Math.min(n, first + CHUNK);
      var sig = "";
      var est = (last - first) * S.H;
      for (var l = first; l < last; l++) {
        var b = S.before[l];
        var a = S.after[l];
        if (S.hidden[l] !== undefined) {
          sig += "x" + l + ";"; // folded into its hunk's header: not rendered
          est -= S.H;
        }
        if (b || a) {
          sig += l + ":" + blockSig(b) + "|" + blockSig(a);
          (b || []).concat(a || []).forEach(function (blk) {
            est += estimate(blk);
          });
        }
      }
      chunks.push({ first: first, last: last, sig: sig });
      var keep = !full && old[ci] && old[ci].sig === sig && old[ci].first === first && old[ci].last === last;
      sizes.push(keep && oldHeights ? oldHeights.h[ci] : est);
      if (!keep && S.rendered[ci]) removeChunk(ci);
    }
    if (full) {
      Object.keys(S.rendered).forEach(function (k) {
        removeChunk(+k);
      });
    } else {
      Object.keys(S.rendered).forEach(function (k) {
        if (+k >= count) removeChunk(+k);
      });
    }
    S.chunks = chunks;
    S.heights = new M.Heights(sizes);
    S.nav = null;
    vbox.style.height = S.heights.total() + "px";
    vbox.setAttribute("data-mode", S.L.mode);
    MM.dirty();
  }

  /** Blocks changed (threads, composers, review state): re-render what changed, keep the view. */
  function refreshBlocks() {
    if (!S.L) return;
    var anchor = topAnchor();
    rebuild(false);
    applyPositions();
    keepAnchor(anchor);
    update();
  }

  function rerenderAll() {
    if (!S.L) return;
    var anchor = topAnchor();
    Object.keys(S.rendered).forEach(function (k) {
      removeChunk(+k);
    });
    keepAnchor(anchor);
    update();
  }

  // -- virtualisation ----------------------------------------------------------------------------
  function viewTop() {
    return scroller.scrollTop - vbox.offsetTop;
  }

  function topAnchor() {
    if (!S.heights || !S.chunks.length) return null;
    var vt = viewTop();
    if (vt <= 0) return null;
    var ci = S.heights.find(vt);
    return { ci: ci, off: vt - S.heights.top(ci) };
  }

  function keepAnchor(anchor) {
    if (!anchor || anchor.ci >= S.chunks.length) return;
    var want = vbox.offsetTop + S.heights.top(anchor.ci) + anchor.off;
    if (Math.abs(scroller.scrollTop - want) >= 1) scroller.scrollTop = want;
  }

  function measure(ci) {
    var el = S.rendered[ci];
    if (!el || !S.heights) return false;
    var h = el.offsetHeight;
    if (!h && S.chunks[ci] && S.chunks[ci].last > S.chunks[ci].first) return false; // not laid out (hidden)
    return S.heights.set(ci, h);
  }

  function applyPositions() {
    Object.keys(S.rendered).forEach(function (k) {
      S.rendered[k].style.top = S.heights.top(+k) + "px";
    });
    vbox.style.height = S.heights.total() + "px";
  }

  /** Heights changed (measured): move the chunks, keep what is at the top of the view. */
  function relayout() {
    var anchor = topAnchor();
    applyPositions();
    keepAnchor(anchor);
    update();
    MM.dirty();
  }

  function update() {
    if (!S.heights || !S.chunks.length) {
      placeSelbar();
      return;
    }
    for (var pass = 0; pass < 4; pass++) {
      var vt = viewTop();
      var vh = scroller.clientHeight || 600;
      var a = S.heights.find(Math.max(0, vt - vh));
      var b = S.heights.find(Math.max(0, vt + 2 * vh));
      var pin = pinnedChunk();
      Object.keys(S.rendered).forEach(function (k) {
        if ((+k < a || +k > b) && +k !== pin) removeChunk(+k);
      });
      var anchor = topAnchor();
      var changed = false;
      if (pin >= 0 && (pin < a || pin > b) && measure(pin)) changed = true;
      for (var ci = a; ci <= b; ci++) {
        if (!S.rendered[ci]) renderChunk(ci);
        if (measure(ci)) changed = true;
      }
      if (!changed) break;
      applyPositions();
      keepAnchor(anchor);
    }
    placeSelbar();
  }

  /** The rendered chunk that holds the focused comment box (kept while it has the focus:
   *  removing it would drop the focus onto the page, and typing would hit the shortcuts). */
  function pinnedChunk() {
    var active = document.activeElement;
    if (!active || !active.classList || !active.classList.contains("cp-text")) return -1;
    var el = active.closest(".chunk");
    var ci = el ? +el.getAttribute("data-c") : -1;
    return S.rendered[ci] === el ? ci : -1;
  }

  /** A comment box wants the focus back (its chunk is not rendered at the moment). */
  function composing() {
    return Object.keys(S.composers).some(function (k) {
      return S.composers[k].focus;
    });
  }

  function renderChunk(ci) {
    var c = S.chunks[ci];
    var el = document.createElement("div");
    el.className = "chunk";
    el.setAttribute("data-c", String(ci));
    el.style.top = S.heights.top(ci) + "px";
    var html = "";
    for (var l = c.first; l < c.last; l++) {
      var b = S.before[l];
      var a = S.after[l];
      if (b) for (var i = 0; i < b.length; i++) html += blockHtml(b[i]);
      if (S.hidden[l] === undefined) html += lineHtml(l);
      if (a) for (var j = 0; j < a.length; j++) html += blockHtml(a[j]);
    }
    el.innerHTML = html;
    vbox.appendChild(el);
    S.rendered[ci] = el;
    fillComposers(el);
    decorateIn(el);
    if (S.marked) marksIn(el);
    highlightIn(el);
    if (ro) ro.observe(el);
  }

  function removeChunk(ci) {
    var el = S.rendered[ci];
    if (!el) return;
    var active = document.activeElement;
    if (active && el.contains(active) && active.classList.contains("cp-text")) {
      var c = composerOf(active);
      if (c) {
        c.text = active.value;
        c.selS = active.selectionStart;
        c.selE = active.selectionEnd;
        c.focus = true;
      }
    }
    if (ro) ro.unobserve(el);
    if (el.parentNode) el.parentNode.removeChild(el);
    delete S.rendered[ci];
  }

  function chunkOfLine(line) {
    return Math.floor(line / CHUNK);
  }

  function lineEl(line) {
    var el = S.rendered[chunkOfLine(line)];
    return el ? el.querySelector('.ln[data-l="' + line + '"]') : null;
  }

  /** Offset of a line in #vbox: exact when rendered, estimated otherwise. */
  function lineTop(line) {
    var ci = chunkOfLine(line);
    var el = lineEl(line);
    if (el) return S.heights.top(ci) + el.offsetTop;
    var c = S.chunks[ci];
    var y = S.heights.top(ci) + (line - c.first) * S.H;
    for (var l = c.first; l <= line; l++) {
      if (l < line && S.hidden[l] !== undefined) y -= S.H;
      (S.before[l] || []).forEach(function (b) {
        y += estimate(b);
      });
      if (l < line) {
        (S.after[l] || []).forEach(function (b) {
          y += estimate(b);
        });
      }
    }
    return y;
  }

  /** The line at the top of the view and how far it is scrolled past. */
  function topLine() {
    var vt = Math.max(0, viewTop());
    var ci = S.heights.find(vt);
    var el = S.rendered[ci];
    if (el) {
      var lines = el.querySelectorAll(".ln");
      var base = S.heights.top(ci);
      for (var i = 0; i < lines.length; i++) {
        var y = base + lines[i].offsetTop;
        if (y + S.H > vt) return { line: +lines[i].getAttribute("data-l"), off: vt - y };
      }
    }
    var c = S.chunks[ci];
    return { line: c ? c.first : -1, off: 0 };
  }

  /** mode: "center", "top" (+ off px scrolled past), "nearest". */
  function scrollToLine(line, mode, off) {
    if (!S.L || line < 0 || line >= S.L.n) return;
    if (S.hidden[line] !== undefined) {
      // the cursor, a find match, reveal: a folded hunk opens for them
      setHunkOpen(S.hidden[line], true);
      refreshBlocks();
    }
    for (var pass = 0; pass < 3; pass++) {
      var y = vbox.offsetTop + lineTop(line);
      var vh = scroller.clientHeight;
      var cur = scroller.scrollTop;
      var want = cur;
      if (mode === "center") want = y - Math.max(0, (vh - S.H) / 2);
      else if (mode === "top") want = y + (off || 0);
      else if (y < cur + S.H) want = y - S.H;
      else if (y + 2 * S.H > cur + vh) want = y + 2 * S.H - vh;
      scroller.scrollTop = Math.max(0, want);
      update();
      if (lineEl(line)) {
        var exact = vbox.offsetTop + lineTop(line);
        if (Math.abs(exact - y) < 1) break;
      }
    }
  }

  // -- HTML of lines and blocks --------------------------------------------------------------------
  function num(v) {
    return v == null ? "" : String(v);
  }

  function kindClass(k) {
    return k === "+" ? "add" : k === "-" ? "del" : "ctx";
  }

  function marker(row) {
    if (row[FLAGS] & M.FLAG_EOL_CHANGED) return "~";
    return row[K] === "+" ? "+" : row[K] === "-" ? "-" : " ";
  }

  function textHtml(row) {
    var html = M.codeHtml(row[TEXT], row[RUNS], S.wordDiff ? row[WORDS] : null);
    if (row[FLAGS] & M.FLAG_EOL_CHANGED) html += '<span class="note" title="Only the line ending changed">line ending changed</span>';
    if (row[FLAGS] & M.FLAG_NO_EOL) html += '<span class="note" title="No newline at end of file">no newline</span>';
    return html;
  }

  function plusHtml(row, side) {
    if (!M.commentable(row, S.caps)) {
      // an unchanged line outside the host's hunks (e.g. loaded into a gap): say why no "+"
      var why = S.caps.comment && row[K] === " " && row[HUNK] == null ? ' title="This host only accepts comments on lines of the diff"' : "";
      return '<span class="gp"' + why + "></span>";
    }
    return '<span class="gp"><span class="plus" data-side="' + (side || "") + '" title="Comment (drag for several lines)">+</span></span>';
  }

  function gapButton(action, label, title, r) {
    return '<button type="button" class="act gapb" data-a="' + action + '" data-r="' + r + '" title="' + esc(title) + '" aria-label="' + esc(title) + '">' + esc(label) + "</button>";
  }

  /** The "load more lines" buttons of a gap row (a host-patch-only document: the flags say
   *  which hunks border the gap; none: nothing can be loaded). */
  function gapButtons(row, r, size) {
    var fl = row[FLAGS] | 0;
    var above = !!(fl & M.FLAG_GAP_ABOVE);
    var below = !!(fl & M.FLAG_GAP_BELOW);
    if (!above && !below) return "";
    var step = M.GAP_STEP;
    var unknown = size < 0;
    if (!unknown && size <= step) {
      return gapButton("gap-all", size === 1 ? "Load line" : "Load " + size + " lines", "Load the " + (size === 1 ? "line" : size + " lines") + " of this gap", r);
    }
    var h = "";
    if (above) h += gapButton("gap-down", "\u2193 " + step, "Load " + step + " more lines below the hunk above", r);
    if (below) h += gapButton("gap-up", "\u2191 " + step, "Load " + step + " more lines above the hunk below", r);
    return h + gapButton("gap-all", "All", unknown ? "Load all the remaining lines of the file" : "Load all " + size + " lines of this gap", r);
  }

  function gapHtml(line, row, r) {
    var counts = row[RUNS] || [];
    var o = counts[0] | 0;
    var n = counts[1] | 0;
    var text;
    if (o < 0) text = "more lines below";
    else text = (o === n || !n ? o + (o === 1 ? " line" : " lines") : o + " old / " + n + " new lines") + " not loaded";
    return '<div class="ln gap" data-l="' + line + '"><span>\u22ef ' + text + " \u22ef</span>" + gapButtons(row, r, o < 0 ? -1 : Math.max(o, n)) + "</div>";
  }

  function lineHtml(line) {
    var L = S.L;
    if (L.pairs) {
      var p = L.pairs[line];
      var gr = p[0] >= 0 ? p[0] : p[1];
      if (S.rows[gr][K] === "gap") return gapHtml(line, S.rows[gr], gr);
      return '<div class="ln sp" data-l="' + line + '">' + sideHtml(p[0], "old") + sideHtml(p[1], "new") + "</div>";
    }
    var row = S.rows[line];
    if (row[K] === "gap") return gapHtml(line, row, line);
    return (
      '<div class="ln uni ' + kindClass(row[K]) + '" data-l="' + line + '">' +
      '<span class="g go">' + num(row[OLD]) + '</span><span class="g gn">' + num(row[NEW]) + "</span>" +
      plusHtml(row, "") +
      '<span class="mk">' + marker(row) + "</span>" +
      '<span class="code"><span class="tx">' + textHtml(row) + "</span></span></div>"
    );
  }

  function sideHtml(r, side) {
    var lr = side === "old" ? "l" : "r";
    if (r < 0) return '<div class="side ' + lr + ' fill" data-side="' + side + '"></div>';
    var row = S.rows[r];
    var n = side === "old" ? row[OLD] : row[NEW];
    return (
      '<div class="side ' + lr + " " + kindClass(row[K]) + '" data-side="' + side + '">' +
      '<span class="g">' + num(n) + "</span>" +
      plusHtml(row, side) +
      '<span class="mk">' + marker(row) + "</span>" +
      '<span class="code"><span class="tx">' + textHtml(row) + "</span></span></div>"
    );
  }

  function blockHtml(b) {
    if (b.type === "hunk") return hunkHtml(b.hunk);
    if (b.type === "thread") return threadHtml(b.thread, false);
    if (b.type === "notes") return R.notesHtml(S.ann[b.hunk], b.hunk);
    return composerHtml(b.composer);
  }

  function actButton(action, label, extra, cls, title) {
    return '<button type="button" class="act' + (cls ? " " + cls : "") + '" data-a="' + action + '"' + (extra || "") + (title ? ' title="' + esc(title) + '"' : "") + ">" + esc(label) + "</button>";
  }

  function hunkHtml(i) {
    var h = S.hunks[i] || {};
    var caps = S.caps;
    var acts = "";
    var at = ' data-h="' + i + '"';
    if (h.stage) {
      if (caps.stage) acts += actButton("stage-hunk", "Stage hunk", at);
      if (caps.unstage) acts += actButton("unstage-hunk", "Unstage hunk", at);
      if (caps.discard) acts += actButton("discard-hunk", "Discard hunk", at, "danger");
    }
    // a row operation (the source takes the hunk over into the buffer): every hunk qualifies
    if (caps.restore) acts += actButton("restore-hunk", "Restore hunk", at, "", "Put this hunk back into the file the way the old version had it");
    // the agent review (row operations keep / undo)
    if (caps.keep) acts += actButton("keep-hunk", "Accept hunk", at, "", "Accept this change: it leaves the review, the file stays as it is");
    if (caps.undo) acts += actButton("undo-hunk", "Revert hunk", at, "danger", "Put this hunk back the way it was at the checkpoint (in the editor, not saved)");
    // the review assist: reviewed state, badges, the folded summary; Show / Collapse, actions
    var ann = S.ann[i];
    var open = hunkOpen(i);
    acts = R.actsHtml(ann, open, i) + acts;
    return (
      '<div class="blk hunk' + (R.folded(ann, open) ? " rv-folded" : "") + '" data-h="' + i + '"><span class="hh">' + esc(h.header || "") + "</span>" +
      R.headHtml(ann, open) +
      (acts ? '<span class="acts">' + acts + "</span>" : "") + "</div>"
    );
  }

  function threadOpen(t) {
    if (Object.prototype.hasOwnProperty.call(S.expanded, t.id)) return S.expanded[t.id];
    return !t.collapsed;
  }

  function where(t) {
    if (t.line == null) return "File";
    var s = t.startLine != null && t.startLine !== t.line ? "Lines " + t.startLine + "\u2013" + t.line : "Line " + t.line;
    return t.side === "old" ? s + " (old)" : s;
  }

  function absTime(iso) {
    var d = new Date(iso);
    return isNaN(d.getTime()) ? "" : d.toLocaleString();
  }

  function excerptHtml(text) {
    return String(text || "")
      .split("\n")
      .map(function (line) {
        var c = line.charAt(0);
        var cls = c === "+" ? "add" : c === "-" ? "del" : "";
        return '<div class="' + cls + '">' + (esc(line) || " ") + "</div>";
      })
      .join("");
  }

  function threadHtml(t, orphan) {
    var open = threadOpen(t);
    var comments = t.comments || [];
    var cls = "blk thread" + (t.resolved ? " resolved" : "") + (t.outdated ? " outdated" : "") + (open ? "" : " collapsed");
    var h = '<div class="' + cls + '" data-t="' + esc(t.id) + '"><div class="th-head">';
    if (t.outdated) h += '<span class="badge warn">Outdated</span>';
    if (t.resolved) h += '<span class="badge ok">Resolved</span>';
    h += "<span>" + esc(where(t)) + "</span>";
    if (!open && comments.length) {
      h += '<span class="muted">' + esc(comments[0].author || "") + (comments.length > 1 ? " +" + (comments.length - 1) : "") + "</span>";
    }
    h += '<span class="sp"></span>';
    if (orphan) h += '<button type="button" class="link" data-a="open-thread">Open in Review Pane</button>';
    h += '<button type="button" class="link" data-a="toggle-thread">' + (open ? "Hide" : "Show") + "</button></div>";
    if (!open) return h + "</div>";
    if (orphan && t.excerpt) h += '<pre class="excerpt">' + excerptHtml(t.excerpt) + "</pre>";
    comments.forEach(function (c) {
      h += commentHtml(t, c, orphan);
    });
    if (!orphan) {
      var reply = S.composers["reply:" + t.id];
      if (reply) h += composerHtml(reply);
      else if (t.canReply || (t.canResolve && S.caps.resolve)) {
        h += '<div class="th-foot">';
        if (t.canReply) h += '<button type="button" class="reply-btn" data-a="reply">Reply\u2026</button>';
        if (t.canResolve && S.caps.resolve) {
          h += actButton("resolve", t.resolved ? "Unresolve conversation" : "Resolve conversation");
        }
        h += "</div>";
      }
    }
    return h + "</div>";
  }

  function commentHtml(t, c, orphan) {
    var h = '<div class="cm" data-c="' + esc(c.id) + '"><div class="cm-head">';
    h += '<span class="author">' + esc(c.author || "") + "</span>";
    h += '<span class="time" title="' + esc(absTime(c.time)) + '">' + esc(M.relTime(c.time)) + "</span>";
    if (c.edited) h += '<span class="muted">edited</span>';
    if (c.pending) h += '<span class="badge pend">Pending</span>';
    h += '<span class="sp"></span>';
    if (!orphan) {
      if (c.canEdit) h += '<button type="button" class="link" data-a="edit">Edit</button>';
      if (c.canDelete) h += '<button type="button" class="link danger" data-a="delete">Delete</button>';
    }
    h += "</div>";
    var editing = !orphan && S.composers["edit:" + c.id];
    if (editing) return h + composerHtml(editing) + "</div>";
    h += '<div class="md">' + (typeof c.html === "string" ? c.html : "") + "</div>";
    (c.suggestions || []).forEach(function (s, i) {
      var index = s.index != null ? s.index : i;
      h += '<div class="sug"><div class="sug-head"><span>Suggested change</span><span class="sp"></span>';
      if (!orphan && s.canApply && S.caps.applySuggestion) h += actButton("apply", "Apply", ' data-i="' + (index | 0) + '"');
      h += "</div>";
      (s.old || []).forEach(function (line) {
        h += '<div class="sl del">- ' + esc(line) + "</div>";
      });
      (s["new"] || []).forEach(function (line) {
        h += '<div class="sl add">+ ' + esc(line) + "</div>";
      });
      h += "</div>";
    });
    return h + "</div>";
  }

  // -- composers --------------------------------------------------------------------------------
  function newKey(a, b, side) {
    return "new:" + a + ":" + b + ":" + (side || "new");
  }

  function composerOf(el) {
    var box = el.closest ? el.closest(".composer") : null;
    return box ? S.composers[box.getAttribute("data-k")] : null;
  }

  function bumpComposer(c) {
    if (c.kind === "new") bump("c:" + c.key);
    else if (c.kind === "reply") bump("t:" + c.thread);
    else bump("t:" + S.commentThread[c.comment]);
  }

  function bumpAllComposers() {
    Object.keys(S.composers).forEach(function (k) {
      bumpComposer(S.composers[k]);
    });
  }

  function reviewPending() {
    return !!(S.review && S.review.pending);
  }

  function canStartReview() {
    return !!(S.caps.review && S.review);
  }

  function suggestionRows(c) {
    if (!S.caps.suggest) return null;
    if (c.kind === "new") return c.side === "old" ? null : [c.startRow, c.endRow];
    if (c.kind === "reply") {
      var t = S.threadById[c.thread];
      if (!t || t.row == null || t.side === "old" || t.outdated) return null;
      return [t.startRow != null ? t.startRow : t.row, t.row];
    }
    return null;
  }

  function composerButtons(c) {
    var off = c.req ? " disabled" : "";
    var b = [];
    function btn(label, mode, primary) {
      b.push('<button type="button" data-a="cp-submit" data-mode="' + mode + '"' + (primary ? ' class="primary"' : "") + off + ">" + esc(label) + "</button>");
    }
    if (c.kind === "edit") btn("Update comment", "single", true);
    else if (reviewPending()) {
      btn("Add single comment", "single", false);
      btn("Add review comment", "review", true);
    } else if (c.kind === "reply") {
      btn("Reply", "single", true);
    } else {
      btn("Add single comment", "single", true);
      if (canStartReview()) btn("Start a review", "review", false);
    }
    return b.join("");
  }

  function primaryMode(c) {
    return c.kind !== "edit" && reviewPending() ? "review" : "single";
  }

  function composerWhat(c) {
    if (c.kind === "reply") return "Reply";
    if (c.kind === "edit") return "Edit comment";
    var a = S.rows[c.startRow];
    var b = S.rows[c.endRow];
    var col = c.side === "old" ? OLD : NEW;
    var la = a ? a[col] : null;
    var lb = b ? b[col] : null;
    if (la == null) la = a ? (a[NEW] != null ? a[NEW] : a[OLD]) : null;
    if (lb == null) lb = b ? (b[NEW] != null ? b[NEW] : b[OLD]) : null;
    var what = la != null && lb != null && la !== lb ? "Lines " + la + "\u2013" + lb : "Line " + (lb != null ? lb : "");
    return "Comment on " + what + (c.side === "old" ? " (old)" : "");
  }

  function composerHtml(c) {
    var prev = c.tab === "preview";
    var h = '<div class="blk composer ' + (c.kind === "new" ? "outer" : "inner") + '" data-k="' + esc(c.key) + '">';
    h += '<div class="cp-tabs"><button type="button" class="tab' + (prev ? "" : " on") + '" data-a="cp-write">Write</button>';
    h += '<button type="button" class="tab' + (prev ? " on" : "") + '" data-a="cp-preview">Preview</button>';
    h += '<span class="cp-what">' + esc(composerWhat(c)) + "</span></div>";
    h += '<textarea class="cp-text" rows="4" placeholder="Leave a comment (Markdown; Ctrl+Enter to send)"' + (prev ? " hidden" : "") + "></textarea>";
    if (prev) {
      var body = c.html == null ? '<p class="muted">Loading preview\u2026</p>' : c.html || '<p class="muted">Nothing to preview</p>';
      h += '<div class="cp-prev md">' + body + "</div>";
    }
    if (c.moved) h += '<div class="cp-warn">The lines changed since you started this comment.</div>';
    if (c.err) h += '<div class="cp-err">' + esc(c.err) + "</div>";
    h += '<div class="cp-acts">';
    if (suggestionRows(c) && !prev) h += '<button type="button" data-a="cp-suggest" title="Insert the lines as a suggested change">Insert suggestion</button>';
    h += '<span class="sp"></span><button type="button" data-a="cp-cancel">Cancel</button>' + composerButtons(c) + "</div></div>";
    return h;
  }

  function fillComposers(el) {
    var boxes = el.querySelectorAll(".composer");
    for (var i = 0; i < boxes.length; i++) {
      var c = S.composers[boxes[i].getAttribute("data-k")];
      var ta = boxes[i].querySelector("textarea");
      if (!c || !ta) continue;
      ta.value = c.text || "";
      if (c.focus && c.tab !== "preview") {
        c.focus = false;
        focusQuietly(ta);
        var s = c.selS != null ? c.selS : ta.value.length;
        var e = c.selE != null ? c.selE : s;
        try {
          ta.setSelectionRange(s, e);
        } catch (err) {
          /* not focusable yet */
        }
      } else c.focus = false; // preview tab: nothing to focus
    }
  }

  function openComposer(c) {
    var existing = S.composers[c.key];
    if (existing) c = existing;
    else S.composers[c.key] = c;
    c.focus = true;
    bumpComposer(c);
    refreshBlocks();
    return c;
  }

  function openNewComment(range, side) {
    if (!range || !S.caps.comment) return;
    var s = side || sideOfRows(range.startRow, range.endRow);
    var c = openComposer({
      key: newKey(range.startRow, range.endRow, s),
      kind: "new",
      startRow: range.startRow,
      endRow: range.endRow,
      side: s,
      text: "",
      tab: "write",
      html: null,
      err: null,
      req: null,
      anchor: anchorText(range.startRow, range.endRow),
      moved: false,
    });
    var line = S.L.lineOf(c.endRow, c.side);
    if (line >= 0) scrollToLine(line, "nearest");
    focusComposer(c);
  }

  function focusComposer(c) {
    var box = vbox.querySelector('.composer[data-k="' + cssEsc(c.key) + '"] textarea');
    if (box && document.activeElement !== box) {
      focusQuietly(box);
      c.focus = false;
    }
  }

  function focusQuietly(el) {
    try {
      el.focus({ preventScroll: true });
    } catch (e) {
      el.focus();
    }
  }

  function cssEsc(s) {
    return String(s).replace(/["\\]/g, "\\$&");
  }

  function sideOfRows(a, b) {
    for (var r = a; r <= b; r++) if (S.rows[r] && S.rows[r][K] !== "-") return "new";
    return "old";
  }

  function closeComposer(c) {
    delete S.composers[c.key];
    bumpComposer(c);
    refreshBlocks();
  }

  function submitComposer(c, mode) {
    if (c.req) return;
    var body = c.text || "";
    if (!body.trim()) {
      c.err = "The comment is empty.";
      c.focus = true;
      bumpComposer(c);
      refreshBlocks();
      return;
    }
    c.err = null;
    var info = { kind: "composer", key: c.key };
    if (c.kind === "new") {
      c.req = request({ op: "comment", startRow: c.startRow, endRow: c.endRow, body: body, mode: mode }, info);
    } else if (c.kind === "reply") {
      c.req = request({ op: "reply", thread: c.thread, body: body, mode: mode }, info);
    } else {
      c.req = request({ op: "edit", comment: c.comment, body: body }, info);
    }
    bumpComposer(c);
    refreshBlocks();
  }

  function insertSuggestion(c, ta) {
    var range = suggestionRows(c);
    var lines = range ? M.suggestionLines(S.rows, range[0], range[1]) : null;
    if (!lines) return;
    var text = "```suggestion\n" + lines.join("\n") + "\n```\n";
    var s = ta.selectionStart;
    var e = ta.selectionEnd;
    var before = ta.value.slice(0, s);
    if (before && before.charAt(before.length - 1) !== "\n") text = "\n" + text;
    ta.value = before + text + ta.value.slice(e);
    c.text = ta.value;
    var caret = before.length + text.length;
    ta.focus();
    ta.setSelectionRange(caret, caret);
  }

  function onRendered(msg) {
    var info = S.pending[msg.req];
    if (!info || info.kind !== "render") return;
    delete S.pending[msg.req];
    var c = S.composers[info.key];
    if (c && c.renderReq === msg.req) {
      c.html = typeof msg.html === "string" ? msg.html : "";
      bumpComposer(c);
      refreshBlocks();
    }
  }

  function composerByReq(req) {
    var keys = Object.keys(S.composers);
    for (var i = 0; i < keys.length; i++) if (S.composers[keys[i]].req === req) return S.composers[keys[i]];
    return null;
  }

  function onResult(msg) {
    var info = S.pending[msg.req];
    if (!info) return;
    delete S.pending[msg.req];
    var ok = !!msg.ok;
    var error = msg.error ? String(msg.error) : "The request failed.";
    if (info.kind === "composer") {
      var c = composerByReq(msg.req);
      if (!c) {
        // cancelled, or dropped by a new diff, while the request ran: only a failure matters
        if (!ok) toast(error);
        return;
      }
      c.req = null;
      if (ok) {
        if (c.kind === "new" && S.sel) setSel(null);
        closeComposer(c);
      } else {
        c.err = error;
        c.focus = true;
        bumpComposer(c);
        refreshBlocks();
      }
      return;
    }
    if (info.kind === "viewed") {
      if (!ok) {
        // only undo what this request showed: a newer click or a refresh has the say otherwise
        if (S.viewed === info.shown) {
          S.viewed = info.prev;
          renderViewed();
        }
        toast(error);
      }
      return;
    }
    if (info.kind === "submit") {
      if (!S.submit || S.submit.req !== msg.req) return;
      S.submit.req = null;
      if (ok) S.submit = null;
      else S.submit.err = error;
      renderReview();
      return;
    }
    if (!ok && !msg.cancelled) toast(error); // cancelled: the user said no to a question
  }

  // -- the top bars -----------------------------------------------------------------------------
  var STATUS = { A: "Added", D: "Deleted", M: "Modified", R: "Renamed", C: "Copied", T: "Type changed", U: "Unmerged", "?": "Untracked" };

  function renderBar() {
    var f = S.file;
    var st = $("status");
    var code = typeof f.status === "string" ? f.status.charAt(0).toUpperCase() : "";
    st.hidden = !code;
    st.textContent = code ? STATUS[code] || f.status : "";
    st.className = "badge" + (code ? " st-" + code : "");
    var path = f.path || S.title || "";
    $("path").textContent = f.oldPath && f.oldPath !== f.path ? f.oldPath + " \u2192 " + path : path;
    $("path").title = (S.source.label ? S.source.label + "\n" : "") + (S.source.detail || "");
    var meta = [];
    if (S.source.label) meta.push(S.source.label);
    if (f.similarity != null) meta.push(f.similarity + "% similar");
    if (f.mode) meta.push("mode " + f.mode);
    $("meta").textContent = meta.join(" \u00b7 ");
    var adds = 0;
    var dels = 0;
    for (var i = 0; i < S.rows.length; i++) {
      var k = S.rows[i][K];
      if (k === "+") adds++;
      else if (k === "-") dels++;
    }
    var stats = $("stats");
    stats.textContent = "";
    if (adds || dels) {
      var a = document.createElement("span");
      a.className = "plus-n";
      a.textContent = "+" + adds;
      var d = document.createElement("span");
      d.className = "minus-n";
      d.textContent = " \u2212" + dels;
      stats.appendChild(a);
      stats.appendChild(d);
    }
    $("ws").checked = S.ignoreWhitespace;
    renderLayoutButtons();
    var fa = $("fileacts");
    fa.textContent = "";
    [
      ["stage", "Stage file"],
      ["unstage", "Unstage file"],
      ["discard", "Discard file"],
    ].forEach(function (p) {
      if (!S.caps[p[0]]) return;
      var b = document.createElement("button");
      b.type = "button";
      b.className = "act" + (p[0] === "discard" ? " danger" : "");
      b.setAttribute("data-a", p[0] + "-file");
      b.textContent = p[1];
      fa.appendChild(b);
    });
    renderViewed();
    setBusy(S.busy);
  }

  function renderLayoutButtons() {
    var bs = $("layout").querySelectorAll("button");
    for (var i = 0; i < bs.length; i++) bs[i].classList.toggle("on", bs[i].getAttribute("data-v") === S.layout);
  }

  function renderViewed() {
    var v = S.viewed;
    var label = $("viewed");
    label.hidden = !(v && S.caps.viewed !== false);
    if (!v) return;
    var box = $("viewed-box");
    box.checked = v.value === "viewed";
    label.title = v.value === "changed" ? "Changed since you viewed it (v)" : "Mark the file as viewed (v)";
    label.classList.toggle("changed", v.value === "changed");
  }

  function toggleViewed() {
    if (!S.viewed || S.caps.viewed === false) return;
    var prev = S.viewed;
    var value = prev.value !== "viewed";
    S.viewed = { value: value ? "viewed" : "unviewed", local: prev.local };
    renderViewed();
    request({ op: "viewed", value: value }, { kind: "viewed", prev: prev, shown: S.viewed });
  }

  var VERDICTS = { comment: "Comment", approve: "Approve", request_changes: "Request changes" };

  function renderReview() {
    var r = S.review;
    reviewEl.textContent = "";
    reviewEl.hidden = !r;
    if (!r) return;
    var label = document.createElement("span");
    label.textContent = r.pending
      ? "Review in progress: " + (r.count | 0) + ((r.count | 0) === 1 ? " pending comment" : " pending comments")
      : "No pending review";
    reviewEl.appendChild(label);
    var sp = document.createElement("span");
    sp.className = "sp";
    reviewEl.appendChild(sp);
    var submit = document.createElement("button");
    submit.type = "button";
    submit.className = "primary act";
    submit.setAttribute("data-a", "review-open");
    submit.textContent = r.pending ? "Submit review\u2026" : "Review changes\u2026";
    reviewEl.appendChild(submit);
    if (r.pending) {
      var discard = document.createElement("button");
      discard.type = "button";
      discard.className = "danger act";
      discard.setAttribute("data-a", "review-discard");
      discard.textContent = "Discard review";
      reviewEl.appendChild(discard);
    }
    if (S.submit) reviewEl.appendChild(submitPanel(r));
  }

  function submitPanel(r) {
    var p = S.submit;
    var box = document.createElement("div");
    box.id = "submit-panel";
    var ta = document.createElement("textarea");
    ta.id = "submit-body";
    ta.placeholder = "Leave a comment (optional)";
    ta.value = p.body || "";
    box.appendChild(ta);
    var verdicts = document.createElement("div");
    verdicts.className = "verdicts";
    var list = Array.isArray(r.verdicts) && r.verdicts.length ? r.verdicts : ["comment"];
    if (list.indexOf(p.verdict) < 0) p.verdict = list[0];
    list.forEach(function (v) {
      var lab = document.createElement("label");
      lab.className = "chk";
      var input = document.createElement("input");
      input.type = "radio";
      input.name = "verdict";
      input.value = v;
      input.checked = v === p.verdict;
      lab.appendChild(input);
      lab.appendChild(document.createTextNode(" " + (VERDICTS[v] || v)));
      verdicts.appendChild(lab);
    });
    box.appendChild(verdicts);
    if (p.err) {
      var err = document.createElement("div");
      err.className = "err";
      err.textContent = p.err;
      box.appendChild(err);
    }
    var row = document.createElement("div");
    row.className = "row";
    var sp = document.createElement("span");
    sp.className = "sp";
    row.appendChild(sp);
    var cancel = document.createElement("button");
    cancel.type = "button";
    cancel.setAttribute("data-a", "review-cancel");
    cancel.textContent = "Cancel";
    row.appendChild(cancel);
    var go = document.createElement("button");
    go.type = "button";
    go.className = "primary";
    go.setAttribute("data-a", "review-submit");
    go.textContent = "Submit review";
    go.disabled = !!p.req;
    row.appendChild(go);
    box.appendChild(row);
    setTimeout(function () {
      if (S.submit && document.activeElement !== ta && !p.req) ta.focus();
    }, 0);
    return box;
  }

  function submitReview() {
    var p = S.submit;
    if (!p || p.req) return;
    var ta = $("submit-body");
    if (ta) p.body = ta.value;
    var checked = reviewEl.querySelector('input[name="verdict"]:checked');
    if (checked) p.verdict = checked.value;
    p.err = null;
    p.req = request({ op: "review", action: "submit", verdict: p.verdict, body: p.body || "" }, { kind: "submit" });
    renderReview();
  }

  function setBusy(text) {
    S.busy = text || null;
    root.classList.toggle("busy", !!S.busy);
    var b = $("busy");
    b.hidden = !S.busy;
    b.textContent = S.busy || "";
  }

  var toastTimer = 0;

  function toast(text) {
    toastEl.textContent = text;
    toastEl.hidden = false;
    clearTimeout(toastTimer);
    toastTimer = setTimeout(function () {
      toastEl.hidden = true;
    }, 6000);
  }

  // -- the head: notices, orphans ------------------------------------------------------------------
  function renderHead() {
    var h = "";
    var f = S.file;
    if (typeof f.unavailable === "string" && f.unavailable) {
      h += '<div class="notice">' + esc(f.unavailable) + "</div>";
    } else if (f.binary) {
      var sizes = "";
      if (f.oldSize != null || f.newSize != null) {
        sizes = " (" + (f.oldSize != null ? fmtSize(f.oldSize) : "\u2014") + " \u2192 " + (f.newSize != null ? fmtSize(f.newSize) : "\u2014") + ")";
      }
      h += '<div class="notice">Binary file' + esc(sizes) + "</div>";
    } else if (!S.rows.length) {
      h += '<div class="notice">No changes</div>';
    } else if (!S.complete) {
      h += '<div class="notice small">Only the changed parts are shown: the whole file is not available or too large.</div>';
    }
    if (S.notice) {
      var na = S.notice.action;
      h += '<div class="notice">' + esc(S.notice.text);
      if (na && na.id != null) h += ' <button type="button" class="act" data-a="notice-action">' + esc(na.label || "OK") + "</button>";
      h += "</div>";
    }
    if (S.orphans.length) {
      h += '<div class="blk orphans"><div class="o-head">' + S.orphans.length + (S.orphans.length === 1 ? " comment" : " comments") + " not shown in this diff</div>";
      S.orphans.forEach(function (t) {
        if (t && t.id != null) h += threadHtml(t, true);
      });
      h += "</div>";
    }
    head.innerHTML = h;
  }

  function fmtSize(n) {
    if (n < 1024) return n + " B";
    if (n < 1024 * 1024) return (n / 1024).toFixed(1) + " KB";
    return (n / 1024 / 1024).toFixed(1) + " MB";
  }

  // -- fonts and horizontal scrolling -----------------------------------------------------------
  function measureFont() {
    var probe = document.createElement("span");
    probe.className = "probe";
    probe.textContent = "0123456789";
    vbox.appendChild(probe);
    var r = probe.getBoundingClientRect();
    vbox.removeChild(probe);
    var h = Math.max(14, Math.ceil(r.height * 1.25));
    S.chW = r.width / 10 || 8;
    if (h !== S.H) {
      S.H = h;
      root.style.setProperty("--row-h", h + "px");
    }
    var maxNum = 1;
    for (var i = S.rows.length - 1; i >= 0 && i >= S.rows.length - 50; i--) {
      maxNum = Math.max(maxNum, S.rows[i][OLD] || 0, S.rows[i][NEW] || 0);
    }
    for (var j = 0; j < Math.min(S.rows.length, 50); j++) maxNum = Math.max(maxNum, S.rows[j][OLD] || 0, S.rows[j][NEW] || 0);
    // numbers rise: the last rows hold the largest (gap rows aside)
    root.style.setProperty("--gw", Math.max(3, String(maxNum).length) + "ch");
  }

  function computeWidths() {
    var ts = S.file.tabSize > 0 ? S.file.tabSize : 4;
    var all = 0;
    var left = 0;
    var right = 0;
    for (var i = 0; i < S.rows.length; i++) {
      var row = S.rows[i];
      var k = row[K];
      if (k === "gap") continue;
      var c = M.cols(row[TEXT], ts) + (row[FLAGS] ? 18 : 0);
      if (c > all) all = c;
      if (k !== "+" && c > left) left = c;
      if (k !== "-" && c > right) right = c;
    }
    S.cols = { all: all, left: left, right: right };
  }

  function syncHbars() {
    var split = S.L && S.L.mode === "split";
    var sides = split ? [".side.l .code", ".side.r .code"] : [".ln.uni .code"];
    var sc = S.cols || { all: 0, left: 0, right: 0 }; // a resize can come before the first measure
    var cols = split ? [sc.left, sc.right] : [sc.all];
    var any = false;
    for (var i = 0; i < 2; i++) {
      var bar = hbars[i];
      var probe = i < sides.length ? vbox.querySelector(sides[i]) : null;
      var content = i < cols.length ? Math.ceil(cols[i] * S.chW) + 24 : 0;
      if (!probe || content <= probe.clientWidth + 1) {
        bar.hidden = true;
        if (S.sx[i]) setSx(i, 0);
        continue;
      }
      var box = probe.getBoundingClientRect();
      bar.hidden = false;
      bar.style.left = box.left + "px";
      bar.style.width = box.width + "px";
      bar.firstChild.style.width = content + "px";
      if (bar.scrollLeft !== S.sx[i]) bar.scrollLeft = S.sx[i];
      any = true;
    }
    hbarBox.classList.toggle("on", any);
  }

  function setSx(i, x) {
    S.sx[i] = x;
    var split = S.L && S.L.mode === "split";
    var name = split ? (i === 0 ? "--sx-l" : "--sx-r") : "--sx-u";
    root.style.setProperty(name, x + "px");
  }

  hbars.forEach(function (bar, i) {
    bar.addEventListener("scroll", function () {
      if (bar.scrollLeft !== S.sx[i]) setSx(i, bar.scrollLeft);
    });
  });

  function resetSx() {
    S.sx = [0, 0];
    ["--sx-u", "--sx-l", "--sx-r"].forEach(function (n) {
      root.style.setProperty(n, "0px");
    });
    hbars.forEach(function (b) {
      b.scrollLeft = 0;
    });
  }

  // -- layout switch ------------------------------------------------------------------------------
  function setLayout(mode, fromPage) {
    if (!S.loaded || mode === S.layout) {
      renderLayoutButtons();
      return;
    }
    var pos = savePosition();
    S.layout = mode;
    if (mode === "unified") S.side = null;
    S.L = new M.Layout(S.rows, S.split, mode);
    resetSx();
    renderLayoutButtons();
    rebuild(true);
    findRefresh(true);
    S.sel = null;
    restorePosition(pos, false);
    update();
    decorate();
    syncHbars();
    if (fromPage) post({ op: "layout", layout: mode });
    sendCursor();
    sendSelection();
  }

  // -- cursor and selection ----------------------------------------------------------------------
  function decorateIn(el) {
    var lines = el.querySelectorAll(".ln");
    var lo = S.sel ? Math.min(S.sel.a, S.sel.b) : -1;
    var hi = S.sel ? Math.max(S.sel.a, S.sel.b) : -2;
    for (var i = 0; i < lines.length; i++) {
      var l = +lines[i].getAttribute("data-l");
      lines[i].classList.toggle("cur", l === S.cursor);
      lines[i].classList.toggle("sel", l >= lo && l <= hi);
    }
  }

  function decorate() {
    vbox.setAttribute("data-ss", S.sel && S.L && S.L.mode === "split" && S.sel.side ? S.sel.side : "");
    Object.keys(S.rendered).forEach(function (k) {
      decorateIn(S.rendered[k]);
    });
    placeSelbar();
  }

  function cursorRow() {
    if (!S.L || S.cursor < 0) return -1;
    var r = S.L.rowOf(S.cursor, S.side);
    return r >= 0 ? r : S.L.rowOf(S.cursor, null);
  }

  function sendCursor() {
    var r = cursorRow();
    var row = r >= 0 ? r : null;
    if (S.sent.cursor === row) return;
    S.sent.cursor = row;
    post({ op: "cursor", row: row });
  }

  function selRows() {
    if (!S.sel || !S.L) return null;
    return S.L.rowsOf(S.sel.a, S.sel.b, S.L.mode === "split" ? S.sel.side : null);
  }

  function sendSelection() {
    var rows = selRows();
    var key = rows ? rows[0] + ":" + rows[1] : null;
    if (S.sent.selection === key) return;
    S.sent.selection = key;
    post({ op: "selection", rows: rows });
  }

  function setCursor(line, side) {
    if (!S.L || !S.L.n) return;
    S.cursor = Math.max(0, Math.min(S.L.n - 1, line));
    if (side !== undefined && S.L.mode === "split") S.side = side || null;
  }

  function setSel(sel) {
    S.sel = sel;
    decorate();
    sendSelection();
  }

  function moveCursor(line, extend) {
    if (!S.L || !S.L.n) return;
    var from = S.cursor < 0 ? 0 : S.cursor;
    setCursor(skipHidden(Math.max(0, Math.min(S.L.n - 1, line)), line < from ? -1 : 1)); // over folded hunks
    if (extend) {
      if (S.sel) S.sel.b = S.cursor;
      else S.sel = { a: from, b: S.cursor, side: S.side };
    } else {
      S.sel = null;
    }
    decorate();
    scrollToLine(S.cursor, "nearest");
    decorate();
    sendCursor();
    sendSelection();
  }

  function rowList(rows) {
    var out = [];
    for (var r = rows[0]; r <= rows[1]; r++) out.push(r);
    return out;
  }

  function stageableIn(rows) {
    if (!rows || !S.caps.lines) return false;
    for (var r = rows[0]; r <= rows[1]; r++) {
      var row = S.rows[r];
      if (row && M.isChange(row) && row[HUNK] != null && S.hunks[row[HUNK]] && S.hunks[row[HUNK]].stage) return true;
    }
    return false;
  }

  /** A + / - row among the selected rows (what a row operation acts on). */
  function changeIn(rows) {
    if (!rows) return false;
    for (var r = rows[0]; r <= rows[1]; r++) {
      if (S.rows[r] && M.isChange(S.rows[r])) return true;
    }
    return false;
  }

  /** A row operation (caps[op], e.g. "restore"): the selection's lines, else the hunk at the cursor. */
  function rowAction(op) {
    if (S.busy || !S.caps[op]) return;
    var rows = selRows();
    if (rows) {
      if (revealFoldedSelection()) return;
      if (changeIn(rows)) request({ op: op, rows: rowList(rows) });
      else status("No changed lines selected");
      return;
    }
    var h = hunkAtCursor();
    if (h >= 0) request({ op: op, hunk: h });
    else status("No hunk at the cursor");
  }

  function hunkAtCursor() {
    var r = cursorRow();
    if (r < 0) return -1;
    var row = S.rows[r];
    if (row[HUNK] != null && S.hunks[row[HUNK]]) return row[HUNK];
    for (var i = 0; i < S.hunks.length; i++) if (r >= S.hunks[i].first && r <= S.hunks[i].last) return i;
    return -1;
  }

  /** stage / unstage / discard: the selection's lines, else the hunk at the cursor. */
  function stageAction(op) {
    if (S.busy || !S.caps[op]) return;
    var rows = selRows();
    if (rows) {
      if (revealFoldedSelection()) return;
      if (stageableIn(rows)) request({ op: op, rows: rowList(rows) });
      else status("No stageable lines selected");
      return;
    }
    var h = hunkAtCursor();
    if (h >= 0 && S.hunks[h].stage) request({ op: op, hunk: h });
    else status("No hunk at the cursor");
  }

  function selectionComment() {
    if (!S.caps.comment || !S.L) return;
    var side = S.L.mode === "split" ? (S.sel ? S.sel.side : S.side) || "new" : null;
    var a = S.sel ? S.sel.a : S.cursor;
    var b = S.sel ? S.sel.b : S.cursor;
    if (a < 0) {
      status("Select lines (or click a line) to comment on");
      return;
    }
    if (revealFoldedSelection()) return;
    var lo = Math.min(a, b);
    var hi = Math.max(a, b);
    var range = M.commentRange(S.L, S.caps, lo, hi, side);
    if (!range) {
      status("These lines cannot be commented on");
      return;
    }
    openNewComment(range, side);
  }

  function placeSelbar() {
    var rows = S.sel ? selRows() : null;
    if (!rows || S.drag) {
      selbar.hidden = true;
      return;
    }
    var last = Math.max(S.sel.a, S.sel.b);
    var el = lineEl(last);
    if (!el) {
      selbar.hidden = true;
      return;
    }
    var h = "";
    var side = S.L.mode === "split" ? S.sel.side || "new" : null;
    if (S.caps.comment && M.commentRange(S.L, S.caps, Math.min(S.sel.a, S.sel.b), last, side)) {
      h += '<button type="button" data-a="sel-comment">Comment</button>';
    }
    if (stageableIn(rows)) {
      if (S.caps.stage) h += actButton("sel-stage", "Stage lines");
      if (S.caps.unstage) h += actButton("sel-unstage", "Unstage lines");
      if (S.caps.discard) h += actButton("sel-discard", "Discard lines", "", "danger");
    }
    if (S.caps.restore && changeIn(rows)) h += actButton("sel-restore", "Restore lines");
    if (S.caps.keep && changeIn(rows)) h += actButton("sel-keep", "Accept lines");
    if (S.caps.undo && changeIn(rows)) h += actButton("sel-undo", "Revert lines", "", "danger");
    h += '<button type="button" data-a="sel-copy">Copy</button>';
    selbar.innerHTML = h;
    selbar.hidden = false;
    selbar.style.top = lineTop(last) + S.H + 2 + "px";
  }

  // -- navigation ----------------------------------------------------------------------------------
  function navTargets() {
    if (S.nav) return S.nav;
    var L = S.L;
    S.nav = {
      change: M.sortedUnique(
        M.changeStarts(S.rows)
          .map(function (r) {
            return L.lineOf(r, null);
          })
          .filter(function (l) {
            return S.hidden[l] === undefined; // a folded hunk (e.g. cosmetic) is passed over
          })
      ),
      hunk: M.sortedUnique(
        S.hunks.map(function (h) {
          return L.lineOf(h.first, null);
        })
      ),
      comment: M.sortedUnique(
        S.threads
          .filter(function (t) {
            return t && t.row != null;
          })
          .map(function (t) {
            return L.lineOf(t.row, t.side);
          })
      ),
    };
    return S.nav;
  }

  var NAV_WORDS = {
    change: ["Change", "changes"],
    hunk: ["Hunk", "hunks"],
    comment: ["Comment", "comments"],
  };

  function nav(what, dir) {
    if (!S.L || !NAV_WORDS[what]) return;
    var list = navTargets()[what];
    var words = NAV_WORDS[what];
    if (!list.length) {
      status("No " + words[1]);
      return;
    }
    var cur = S.cursor;
    if (cur < 0) cur = dir > 0 ? -1 : S.L.n;
    var i = M.navIndex(list, cur, dir);
    if (i < 0) {
      status("No more " + words[1]);
      return;
    }
    setCursor(list[i]);
    S.sel = null;
    scrollToLine(list[i], "center");
    decorate();
    sendCursor();
    sendSelection();
    status(words[0] + " " + (i + 1) + " of " + list.length);
  }

  function reveal(side, line) {
    if (!S.L) return;
    var s = side === "old" ? "old" : "new";
    var r = M.rowOfNumber(S.rows, s, line);
    if (r < 0) {
      status("Line " + line + " is not in this diff");
      return;
    }
    var l = S.L.lineOf(r, s);
    setCursor(l, s);
    S.sel = null;
    scrollToLine(l, "center");
    decorate();
    sendCursor();
    sendSelection();
  }

  // -- mouse -------------------------------------------------------------------------------------
  function lineFromEvent(e) {
    var t = e.target;
    var ln = t && t.closest ? t.closest(".ln") : null;
    if (!ln || !vbox.contains(ln)) return -1;
    return +ln.getAttribute("data-l");
  }

  function sideFromEvent(e) {
    if (!S.L || S.L.mode !== "split") return null;
    var sd = e.target && e.target.closest ? e.target.closest(".side") : null;
    return sd ? sd.getAttribute("data-side") : null;
  }

  function lineAtPoint(x, y) {
    var el = document.elementFromPoint(x, y);
    var ln = el && el.closest ? el.closest(".ln") : null;
    return ln && vbox.contains(ln) ? +ln.getAttribute("data-l") : -1;
  }

  function interactive(t) {
    return !!(t.closest && t.closest("button, a, textarea, input, label, .blk"));
  }

  vbox.addEventListener("mousedown", function (e) {
    if (e.button !== 0 || !S.L) return;
    var t = e.target;
    if (interactive(t)) return;
    var line = lineFromEvent(e);
    if (line < 0) return;
    var side = sideFromEvent(e);
    if (t.classList.contains("plus")) {
      e.preventDefault();
      focusQuietly(scroller);
      var pside = S.L.mode === "split" ? side : null;
      S.drag = { kind: "plus", start: line, cur: line, side: pside };
      setCursor(line, side);
      var r0 = M.commentRange(S.L, S.caps, line, line, pside);
      S.sel = r0 ? { a: line, b: line, side: pside } : null;
      decorate();
      sendCursor();
      return;
    }
    var inGutter = !!(t.closest(".g") || t.closest(".gp") || t.closest(".mk"));
    if (inGutter) {
      e.preventDefault();
      focusQuietly(scroller);
      if (e.shiftKey && S.cursor >= 0) {
        if (!S.sel) S.sel = { a: S.cursor, b: line, side: side || S.side };
        else S.sel.b = line;
      } else {
        S.sel = { a: line, b: line, side: side };
      }
      setCursor(line, side);
      S.drag = { kind: "gutter" };
      decorate();
      sendCursor();
      return;
    }
    // the code column: the cursor; Shift extends a row range; text selection stays native
    vbox.setAttribute("data-tsel", side || "");
    if (e.shiftKey && S.cursor >= 0) {
      e.preventDefault();
      if (!S.sel) S.sel = { a: S.cursor, b: line, side: side || S.side };
      else S.sel.b = line;
      setCursor(line, side);
      decorate();
      sendCursor();
      sendSelection();
      return;
    }
    setCursor(line, side);
    if (S.sel) S.sel = null;
    decorate();
    sendCursor();
    sendSelection();
  });

  document.addEventListener("mousemove", function (e) {
    var d = S.drag;
    if (!d) return;
    var box = scroller.getBoundingClientRect();
    if (e.clientY < box.top + 12) scroller.scrollTop -= S.H;
    else if (e.clientY > box.bottom - 12) scroller.scrollTop += S.H;
    var y = Math.max(box.top + 1, Math.min(box.bottom - 1, e.clientY));
    var line = lineAtPoint(e.clientX, y);
    if (line < 0) return;
    if (d.kind === "plus") {
      d.cur = line;
      var r = M.commentRange(S.L, S.caps, d.start, line, d.side);
      if (r) S.sel = { a: r.startLine, b: r.endLine, side: d.side };
      decorate();
    } else if (S.sel) {
      S.sel.b = line;
      setCursor(line);
      decorate();
    }
  });

  document.addEventListener("mouseup", function () {
    var d = S.drag;
    if (!d) return;
    S.drag = null;
    if (d.kind === "plus") {
      var r = M.commentRange(S.L, S.caps, d.start, d.cur, d.side);
      decorate();
      sendSelection();
      if (r) openNewComment(r, d.side);
      return;
    }
    decorate();
    sendCursor();
    sendSelection();
  });

  vbox.addEventListener("dblclick", function (e) {
    if (interactive(e.target) || !S.L) return;
    var line = lineFromEvent(e);
    if (line < 0) return;
    openAt(line, sideFromEvent(e), columnAt(e));
  });

  function columnAt(e) {
    var tx = e.target && e.target.closest ? e.target.closest(".code") : null;
    tx = tx ? tx.querySelector(".tx") : null;
    if (!tx || !document.caretRangeFromPoint) return 0;
    var range = document.caretRangeFromPoint(e.clientX, e.clientY);
    if (!range || !tx.contains(range.startContainer)) return 0;
    var pre = document.createRange();
    pre.selectNodeContents(tx);
    pre.setEnd(range.startContainer, range.startOffset);
    return pre.toString().length;
  }

  function openAt(line, side, column) {
    var L = S.L;
    var r;
    if (L.mode === "split") {
      r = L.rowOf(line, side || S.side || "new");
      if (r < 0) r = L.rowOf(line, null);
    } else r = line;
    var row = S.rows[r];
    if (!row || row[K] === "gap") return;
    var s = side || (row[K] === "-" ? "old" : "new");
    if (s === "old" && row[OLD] == null) s = "new";
    if (s === "new" && row[NEW] == null) s = "old";
    post({ op: "open", side: s, line: s === "old" ? row[OLD] : row[NEW], column: column || 0 });
  }

  vbox.addEventListener("contextmenu", function (e) {
    if (interactive(e.target) || !S.L) return;
    var line = lineFromEvent(e);
    if (line < 0) return;
    e.preventDefault();
    var side = sideFromEvent(e);
    var lo = S.sel ? Math.min(S.sel.a, S.sel.b) : -1;
    var hi = S.sel ? Math.max(S.sel.a, S.sel.b) : -2;
    if (line < lo || line > hi) {
      setCursor(line, side);
      S.sel = null;
      decorate();
      sendCursor();
      sendSelection();
    }
    var r = S.L.rowOf(line, side);
    if (r < 0) r = S.L.rowOf(line, null);
    post({ op: "menu", row: r, x: Math.round(e.clientX), y: Math.round(e.clientY) });
  });

  vbox.addEventListener(
    "wheel",
    function (e) {
      var dx = e.deltaX || (e.shiftKey ? e.deltaY : 0);
      if (!dx || !S.L) return;
      var i = S.L.mode === "split" && sideFromEvent(e) === "new" ? 1 : 0;
      var bar = hbars[i];
      if (bar.hidden) return;
      e.preventDefault();
      bar.scrollLeft += dx;
    },
    { passive: false }
  );

  // -- clicks on buttons and links -----------------------------------------------------------------
  document.addEventListener("click", function (e) {
    var t = e.target;
    var link = t.closest ? t.closest("a[href]") : null;
    if (link && link.closest(".md")) {
      e.preventDefault();
      post({ op: "link", url: link.href });
      return;
    }
    var btn = t.closest ? t.closest("[data-a]") : null;
    if (!btn || btn.disabled) return;
    action(btn.getAttribute("data-a"), btn, e);
  });

  function threadOfEl(el) {
    var box = el.closest(".thread");
    return box ? S.threadById[box.getAttribute("data-t")] : null;
  }

  function commentIdOf(el) {
    var box = el.closest(".cm");
    return box ? box.getAttribute("data-c") : null;
  }

  function action(a, el) {
    var t;
    var c;
    switch (a) {
      case "layout":
        setLayout(el.getAttribute("data-v"), true);
        return;
      case "stage-hunk":
      case "unstage-hunk":
      case "discard-hunk":
        if (!S.busy) request({ op: a.split("-")[0], hunk: +el.getAttribute("data-h") });
        return;
      case "restore-hunk":
        if (!S.busy) request({ op: "restore", hunk: +el.getAttribute("data-h") });
        return;
      case "hunk-toggle": {
        var th = +el.getAttribute("data-h");
        setHunkOpen(th, !hunkOpen(th));
        refreshBlocks();
        caretOffFolds();
        return;
      }
      case "hunk-action":
        // the review assist: back to the provider that offered it (docs/dev/review-assist.md)
        if (!S.busy) request({ op: "hunkAction", hunk: +el.getAttribute("data-h"), provider: el.getAttribute("data-p"), action: el.getAttribute("data-id") });
        return;
      case "sel-restore":
        rowAction("restore");
        return;
      case "keep-hunk":
      case "undo-hunk":
        if (!S.busy) request({ op: a.split("-")[0], hunk: +el.getAttribute("data-h") });
        return;
      case "sel-keep":
      case "sel-undo":
        rowAction(a.slice(4));
        return;
      case "gap-down":
      case "gap-up":
      case "gap-all":
        if (!S.busy) request({ op: "expandGap", row: +el.getAttribute("data-r"), how: a.slice(4) });
        return;
      case "stage-file":
      case "unstage-file":
      case "discard-file":
        if (!S.busy) request({ op: a.split("-")[0], file: true });
        return;
      case "sel-stage":
      case "sel-unstage":
      case "sel-discard":
        stageAction(a.slice(4));
        return;
      case "sel-comment":
        selectionComment();
        return;
      case "sel-copy":
        copyRows();
        return;
      case "toggle-thread":
        t = threadOfEl(el);
        if (!t) return;
        S.expanded[t.id] = !threadOpen(t);
        bump("t:" + t.id);
        if (el.closest("#head")) renderHead();
        else refreshBlocks();
        return;
      case "open-thread":
        t = threadOfEl(el);
        if (t) post({ op: "openThread", thread: t.id });
        return;
      case "reply":
        t = threadOfEl(el);
        if (t) {
          var reply = openComposer({ key: "reply:" + t.id, kind: "reply", thread: t.id, text: "", tab: "write", html: null, err: null, req: null });
          focusComposer(reply);
        }
        return;
      case "resolve":
        t = threadOfEl(el);
        if (t) request({ op: "resolve", thread: t.id, value: !t.resolved });
        return;
      case "edit": {
        var cid = commentIdOf(el);
        t = threadOfEl(el);
        if (!cid || !t) return;
        var cm = (t.comments || []).filter(function (x) {
          return String(x.id) === cid;
        })[0];
        var text = cm && typeof cm.body === "string" ? cm.body : textOfHtml(cm ? cm.html : "");
        var ed = openComposer({ key: "edit:" + cid, kind: "edit", comment: cm ? cm.id : cid, thread: t.id, text: text, tab: "write", html: null, err: null, req: null });
        focusComposer(ed);
        return;
      }
      case "delete": {
        var did = commentIdOf(el);
        t = threadOfEl(el);
        var dc = t && (t.comments || []).filter(function (x) {
          return String(x.id) === did;
        })[0];
        if (dc) request({ op: "delete", comment: dc.id });
        return;
      }
      case "apply": {
        var aid = commentIdOf(el);
        t = threadOfEl(el);
        var ac = t && (t.comments || []).filter(function (x) {
          return String(x.id) === aid;
        })[0];
        if (ac) request({ op: "applySuggestion", thread: t.id, comment: ac.id, index: +el.getAttribute("data-i") });
        return;
      }
      case "cp-write":
      case "cp-preview":
        c = composerOf(el);
        if (!c) return;
        syncComposerText(c, el);
        c.tab = a === "cp-preview" ? "preview" : "write";
        if (c.tab === "preview") {
          c.html = null;
          c.renderReq = request({ op: "render", body: c.text || "" }, { kind: "render", key: c.key });
        } else c.focus = true;
        bumpComposer(c);
        refreshBlocks();
        return;
      case "cp-cancel":
        c = composerOf(el);
        if (c) closeComposer(c);
        return;
      case "cp-submit":
        c = composerOf(el);
        if (c) {
          syncComposerText(c, el);
          submitComposer(c, el.getAttribute("data-mode") || "single");
        }
        return;
      case "cp-suggest":
        c = composerOf(el);
        if (c) {
          var box = el.closest(".composer").querySelector("textarea");
          if (box) insertSuggestion(c, box);
        }
        return;
      case "review-open":
        S.submit = S.submit || { verdict: "comment", body: "", req: null, err: null };
        renderReview();
        return;
      case "review-cancel":
        S.submit = null;
        renderReview();
        return;
      case "review-submit":
        submitReview();
        return;
      case "review-discard":
        request({ op: "review", action: "discard" });
        return;
      case "notice-action":
        if (S.notice && S.notice.action && !S.busy) request({ op: "action", id: S.notice.action.id });
        return;
    }
  }

  function syncComposerText(c, el) {
    var box = el.closest(".composer");
    var ta = box ? box.querySelector("textarea") : null;
    if (ta && !ta.hidden) c.text = ta.value;
  }

  /** Plain text of host HTML (an inert document: nothing loads, nothing runs). */
  function textOfHtml(html) {
    var doc = new DOMParser().parseFromString(typeof html === "string" ? html : "", "text/html");
    return (doc.body && doc.body.textContent) || "";
  }

  document.addEventListener("input", function (e) {
    var t = e.target;
    if (t.classList && t.classList.contains("cp-text")) {
      var c = composerOf(t);
      if (c) c.text = t.value;
    } else if (t.id === "submit-body" && S.submit) {
      S.submit.body = t.value;
    }
  });

  document.addEventListener("change", function (e) {
    var t = e.target;
    if (t.id === "ws") {
      post({ op: "ignoreWhitespace", value: !!t.checked });
    } else if (t.id === "viewed-box") {
      t.checked = !!(S.viewed && S.viewed.value === "viewed"); // the state comes from toggleViewed
      toggleViewed();
    } else if (t.name === "verdict" && S.submit) {
      S.submit.verdict = t.value;
    }
  });

  // -- copy ------------------------------------------------------------------------------------------
  function selectedCodeText() {
    var sel = window.getSelection ? window.getSelection() : null;
    if (!sel || sel.isCollapsed || !sel.rangeCount) return null;
    var range = sel.getRangeAt(0);
    var tsel = vbox.getAttribute("data-tsel");
    var parts = [];
    var found = false;
    var txs = vbox.querySelectorAll(".tx");
    for (var i = 0; i < txs.length; i++) {
      var tx = txs[i];
      if (!range.intersectsNode(tx)) continue;
      var sd = tx.closest(".side");
      if (tsel && sd && sd.getAttribute("data-side") !== tsel) continue;
      var r = document.createRange();
      r.selectNodeContents(tx);
      if (range.compareBoundaryPoints(Range.START_TO_START, r) > 0) r.setStart(range.startContainer, range.startOffset);
      if (range.compareBoundaryPoints(Range.END_TO_END, r) < 0) r.setEnd(range.endContainer, range.endOffset);
      var frag = r.cloneContents();
      var skip = frag.querySelectorAll ? frag.querySelectorAll(".note, .cut") : [];
      for (var j = 0; j < skip.length; j++) skip[j].parentNode.removeChild(skip[j]);
      var line = +tx.closest(".ln").getAttribute("data-l");
      parts.push({ line: line, text: frag.textContent || "" });
      found = true;
    }
    if (!found) return null;
    parts.sort(function (a, b) {
      return a.line - b.line;
    });
    return parts
      .map(function (p) {
        return p.text;
      })
      .join("\n");
  }

  function rowsText() {
    if (!S.sel || !S.L) return null;
    var side = S.L.mode === "split" ? S.sel.side || "new" : null;
    return M.linesText(S.L, S.sel.a, S.sel.b, side);
  }

  function copyRows() {
    var text = rowsText();
    if (text == null) return;
    post({ op: "copy", text: text });
  }

  document.addEventListener("copy", function (e) {
    var t = e.target;
    if (t && t.closest && t.closest("textarea, input")) return;
    var text = selectedCodeText();
    if (text == null) {
      var sel = window.getSelection ? window.getSelection() : null;
      if (sel && !sel.isCollapsed) return; // text outside the code (a comment): the default
      text = rowsText();
    }
    if (text == null) return;
    e.preventDefault();
    if (e.clipboardData) e.clipboardData.setData("text/plain", text);
    post({ op: "copy", text: text });
  });

  // -- find (Ctrl+F) -----------------------------------------------------------------------------------
  // The page is virtualised, so the engine's own find cannot see most of it: the search runs
  // over the rows of the model (DiffModel.findMatches: linear, no DOM); the matches of the
  // rendered chunks are wrapped in <mark class="fm"> when a chunk is rendered (highlightIn).
  // Rows that are not loaded (gap rows of a patch-only document) hold no text: not searched.
  var FIND_LIMIT = 100000;
  var findBar = $("find");
  var findInput = $("find-q");
  var findCount = $("find-n");
  var findCase = $("find-case");

  function placeFind() {
    findBar.style.top = Math.round(scroller.getBoundingClientRect().top + 6) + "px";
  }

  function findCounter() {
    var F = S.find;
    var text = "";
    if (F.query) {
      text = F.list.length ? F.cur + 1 + " / " + F.list.length + (F.truncated ? "+" : "") : "No results";
    }
    findCount.textContent = text;
    findInput.classList.toggle("nomatch", !!F.query && !F.list.length);
  }

  function clearMarks() {
    var marks = vbox.querySelectorAll("mark.fm");
    for (var i = 0; i < marks.length; i++) {
      var p = marks[i].parentNode;
      p.replaceChild(document.createTextNode(marks[i].textContent), marks[i]);
      p.normalize();
    }
  }

  /** The matches of the query again (after a new query, document or layout). */
  function findCompute() {
    var F = S.find;
    var r = S.L && F.query ? M.findMatches(S.L, F.query, F.cs, FIND_LIMIT) : { list: [], truncated: false };
    F.list = r.list;
    F.truncated = r.truncated;
    F.by = {};
    for (var i = 0; i < F.list.length; i++) {
      var line = F.list[i][0];
      (F.by[line] || (F.by[line] = [])).push(i);
    }
  }

  /** Where a search starts: the current match, else the cursor, else the top of the view. */
  function findStartLine(useRow) {
    var F = S.find;
    if (useRow && F.curRow >= 0 && S.L) {
      var l = S.L.lineOf(F.curRow, null);
      if (l >= 0) return l;
    }
    if (S.cursor >= 0) return S.cursor;
    return S.heights ? Math.max(0, topLine().line) : 0;
  }

  /** After a reload / layout switch: search again, keep the place; no scrolling and no marks
   *  here (the chunks are rendered afterwards and highlight themselves). */
  function findRefresh(useRow) {
    var F = S.find;
    if (!F.query || !F.active) return;
    findCompute();
    F.cur = M.matchFrom(F.list, findStartLine(useRow));
    F.curRow = F.cur >= 0 ? F.list[F.cur][1] : -1;
    findCounter();
  }

  function highlightIn(el) {
    var F = S.find;
    if (!F.list.length) return;
    var lines = el.querySelectorAll(".ln");
    for (var i = 0; i < lines.length; i++) {
      var idx = F.by[+lines[i].getAttribute("data-l")];
      if (!idx) continue;
      var txs = lines[i].querySelectorAll(".tx");
      for (var j = 0; j < txs.length; j++) {
        var sd = S.L.mode === "split" ? txs[j].closest(".side") : null;
        var side = sd ? sd.getAttribute("data-side") : "";
        var mine = idx.filter(function (k) {
          var s = F.list[k][3];
          return s === "" || s === "both" || s === side;
        });
        if (mine.length) markRanges(txs[j], mine);
      }
    }
  }

  /** Wrap the matches `ids` (indexes into S.find.list, in text order) of one code element. */
  function markRanges(tx, ids) {
    var F = S.find;
    var len = F.query.length;
    var walker = document.createTreeWalker(tx, NodeFilter.SHOW_TEXT);
    var nodes = [];
    while (walker.nextNode()) nodes.push(walker.currentNode);
    var pos = 0;
    var mi = 0;
    nodes.forEach(function (node) {
      var t = node.nodeValue;
      var a = pos;
      var b = pos + t.length;
      pos = b;
      while (mi < ids.length && F.list[ids[mi]][2] + len <= a) mi++;
      var frag = null;
      var at = 0;
      var j = mi;
      while (j < ids.length && F.list[ids[j]][2] < b) {
        var start = F.list[ids[j]][2];
        var s = Math.max(start, a) - a;
        var e = Math.min(start + len, b) - a;
        frag = frag || document.createDocumentFragment();
        if (s > at) frag.appendChild(document.createTextNode(t.slice(at, s)));
        var mark = document.createElement("mark");
        mark.className = ids[j] === F.cur ? "fm cur" : "fm";
        mark.setAttribute("data-m", String(ids[j]));
        mark.textContent = t.slice(s, e);
        frag.appendChild(mark);
        at = e;
        if (start + len > b) break; // goes on in the next text node
        j++;
      }
      if (frag) {
        if (at < t.length) frag.appendChild(document.createTextNode(t.slice(at)));
        node.parentNode.replaceChild(frag, node);
      }
    });
  }

  function findMarks() {
    clearMarks();
    Object.keys(S.rendered).forEach(function (k) {
      highlightIn(S.rendered[k]);
    });
  }

  function markCurrent() {
    var F = S.find;
    var old = vbox.querySelectorAll("mark.fm.cur");
    for (var i = 0; i < old.length; i++) old[i].classList.remove("cur");
    if (F.cur < 0) return;
    var now = vbox.querySelectorAll('mark.fm[data-m="' + F.cur + '"]');
    for (var j = 0; j < now.length; j++) now[j].classList.add("cur");
  }

  /** Make match `i` the current one: marks, counter, scrolled into view, the cursor on its line. */
  function findGoto(i, reveal, explicit) {
    var F = S.find;
    F.cur = i;
    F.curRow = i >= 0 ? F.list[i][1] : -1;
    markCurrent();
    findCounter();
    if (i < 0 || !reveal || !S.L) return;
    var m = F.list[i];
    if (S.hidden[m[0]] !== undefined) {
      // a match in a folded hunk: the hunk opens, whether or not the view scrolls
      setHunkOpen(S.hidden[m[0]], true);
      refreshBlocks();
    }
    var y = vbox.offsetTop + lineTop(m[0]);
    // keep the match out of the find bar (top right) and out of the edges
    var top = S.H + (S.find.open ? findBar.offsetHeight + 8 : 0);
    if (y < scroller.scrollTop + top || y + 3 * S.H > scroller.scrollTop + scroller.clientHeight) scrollToLine(m[0], "center");
    setCursor(m[0], m[3] === "old" || m[3] === "new" ? m[3] : undefined);
    if (explicit) S.sel = null; // typing keeps the selected lines, a step does not
    decorate();
    sendCursor();
    sendSelection();
  }

  /** Search for the typed query and go to the first match from the current place. */
  function runFind(reveal, explicit) {
    var F = S.find;
    clearTimeout(F.timer);
    F.timer = 0;
    F.query = findInput.value;
    F.active = true;
    findCompute();
    findMarks();
    findGoto(M.matchFrom(F.list, findStartLine(true)), reveal, explicit);
  }

  function findStep(dir) {
    var F = S.find;
    if (!F.query && !findInput.value) {
      openFind();
      return;
    }
    if (F.timer || !F.active || !F.list.length) runFind(true, true);
    else findGoto((F.cur + dir + F.list.length) % F.list.length, true, true);
  }

  /** A selection end as (line, side, column): it outlives the marks and the find input. */
  function selPoint(node, offset) {
    var el = node && node.nodeType === 1 ? node : node ? node.parentNode : null;
    var ln = el && el.closest ? el.closest(".ln") : null;
    if (!ln || !vbox.contains(ln)) return null;
    var tx = el.closest(".tx");
    var sd = el.closest(".side");
    var c = -1; // not in the text: the start of the line
    if (tx) {
      var pre = document.createRange();
      pre.selectNodeContents(tx);
      pre.setEnd(node, offset);
      c = pre.toString().length;
    }
    return { l: +ln.getAttribute("data-l"), side: sd ? sd.getAttribute("data-side") : null, c: c };
  }

  function domPoint(p) {
    var ln = lineEl(p.l);
    var scope = ln && p.side ? ln.querySelector('.side[data-side="' + p.side + '"]') : ln;
    var tx = scope ? scope.querySelector(".tx") : null;
    if (!tx) return null;
    if (p.c < 0) return [tx, 0];
    var w = document.createTreeWalker(tx, NodeFilter.SHOW_TEXT, null);
    var left = p.c;
    for (var n = w.nextNode(); n; n = w.nextNode()) {
      if (left <= n.nodeValue.length) return [n, left];
      left -= n.nodeValue.length;
    }
    return [tx, tx.childNodes.length];
  }

  /** The text selected with the mouse: focusing the find input takes it away. */
  function saveTextSelection() {
    var sel = window.getSelection ? window.getSelection() : null;
    if (!sel || sel.isCollapsed || !sel.rangeCount) return null;
    var r = sel.getRangeAt(0);
    var a = selPoint(r.startContainer, r.startOffset);
    var b = selPoint(r.endContainer, r.endOffset);
    return a && b ? { a: a, b: b } : null;
  }

  function restoreTextSelection(saved) {
    var a = saved ? domPoint(saved.a) : null;
    var b = saved ? domPoint(saved.b) : null;
    if (!a || !b) return; // a row is not rendered any more
    try {
      var r = document.createRange();
      r.setStart(a[0], a[1]);
      r.setEnd(b[0], b[1]);
      var sel = window.getSelection();
      sel.removeAllRanges();
      sel.addRange(r);
    } catch (_e) {
      /* the document changed under the saved points */
    }
  }

  function openFind() {
    var F = S.find;
    if (!F.open) F.saved = saveTextSelection();
    var sel = window.getSelection ? String(window.getSelection()) : "";
    if (sel && sel.length <= 200 && sel.indexOf("\n") < 0 && !typing(document.activeElement)) findInput.value = sel;
    else if (!findInput.value) findInput.value = F.query;
    F.open = true;
    findBar.hidden = false;
    placeFind();
    findInput.focus();
    findInput.select();
    if (findInput.value) runFind(true);
    else findCounter();
  }

  function closeFind() {
    var F = S.find;
    clearTimeout(F.timer);
    F.timer = 0;
    F.open = false;
    F.active = false;
    F.query = findInput.value;
    F.list = [];
    F.by = {};
    F.cur = -1;
    findBar.hidden = true;
    clearMarks();
    scroller.focus();
    restoreTextSelection(F.saved); // what was selected when the bar opened
    F.saved = null;
  }

  // a click in the diff while the bar is open: the old selection is not wanted any more
  vbox.addEventListener(
    "mousedown",
    function () {
      S.find.saved = null;
    },
    true
  );

  /** `find` from the host: Ctrl+F (show), F3 / Shift+F3 (next / prev), close. */
  function onFind(action) {
    if (!S.loaded) return;
    if (action === "show") openFind();
    else if (action === "next") findStep(1);
    else if (action === "prev") findStep(-1);
    else if (action === "close") closeFind();
  }

  findInput.addEventListener("input", function () {
    var F = S.find;
    clearTimeout(F.timer);
    F.timer = setTimeout(function () {
      runFind(true);
    }, 150);
  });
  findInput.addEventListener("keydown", function (e) {
    if (e.isComposing) return;
    if (e.key === "Enter") {
      e.preventDefault();
      findStep(e.shiftKey ? -1 : 1);
    } else if (e.key === "Escape") {
      e.preventDefault();
      closeFind();
    }
  });
  findCase.addEventListener("click", function () {
    S.find.cs = !S.find.cs;
    findCase.classList.toggle("on", S.find.cs);
    findCase.setAttribute("aria-pressed", S.find.cs ? "true" : "false");
    runFind(true);
    findInput.focus();
  });
  $("find-prev").addEventListener("click", function () {
    findStep(-1);
  });
  $("find-next").addEventListener("click", function () {
    findStep(1);
  });
  $("find-close").addEventListener("click", closeFind);
  window.addEventListener("resize", function () {
    if (S.find.open) placeFind();
  });

  // -- keyboard --------------------------------------------------------------------------------------
  function typing(t) {
    return !!(t && t.closest && t.closest("textarea, input, select, [contenteditable]"));
  }

  // a focused control keeps Enter / Space (activate it) and the letters for itself
  function onControl(t) {
    return !!(t && t.closest && t.closest("button, a, summary, select, [role=button]"));
  }

  document.addEventListener("keydown", function (e) {
    if (e.defaultPrevented || e.isComposing) return;
    var t = e.target;
    if (t && t.classList && t.classList.contains("cp-text")) {
      if (e.key === "Enter" && (e.ctrlKey || e.metaKey)) {
        var c = composerOf(t);
        if (c) {
          e.preventDefault();
          c.text = t.value;
          submitComposer(c, primaryMode(c));
        }
      }
      return;
    }
    if (t && t.id === "submit-body" && e.key === "Enter" && (e.ctrlKey || e.metaKey)) {
      e.preventDefault();
      submitReview();
      return;
    }
    if (typing(t) || !S.L || e.altKey) return;
    var control = onControl(t);
    var mod = e.ctrlKey || e.metaKey;
    var page = Math.max(1, Math.floor((scroller.clientHeight || 400) / S.H) - 2);
    var cur = S.cursor < 0 ? -1 : S.cursor;
    var handled = true;
    switch (e.key) {
      case "ArrowDown":
        if (mod) return;
        moveCursor(cur + 1, e.shiftKey);
        break;
      case "ArrowUp":
        if (mod) return;
        moveCursor(Math.max(0, cur - 1), e.shiftKey);
        break;
      case "PageDown":
        if (mod) return;
        moveCursor(Math.max(0, cur) + page, e.shiftKey);
        break;
      case "PageUp":
        if (mod) return;
        moveCursor(Math.max(0, cur - page), e.shiftKey);
        break;
      case "Home":
        moveCursor(0, e.shiftKey);
        break;
      case "End":
        moveCursor(S.L.n - 1, e.shiftKey);
        break;
      case "Escape":
        if (S.find.open || S.find.active) closeFind();
        else if (S.sel) setSel(null);
        else if (S.submit) {
          S.submit = null;
          renderReview();
        } else handled = false;
        break;
      case "Enter":
        if (mod || control || S.cursor < 0) return;
        openAt(S.cursor, S.side, 0);
        break;
      default:
        if (control || composing()) return;
        handled = !mod && !e.shiftKey ? letter(e.key) : false;
        if (!handled && !mod && e.key === "]") handled = letter("]");
        if (!handled && !mod && e.key === "[") handled = letter("[");
    }
    if (handled) e.preventDefault();
  });

  function letter(k) {
    switch (k) {
      case "c":
        selectionComment();
        return true;
      case "s":
        stageAction("stage");
        return true;
      case "u":
        stageAction("unstage");
        return true;
      case "x":
        stageAction("discard");
        return true;
      case "]":
        nav("change", 1);
        return true;
      case "[":
        nav("change", -1);
        return true;
      case "n":
        nav("comment", 1);
        return true;
      case "p":
        nav("comment", -1);
        return true;
      case "v":
        toggleViewed();
        return true;
    }
    return false;
  }

  // -- scrolling, resizing, theme ---------------------------------------------------------------------
  // the next frame — or a timer, whichever comes first: a hidden / occluded web view may
  // not run animation frames at all
  var frame = 0;
  var frameTimer = 0;
  function onScrolled() {
    if (frame) cancelAnimationFrame(frame);
    clearTimeout(frameTimer);
    frame = 0;
    frameTimer = 0;
    update();
  }
  scroller.addEventListener("scroll", function () {
    if (frame || frameTimer) return;
    frame = requestAnimationFrame(onScrolled);
    frameTimer = setTimeout(onScrolled, 60);
  });

  var resizeTimer = 0;
  window.addEventListener("resize", function () {
    clearTimeout(resizeTimer);
    resizeTimer = setTimeout(function () {
      update();
      syncHbars();
      MM.dirty();
    }, 50);
  });

  function onTheme() {
    if (!S.loaded) return;
    var anchor = topLine();
    var h = S.H;
    measureFont();
    if (h !== S.H) rebuild(true);
    update();
    if (anchor.line >= 0) scrollToLine(anchor.line, "top", anchor.off);
    decorate();
    syncHbars();
    MM.dirty();
  }

  // -- minimap (minimap.js) ------------------------------------------------------------------------
  // the strip at the right edge: the whole diff scaled to the page, the line marks on top; the
  // page's logic is in minimap.js, this only tells it about the shown lines
  var mmRows = {}; // row -> the review assist's marks on it (made per draw)

  function mmKind(l) {
    var p = S.L.pair(l);
    var k = 0;
    if (p[0] >= 0 && S.rows[p[0]][K] === "-") k |= MMAP.REMOVED;
    if (p[1] >= 0 && S.rows[p[1]][K] === "+") k |= MMAP.ADDED;
    return k;
  }

  /** The marks of each row of an annotated hunk: sorted by their first line, cut off early. */
  function mmPrepare() {
    mmRows = {};
    if (!S.marked) return;
    Object.keys(S.ann).forEach(function (i) {
      var a = S.ann[i];
      var h = S.hunks[i];
      if (!a || !h || !a.marks.length) return;
      var by = { old: [], new: [] };
      a.marks.forEach(function (m) {
        by[m.side].push(m);
      });
      by.old.sort(byFirst);
      by.new.sort(byFirst);
      for (var r = h.first; r <= h.last && r < S.rows.length; r++) {
        var found = [];
        mmFind(found, by.old, S.rows[r][OLD]);
        mmFind(found, by.new, S.rows[r][NEW]);
        if (found.length) mmRows[r] = found;
      }
    });
  }

  function byFirst(a, b) {
    return a.first - b.first;
  }

  function mmFind(out, list, n) {
    if (n == null) return;
    for (var k = 0; k < list.length && list[k].first <= n; k++) if (list[k].last >= n) out.push(list[k]);
  }

  function mmMark(l) {
    var p = S.L.pair(l);
    var marks = [];
    if (p[0] >= 0 && mmRows[p[0]]) marks = marks.concat(mmRows[p[0]]);
    if (p[1] >= 0 && p[1] !== p[0] && mmRows[p[1]]) marks = marks.concat(mmRows[p[1]]);
    var look = R.markLook(marks);
    return look ? { bar: look.bar, sign: look.sign } : null;
  }

  function mmColors() {
    var cs = getComputedStyle(root);
    function v(name, fb) {
      return cs.getPropertyValue(name).trim() || fb;
    }
    var sign = { error: v("--dv-error", "#f14c4c"), warning: v("--dv-warning", "#cca700"), info: v("--dv-accent", "#4fa6ff") };
    return {
      added: v("--dv-added-word", "rgba(46,160,67,0.4)"),
      removed: v("--dv-removed-word", "rgba(248,81,73,0.4)"),
      "diag-error": sign.error,
      "diag-warning": sign.warning,
      "diag-info": sign.info,
      uncovered: sign.warning,
      "uncovered-stale": v("--dv-muted", "#8b8f97"),
      info: sign.info,
    };
  }

  var MMAP = window.DiffMinimap;
  var MM = MMAP.create({
    scroller: scroller,
    strip: $("mm"),
    canvas: $("mm-cv"),
    box: $("mm-box"),
    chunk: CHUNK,
    n: function () {
      return S.L ? S.L.n : 0;
    },
    count: function () {
      return S.L ? S.chunks.length : 0;
    },
    top: function (ci) {
      return S.heights.top(ci);
    },
    size: function (ci) {
      return S.heights.h[ci];
    },
    offset: function () {
      return vbox.offsetTop;
    },
    kind: mmKind,
    hidden: function (l) {
      return S.hidden[l] !== undefined;
    },
    mark: mmMark,
    split: function () {
      return !!S.L && S.L.mode === "split";
    },
    prepare: mmPrepare,
    colors: mmColors,
    onShown: function (shown) {
      root.classList.toggle("mm-on", shown);
      if (S.loaded) {
        update(); // the page got narrower / wider
        syncHbars();
      }
    },
  });

  // -- tests / debugging ----------------------------------------------------------------------------
  window.diffview = {
    stats: function () {
      return {
        loaded: S.loaded,
        layout: S.L ? S.L.mode : S.layout,
        lines: S.L ? S.L.n : 0,
        rows: S.rows.length,
        domLines: vbox.querySelectorAll(".ln").length,
        chunks: Object.keys(S.rendered).length,
        cursor: S.cursor,
        cursorRow: cursorRow(),
        sel: selRows(),
        composers: Object.keys(S.composers),
        threads: vbox.querySelectorAll(".thread:not(.rv-notes)").length,
        notes: vbox.querySelectorAll(".rv-note").length,
        annotated: Object.keys(S.ann).length,
        hidden: Object.keys(S.hidden).length,
        marks: vbox.querySelectorAll(".lm").length,
        rowHeight: S.H,
        total: S.heights ? S.heights.total() : 0,
        scrollTop: scroller.scrollTop,
        initMs: S.stats.initMs,
        paintMs: S.stats.paintMs,
        inits: S.stats.inits,
        minimap: MM.state(),
        find: { open: S.find.open, matches: S.find.list.length, cur: S.find.cur, marks: vbox.querySelectorAll("mark.fm").length },
      };
    },
  };

  if (window.u3k) {
    window.u3k.onTheme(onTheme);
    window.u3k.onMessage(onMessage);
  }
})();
