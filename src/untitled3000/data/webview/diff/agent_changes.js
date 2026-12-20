/*
 * Untitled 3000 — the Agent changes page (docs/dev/agent-changes.md, "The UI").
 * Host → page: u3k.onMessage({type: "state", checkpoints: [{id, text}], checkpoint, turns:
 * [{id, text}] (one turn each; "turn:last" first), choice (the select's value), counter:
 * {text, warning} | null (what the turn changed), rows:
 * [{path, rel, kind, added, removed, revertible, pending, state, failed, in_tab}] (pending: the counts are
 * still being looked up; in_tab: a revert put the checkpoint's text into the open tab, not saved:
 * the row says so and has a Save button, which posts action revert_file with the row's path), selected, notes, busy,
 * loaded, enabled: {action: bool}, empty, tour: {summary, attention, steps: [{rel, line, text}],
 * current} | null, grouping: "file" | "risk", risk: {busy, gen, note, groups: [{kind, title, count,
 * more, items: [{i, rel, start, end, side, reason}]}]}}); the tour is the agent's review guide; page → host: u3k.post({type: select | open |
 * checkpoint | action | menu | tour {index} | group {value} | risk {index, gen}, …}) — validated by core/agent_review.parse_command.
 * File names go into the DOM only through textContent, never innerHTML.
 */
(function () {
  "use strict";

  var state = null;
  var selected = null;
  var shown = null; // the rows in the table, as JSON (null: no table)
  var shownKeys = null; // their paths and kinds, as JSON: the table's shape
  var shownRows = []; // each row's JSON, for the in-place update
  var shownCp = null; // the chooser's options, as JSON, and the value it was given
  var shownChoice = null;
  var shownTour = null; // the tour, as JSON

  function $(id) {
    return document.getElementById(id);
  }

  function el(tag, cls, text) {
    var e = document.createElement(tag);
    if (cls) e.className = cls;
    if (text != null) e.textContent = text;
    return e;
  }

  function post(msg) {
    u3k.post(msg);
  }

  function select(path, tell) {
    var moved = tell || path !== selected; // else the user may have scrolled away from it
    selected = path;
    var rows = document.querySelectorAll("table.files tr");
    for (var i = 0; i < rows.length; i++) {
      var on = rows[i].getAttribute("data-path") === path;
      rows[i].classList.toggle("sel", on);
      if (on && moved) rows[i].scrollIntoView({ block: "nearest" });
    }
    if (tell) post({ type: "select", path: path });
  }

  function renderTour(t) {
    var box = $("tour");
    box.textContent = "";
    box.hidden = !t;
    if (!t) return;
    box.appendChild(el("div", "tour-title", "Agent's review guide (the agent's own words, local only)"));
    box.appendChild(el("div", "tour-summary", t.summary || ""));
    (t.attention || []).forEach(function (a) {
      box.appendChild(el("div", "tour-attention", "! " + a));
    });
    var steps = t.steps || [];
    steps.forEach(function (st, i) {
      var b = el("button", "tour-step" + (i === t.current ? " cur" : ""));
      b.type = "button";
      b.setAttribute("data-step", String(i));
      b.textContent = i + 1 + ". " + st.rel + (st.line ? ":" + st.line : "") + (st.text ? " - " + st.text : "");
      box.appendChild(b);
    });
  }

  $("tour").addEventListener("click", function (e) {
    var b = e.target;
    var i = b && b.getAttribute ? b.getAttribute("data-step") : null;
    if (i !== null) post({ type: "tour", index: parseInt(i, 10) });
  });

  function renderRisk(r) {
    var list = $("list");
    shown = null;
    list.textContent = "";
    if (r.busy) list.appendChild(el("div", "risk-note", "Looking at the changed hunks…"));
    if (r.note) list.appendChild(el("div", "risk-note", r.note));
    var groups = r.groups || [];
    if (!groups.length && !r.busy) list.appendChild(el("div", "notice", "No changed hunks to list."));
    groups.forEach(function (g) {
      list.appendChild(el("div", "risk-head k-" + g.kind, g.title + " (" + g.count + ")"));
      (g.items || []).forEach(function (it) {
        var b = el("button", "risk-item");
        b.type = "button";
        b.setAttribute("data-risk", String(it.i));
        var lines = it.start === it.end ? String(it.start) : it.start + "-" + it.end;
        b.appendChild(el("span", "where", it.rel + ":" + lines + (it.side === "old" ? " (removed)" : "")));
        b.appendChild(el("span", "why", it.reason || ""));
        b.title = it.reason || "";
        list.appendChild(b);
      });
      if (g.more) list.appendChild(el("div", "risk-more", g.more + " more"));
    });
  }

  $("group").addEventListener("click", function (e) {
    var g = e.target && e.target.getAttribute ? e.target.getAttribute("data-group") : null;
    if (g && !(state && state.grouping === g)) post({ type: "group", value: g });
  });

  $("list").addEventListener("click", function (e) {
    var t = e.target;
    while (t && t !== this && !(t.getAttribute && t.getAttribute("data-risk") !== null)) t = t.parentElement;
    var i = t && t.getAttribute ? t.getAttribute("data-risk") : null;
    if (i !== null && state && state.risk) post({ type: "risk", index: parseInt(i, 10), gen: state.risk.gen });
  });

  function render(s) {
    state = s;
    var gb = document.querySelectorAll("#group button");
    for (var gi = 0; gi < gb.length; gi++) {
      gb[gi].setAttribute("aria-pressed", String(gb[gi].getAttribute("data-group") === (s.grouping || "file")));
    }
    var tourKey = JSON.stringify(s.tour || null);
    if (tourKey !== shownTour) {
      shownTour = tourKey;
      renderTour(s.tour || null);
    }
    renderChooser(s);
    var counter = s.counter || null;
    $("counter").textContent = counter ? counter.text : "";
    var rows = s.rows || [];
    $("summary").textContent = rows.length ? rows.length + (rows.length === 1 ? " file" : " files") : "";
    var notes = $("notes");
    notes.textContent = "";
    (s.notes || []).forEach(function (n) {
      notes.appendChild(el("div", "", n));
    });
    var warning = counter && counter.warning ? counter.warning : "";
    if (warning) notes.appendChild(el("div", "turn-warning", warning));
    notes.hidden = !(s.notes || []).length && !warning;
    $("busy").textContent = s.busy || "";
    var buttons = document.querySelectorAll("#foot button[data-action]");
    for (var i = 0; i < buttons.length; i++) {
      var name = buttons[i].getAttribute("data-action");
      buttons[i].disabled = !(s.enabled && s.enabled[name]);
    }
    var list = $("list");
    if (s.grouping === "risk" && s.risk) {
      renderRisk(s.risk);
      return;
    }
    var key = JSON.stringify(rows);
    if (rows.length && key === shown) {
      // the same rows (a selection, the buttons): the table stays, so the second click of
      // a double click finds the row the first one hit
      select(s.selected, false);
      return;
    }
    var keys = JSON.stringify(
      rows.map(function (r) {
        return [r.path, r.kind];
      })
    );
    var table = list.querySelector("table.files");
    if (rows.length && table && keys === shownKeys) {
      // the same files, other numbers (counts that came in later, a failure): the cells are
      // updated where they are, so the scroll position, the selection and a click in
      // progress do not move
      shown = key;
      var trs = table.querySelectorAll("tr");
      rows.forEach(function (r, i) {
        var j = JSON.stringify(r);
        if (j === shownRows[i]) return;
        shownRows[i] = j;
        fillCells(trs[i], r);
      });
      select(s.selected, false);
      return;
    }
    shown = rows.length ? key : null;
    shownKeys = rows.length ? keys : null;
    shownRows = rows.map(function (r) {
      return JSON.stringify(r);
    });
    var scroll = list.scrollTop;
    list.textContent = "";
    if (!rows.length) {
      if (s.empty) list.appendChild(el("div", "notice", s.empty));
      else if (!s.loaded && s.checkpoint) list.appendChild(el("div", "notice", "Loading…"));
      return;
    }
    table = el("table", "files");
    rows.forEach(function (r) {
      var tr = el("tr");
      tr.setAttribute("data-path", r.path);
      tr.title = r.path;
      fillCells(tr, r);
      table.appendChild(tr);
    });
    list.appendChild(table);
    list.scrollTop = scroll;
    select(s.selected, false);
  }

  // the checkpoint / turn chooser: built again only when its options changed — a state comes
  // every moment while counts arrive, and a rebuild would close an open drop-down
  function renderChooser(s) {
    var cp = $("cp");
    cp.disabled = !(s.checkpoints || []).length || !!s.busy;
    var choice = s.choice || s.checkpoint;
    var turns = s.turns || [];
    var key = JSON.stringify([s.checkpoints || [], turns, choice]);
    if (key === shownCp && cp.value === shownChoice) return;
    shownCp = key;
    cp.textContent = "";
    function addOptions(parent, list, prefix) {
      list.forEach(function (c) {
        var o = el("option", "", prefix + c.text);
        o.value = c.id;
        if (c.id === choice) o.selected = true;
        parent.appendChild(o);
      });
    }
    document.querySelector('label[for="cp"]').textContent = turns.length ? "Show" : "Since";
    if (turns.length) {
      // two groups: "since" a checkpoint (up to now) and one turn (its two checkpoints)
      var since = el("optgroup");
      since.label = "Since a checkpoint";
      addOptions(since, s.checkpoints || [], "");
      var one = el("optgroup");
      one.label = "One turn";
      addOptions(one, turns, "");
      cp.appendChild(since);
      cp.appendChild(one);
    } else {
      addOptions(cp, s.checkpoints || [], "");
    }
    shownChoice = cp.value;
  }

  // the cells of a row: path, kind, +/- lines ("…" while they are looked up), state
  function fillCells(tr, r) {
    tr.textContent = "";
    tr.appendChild(el("td", "path", r.rel + (r.threads ? "  \u00b7 " + r.threads + (r.threads === 1 ? " open thread" : " open threads") : "")));
    tr.appendChild(el("td", "k-" + r.kind, r.kind));
    var n = el("td");
    if (r.added != null) {
      n.appendChild(el("span", "n-add", "+" + r.added));
      n.appendChild(document.createTextNode(" "));
      n.appendChild(el("span", "n-del", "-" + r.removed));
    } else if (r.pending) {
      n.appendChild(el("span", "n-wait", "…"));
      n.title = "counting the changed lines";
    }
    tr.appendChild(n);
    var st = el("td", "state" + (r.failed ? " failed" : ""), r.state || "");
    if (r.in_tab) {
      var save = el("button", "row-save", "Save");
      save.type = "button";
      save.setAttribute("data-row-save", r.path);
      save.title = "save the open tab: writes the checkpoint's text to the file";
      st.appendChild(document.createTextNode(" "));
      st.appendChild(save);
    }
    tr.appendChild(st);
  }

  function rowOf(e) {
    var t = e.target;
    while (t && t.tagName !== "TR") t = t.parentElement;
    return t ? t.getAttribute("data-path") : null;
  }

  $("list").addEventListener("click", function (e) {
    var t = e.target;
    if (t && t.getAttribute && t.getAttribute("data-row-save")) {
      post({ type: "action", name: "revert_file", path: t.getAttribute("data-row-save") });
      return;
    }
    var p = rowOf(e);
    if (p) select(p, true);
  });
  $("list").addEventListener("dblclick", function (e) {
    var p = rowOf(e);
    if (p) post({ type: "open", path: p });
  });
  $("list").addEventListener("contextmenu", function (e) {
    e.preventDefault();
    var p = rowOf(e);
    if (p) select(p, true);
    var msg = { type: "menu", x: Math.round(e.clientX), y: Math.round(e.clientY) };
    if (p) msg.path = p;
    post(msg);
  });
  $("cp").addEventListener("change", function () {
    post({ type: "checkpoint", id: $("cp").value });
  });
  $("foot").addEventListener("click", function (e) {
    var b = e.target;
    var name = b && b.getAttribute ? b.getAttribute("data-action") : null;
    if (!name || b.disabled) return;
    var msg = { type: "action", name: name };
    if (selected && (name === "accept_file" || name === "revert_file")) msg.path = selected;
    post(msg);
  });

  document.addEventListener("keydown", function (e) {
    if (e.defaultPrevented || e.isComposing || e.ctrlKey || e.altKey || e.metaKey) return;
    var t = e.target;
    if (t && (t.tagName === "BUTTON" || t.tagName === "SELECT")) return;
    var rows = (state && state.rows) || [];
    if (!rows.length || (state && state.grouping === "risk")) return;
    var i = -1;
    for (var k = 0; k < rows.length; k++) if (rows[k].path === selected) i = k;
    if (e.key === "ArrowDown" || e.key === "ArrowUp") {
      e.preventDefault();
      i = e.key === "ArrowDown" ? Math.min(rows.length - 1, i + 1) : Math.max(0, i - 1);
      select(rows[i].path, true);
    } else if (e.key === "Enter" && selected) {
      e.preventDefault();
      post({ type: "open", path: selected });
    }
  });

  render({ type: "state", rows: [], notes: [], checkpoints: [], enabled: {} });
  u3k.onMessage(function (msg) {
    if (msg && msg.type === "state") render(msg);
  });
})();
