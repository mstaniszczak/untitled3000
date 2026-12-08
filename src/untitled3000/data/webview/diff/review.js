/*
 * Untitled 3000 — the review assist's part of the diff page: per-hunk annotations (badges,
 * a collapsed state, notes, the reviewed state, actions) as HTML strings, no DOM. Contract:
 * docs/dev/review-assist.md ("Messages", "The page"). Plain JS, no build step; loaded after
 * model.js and before diff.js (window.DiffReview), and by the node tests (module.exports).
 *
 * Every text here may come from an agent: it is escaped (DiffModel.esc) wherever it goes —
 * element text, title and data attributes — and never used as HTML. Ids and kinds that end
 * up in classes / data attributes must be tokens ([a-z0-9][a-z0-9_.-]*), else they are
 * dropped (ids) or replaced (kinds: "info").
 */
(function (root) {
  "use strict";

  var M = typeof module === "object" && module.exports ? require("./model.js") : root.DiffModel;
  var esc = M.esc;
  var TOKEN = /^[a-z0-9][a-z0-9_.-]{0,47}$/;
  var KEY = /^[A-Za-z0-9_.:+\/=-]{1,128}$/;
  // what the host caps texts to (core/review/annotations.py), checked again here
  var MAX_SHORT = 48;
  var MAX_TOOLTIP = 300;
  var MAX_SUMMARY = 120;
  var MAX_NOTE = 4000;
  var MAX_BADGES = 6;
  var MAX_NOTES = 20;
  var MAX_ACTIONS = 4;
  // note author kinds the page shows (a note of any other author is dropped)
  var AUTHORS = { agent: "Agent" };
  // removed from every text, as the host does (core/review/annotations.py REMOVED; tab and
  // newline kept; surrogates: only lone ones are removed, below)
  var REMOVED = [[0x00, 0x08], [0x0b, 0x1f], [0x7f, 0x9f], [0x61c, 0x61c], [0x200b, 0x200f], [0x202a, 0x202e], [0x2060, 0x2060], [0x2066, 0x2069], [0xfeff, 0xfeff]];
  // the reviewed indicator's look is the page's own: a badge may not imitate it
  var CHECKS = String.fromCharCode(0x2611, 0x2705, 0x2713, 0x2714);
  var REVIEWED = /reviewed/i;

  function removed(c) {
    for (var i = 0; i < REMOVED.length; i++) if (c >= REMOVED[i][0] && c <= REMOVED[i][1]) return true;
    return false;
  }

  /** Untrusted text: invisible / bidi / control characters and lone surrogates removed, the
   *  line and paragraph separators a newline (`multiline`) or a space. */
  function clean(s, multiline) {
    var out = "";
    for (var i = 0; i < s.length; i++) {
      var c = s.charCodeAt(i);
      if (c >= 0xd800 && c <= 0xdbff) {
        var d = s.charCodeAt(i + 1);
        if (d >= 0xdc00 && d <= 0xdfff) {
          out += s.charAt(i) + s.charAt(i + 1);
          i++;
        }
        continue;
      }
      if (c >= 0xdc00 && c <= 0xdfff) continue;
      if (c === 0x2028 || c === 0x2029) out += multiline ? "\n" : " ";
      else if (!removed(c)) out += s.charAt(i);
    }
    return out;
  }

  /** `v` cleaned and cut to `max` UTF-16 units like the host cuts (the last one "…", never
   *  inside a surrogate pair): a text within the cap passes as it is. */
  function str(v, max, multiline) {
    if (typeof v !== "string") return "";
    var s = clean(v, !!multiline);
    if (s.length <= max) return s;
    var end = max - 1;
    var c = s.charCodeAt(end - 1);
    if (c >= 0xd800 && c <= 0xdbff) end--;
    return s.slice(0, end) + "…";
  }

  /** A badge text that would pass for the reviewed indicator ("Reviewed", a check mark). */
  function imitates(text) {
    if (REVIEWED.test(text)) return true;
    for (var i = 0; i < CHECKS.length; i++) if (text.indexOf(CHECKS.charAt(i)) >= 0) return true;
    return false;
  }

  function token(v) {
    return typeof v === "string" && TOKEN.test(v) ? v : "";
  }

  function list(v, max) {
    return Array.isArray(v) ? v.slice(0, max) : [];
  }

  /** One hunk's annotations from the host's wire form, checked; null: not usable. */
  function normalizeOne(a, nHunks) {
    if (!a || typeof a !== "object") return null;
    var h = a.hunk;
    if (typeof h !== "number" || h !== Math.floor(h) || h < 0 || h >= nHunks) return null;
    var out = {
      hunk: h,
      key: typeof a.key === "string" && KEY.test(a.key) ? a.key : null,
      badges: [],
      collapsed: typeof a.collapsed === "string" ? str(a.collapsed, MAX_SUMMARY) || "collapsed" : null,
      notes: [],
      reviewed: a.reviewed === true ? true : a.reviewed === false ? false : null,
      actions: [],
    };
    list(a.badges, MAX_BADGES).forEach(function (b) {
      var text = b && str(b.text, MAX_SHORT);
      if (text && !imitates(text)) out.badges.push({ kind: token(b.kind) || "info", text: text, tooltip: str(b.tooltip, MAX_TOOLTIP) });
    });
    list(a.notes, MAX_NOTES).forEach(function (n) {
      var text = n && str(n.text, MAX_NOTE, true);
      var known = n && typeof n.author === "string" && Object.prototype.hasOwnProperty.call(AUTHORS, n.author);
      if (text && known) out.notes.push({ author: n.author, text: text, outdated: n.outdated === true });
    });
    list(a.actions, MAX_ACTIONS).forEach(function (x) {
      var label = x && str(x.label, MAX_SHORT);
      if (label && token(x.provider) && token(x.id)) {
        out.actions.push({ provider: x.provider, id: x.id, label: label, tooltip: str(x.tooltip, MAX_TOOLTIP) });
      }
    });
    return out;
  }

  /** The `annotations` list → {hunk index: annotation}; entries for hunks the document does
   *  not have, and malformed ones, are dropped (the last one of a hunk wins). */
  function normalize(hunks, nHunks) {
    var out = {};
    (Array.isArray(hunks) ? hunks : []).forEach(function (a) {
      var n = normalizeOne(a, nHunks);
      if (n) out[n.hunk] = n;
    });
    return out;
  }

  /** What remembers the user's Show / Collapse of a hunk across refreshes: the content key,
   *  else the hunk's header. */
  function openKey(ann, header) {
    return ann && ann.key ? "k:" + ann.key : "h:" + (header || "");
  }

  /** The hunk is folded into its header row (collapsed by a provider, not shown by the user). */
  function folded(ann, open) {
    return !!(ann && ann.collapsed !== null && !open);
  }

  /** The hunks folded away on layout lines lo..hi (`hidden`: line -> hunk index), sorted:
   *  what a selection over them would act on without the user seeing it. */
  function foldedIn(hidden, lo, hi) {
    var seen = {};
    var out = [];
    for (var l = Math.max(0, lo); l <= hi; l++) {
      var h = hidden[l];
      if (h !== undefined && !seen[h]) {
        seen[h] = true;
        out.push(h);
      }
    }
    return out.sort(function (a, b) {
      return a - b;
    });
  }

  /** The nearest shown line from `line` (of `n`) in direction `dir` (< 0: up), else the other
   *  way; -1: every line is folded away. */
  function nearestShown(hidden, n, line, dir) {
    var step = dir < 0 ? -1 : 1;
    for (var pass = 0; pass < 2; pass++, step = -step) {
      for (var l = line; l >= 0 && l < n; l += step) if (hidden[l] === undefined) return l;
    }
    return -1;
  }

  function attr(name, value) {
    return value ? " " + name + '="' + esc(value) + '"' : "";
  }

  function authorLabel(author) {
    return Object.prototype.hasOwnProperty.call(AUTHORS, author) ? AUTHORS[author] : "Notes";
  }

  /** The hunk header's middle part: the reviewed state, the badges and (folded) the summary. */
  function headHtml(ann, open) {
    if (!ann) return "";
    var h = "";
    if (ann.reviewed === true) h += '<span class="badge ok rv-state" title="You marked this hunk reviewed">✓ Reviewed</span>';
    else if (ann.reviewed === false) h += '<span class="badge rv-state rv-no" title="Not reviewed yet">Not reviewed</span>';
    ann.badges.forEach(function (b) {
      h += '<span class="badge rv-b k-' + b.kind + '"' + attr("title", b.tooltip) + ">" + esc(b.text) + "</span>";
    });
    if (folded(ann, open)) h += '<span class="rv-sum"' + attr("title", ann.collapsed) + ">" + esc(ann.collapsed) + "</span>";
    return h ? '<span class="rv">' + h + "</span>" : "";
  }

  /** The hunk header's buttons of the review assist: Show / Collapse, then the providers'
   *  actions (data-p: provider, data-id: action — both tokens). */
  function actsHtml(ann, open, i) {
    if (!ann) return "";
    var at = ' data-h="' + (i | 0) + '"';
    var h = "";
    if (ann.collapsed !== null) {
      h += open
        ? '<button type="button" class="act rv-toggle" data-a="hunk-toggle"' + at + ' title="Fold this hunk into its header again">Collapse</button>'
        : '<button type="button" class="act rv-toggle" data-a="hunk-toggle"' + at + ' title="Show the lines of this hunk">Show lines</button>';
    }
    ann.actions.forEach(function (x) {
      h += '<button type="button" class="act rv-act" data-a="hunk-action"' + at + ' data-p="' + esc(x.provider) + '" data-id="' + esc(x.id) + '"' + attr("title", x.tooltip) + ">" + esc(x.label) + "</button>";
    });
    return h;
  }

  /** The notes under a hunk, in the look of a review thread — labelled by author kind, local
   *  only (never posted, no reply / edit). "" without notes. */
  function notesHtml(ann, i) {
    if (!ann || !ann.notes.length) return "";
    var authors = {};
    ann.notes.forEach(function (n) {
      authors[n.author] = true;
    });
    var who = Object.keys(authors);
    var h = '<div class="blk thread rv-notes" data-n="' + (i | 0) + '"><div class="th-head">';
    h += '<span class="badge rv-who">' + esc(who.length === 1 ? authorLabel(who[0]) : "Notes") + "</span>";
    h += "<span>" + (ann.notes.length === 1 ? "Note on this hunk" : ann.notes.length + " notes on this hunk") + "</span>";
    h += '<span class="sp"></span><span class="muted" title="Shown only in this editor: never posted to a pull / merge request">local only</span></div>';
    ann.notes.forEach(function (n) {
      h += '<div class="cm rv-note"><div class="cm-head"><span class="author">' + esc(authorLabel(n.author)) + "</span>";
      if (n.outdated) h += '<span class="badge warn" title="Written for an earlier version of this hunk">Outdated</span>';
      h += '</div><div class="rv-text">' + esc(n.text) + "</div></div>";
    });
    return h + "</div>";
  }

  var api = {
    normalize: normalize,
    openKey: openKey,
    folded: folded,
    foldedIn: foldedIn,
    nearestShown: nearestShown,
    headHtml: headHtml,
    actsHtml: actsHtml,
    notesHtml: notesHtml,
    AUTHORS: AUTHORS,
  };
  if (typeof module === "object" && module.exports) module.exports = api;
  else root.DiffReview = api;
})(typeof window !== "undefined" ? window : this);
