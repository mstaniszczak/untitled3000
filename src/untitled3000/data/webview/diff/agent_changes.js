/*
 * Untitled 3000 — the Agent changes page (docs/dev/agent-changes.md, "The UI").
 * Host → page: u3k.onMessage({type: "state", checkpoints: [{id, text}], checkpoint, turns:
 * [{id, text}] (one turn each; "turn:last" first), choice (the select's value), counter:
 * {text, warning} | null (what the turn changed), rows:
 * [{path, rel, kind, added, removed, revertible, state, failed}], selected, notes, busy,
 * loaded, enabled: {action: bool}, empty, tour: {summary, attention, steps: [{rel, line, text}],
 * current} | null}); the tour is the agent's review guide; page → host: u3k.post({type: select | open |
 * checkpoint | action | menu | tour {index}, …}) — validated by core/agent_review.parse_command.
 * File names go into the DOM only through textContent, never innerHTML.
 */
(function () {
  "use strict";

  var state = null;
  var selected = null;
  var shown = null; // the rows in the table, as JSON (null: no table)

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
    selected = path;
    var rows = document.querySelectorAll("table.files tr");
    for (var i = 0; i < rows.length; i++) {
      var on = rows[i].getAttribute("data-path") === path;
      rows[i].classList.toggle("sel", on);
      if (on) rows[i].scrollIntoView({ block: "nearest" });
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

  function render(s) {
    state = s;
    renderTour(s.tour || null);
    var cp = $("cp");
    cp.textContent = "";
    var choice = s.choice || s.checkpoint;
    var turns = s.turns || [];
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
    cp.disabled = !(s.checkpoints || []).length || !!s.busy;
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
    var key = JSON.stringify(rows);
    if (rows.length && key === shown) {
      // the same rows (a selection, the buttons): the table stays, so the second click of
      // a double click finds the row the first one hit
      select(s.selected, false);
      return;
    }
    shown = rows.length ? key : null;
    list.textContent = "";
    if (!rows.length) {
      if (s.empty) list.appendChild(el("div", "notice", s.empty));
      else if (!s.loaded && s.checkpoint) list.appendChild(el("div", "notice", "Loading…"));
      return;
    }
    var table = el("table", "files");
    rows.forEach(function (r) {
      var tr = el("tr");
      tr.setAttribute("data-path", r.path);
      tr.title = r.path;
      tr.appendChild(el("td", "path", r.rel));
      tr.appendChild(el("td", "k-" + r.kind, r.kind));
      var n = el("td");
      if (r.added != null) {
        n.appendChild(el("span", "n-add", "+" + r.added));
        n.appendChild(document.createTextNode(" "));
        n.appendChild(el("span", "n-del", "-" + r.removed));
      }
      tr.appendChild(n);
      tr.appendChild(el("td", "state" + (r.failed ? " failed" : ""), r.state || ""));
      table.appendChild(tr);
    });
    list.appendChild(table);
    select(s.selected, false);
  }

  function rowOf(e) {
    var t = e.target;
    while (t && t.tagName !== "TR") t = t.parentElement;
    return t ? t.getAttribute("data-path") : null;
  }

  $("list").addEventListener("click", function (e) {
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
    if (!rows.length) return;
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
