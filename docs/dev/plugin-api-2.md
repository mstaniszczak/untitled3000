# Plugin API 2.0: migration guide

Editor 0.11.0 (Plugin API **1.11.0**) adds the new spellings and reports the old ones; nothing
breaks. Editor 0.13.0 (API **2.0.0**) removes them for plugins that say they are ready. The
table of retired names is `src/untitled3000/api/_deprecation.py` (one row per name; each row's
`guide` is an anchor on this page).

## Timeline

| Editor | Plugin API | A plugin without `"api"` (or `"api": 1`) | A plugin with `"api": 2` |
|---|---|---|---|
| 0.11.0 | 1.11.0 | runs; a retired spelling works and is reported in the Plugins log | runs; a retired spelling raises `api.PluginApiDeprecationWarning` at the call site |
| 0.12.0 | 1.x | as in 0.11.0 | as in 0.11.0 |
| 0.13.0 | 2.0.0 | **compatibility mode**: runs, retired spellings still work and are reported | the retired spellings are gone (`AttributeError` / `TypeError`) |
| 0.14.0 | 2.x | compatibility mode is removed: the plugin must be migrated | as in 0.13.0 |

`"api"` is a whole number in `plugin.json`: the API major the plugin is written for. Missing
means 1. A value the editor does not understand (`"2.0"`, `true`) is a manifest warning and
reads as 1; a major newer than the editor knows (3 in 0.11.0) is refused.

## Moving a plugin to `"api": 2`

1. Run it on editor 0.11.0 and use every feature once; open *Plugins: Show API Warnings*: each
   row names the call site, the replacement and the section of this page. Code that never ran
   is not listed: run your tests too (below), and read the sections of this page once.
2. Change every listed use to the new spelling (sections P1 … F2 below).
3. Make your tests fail on a retired spelling: in pytest,
   `filterwarnings = ["error::untitled3000.api.PluginApiDeprecationWarning"]`; the editor
   itself: `U3K_PLUGIN_API_DEPRECATIONS=error`.
4. Add `"api": 2` to `plugin.json` and `"min_editor_version": "0.11.0"` (the new spellings do
   not exist before it). From now on a retired spelling is an error in your plugin even on
   0.11.0.

To keep supporting editors older than 0.11.0 instead, leave `"api"` out and pick the spelling
at run time: `hasattr(api, "PluginApiDeprecationWarning")` is true from 0.11.0 on.

```python
from untitled3000 import api

NEW_API = hasattr(api, "PluginApiDeprecationWarning")

def open_at(window, path, fn):
    if NEW_API:
        window.open_file(path).then(fn)
    else:
        window.open_file(path, then=fn)
```

## Seeing the warnings

A deprecated use is reported once per call site, in the Plugins log (`Plugins: Show Log`) and
the editor's log file. *Plugins: Show API Warnings* lists them per plugin (double-click a call
site to open it), and *Plugins: Manage Installed Plugins* notes a plugin that has some.
Ordinary users see nothing else. Reloading or removing a plugin forgets its warnings. Set `U3K_PLUGIN_API_DEPRECATIONS=error` (or `"api": 2` in the manifest)
and every use raises `api.PluginApiDeprecationWarning` at the call site instead.

Without an editor (a plugin's own unit tests on fakes, scripts) the warning is a Python
`warnings` warning, which Python hides by default: it shows under pytest, or with
`python -W default`. Make it fail with
`filterwarnings = ["error::untitled3000.api.PluginApiDeprecationWarning"]`.

The runtime only sees code that runs. When a plugin is activated or reloaded the editor also
reads its source (`core/plugin_api_lint.py`, nothing is run) and lists the retired keyword and
attribute spellings it finds in a separate section of *Plugins: Show API Warnings*. It follows
names, not values, so it may miss aliased uses; the manager's count covers runtime hits only.
A plugin repository runs the same check with
`python -m untitled3000.core.plugin_api_lint <plugin folder>` (exit 1 when something is found).

Every row of the table is reported in 1.11.0.

<a id="p1-open-file"></a>
## P1: `open_file` returns a result

`window.open_file(path, then=fn)` becomes `window.open_file(path).then(fn)`: `open_file`
returns a `Pending[View]`. Unlike `then=`, it tells you when the file did not open:

```python
window.open_file(path, line=10).then(
    lambda view: view.set_state(...),
    on_error=lambda exc: log.warning("not opened: %s", exc),
)
```

`exc` is `FileNotFoundError` (not found), `PermissionError` or another `OSError`,
`ValueError` (a binary file), `IsADirectoryError` (a folder; it opens as the project, as
before) or `RuntimeError` (the window was closed). The callback runs soon after the call, never
inside it, and never after your plugin stopped. A closed window used to make `open_file` itself
raise `RuntimeError`; now the `Pending` fails with it. In 1.11 `then=` keeps its timing and
warns.
`WebDialog` is a `Pending` the same way: `dialog.then(fn, on_error=None)`.

<a id="n1-syntaxes"></a>
## N1: `on_will_save(languages=)` becomes `syntaxes=`

Every other selector says `syntaxes=`; `ctx.on_will_save(fn, syntaxes=["python"])` is the same
thing as `languages=["python"]`. Giving both is a `TypeError`. To run on editors before 0.11.0
too, try `syntaxes=` and fall back to `languages=` on `TypeError`.

<a id="d1-shared-lists"></a>
## D1: shared lists become tuples

`TabGroup.views` and `StoppedEvent.frames` cannot be changed in place. In 1.11 they are lists
that report when you change them (`append`, `sort`, item assignment, `+=` …); in 2.0.0 they are
tuples. Build a new list instead: `views = [*group.views, view]`. Every plugin gets its own
`StoppedEvent`, so a change never reached the others (it used to).

<a id="f1-f3-internals"></a>
## F1, F3: only the API's own names

The plugin context and every other object the API hands out have the names of
`untitled3000.api` and nothing else. In 1.11.0 each of them is a facade: a name of the editor's
object that is not in the API (`ctx.host`, `ctx.record`, `tree_view.rt`, `pending.set_result`,
`session.fire_stopped` ...) still works and is reported once per call site; in 2.0.0 it is an
`AttributeError`. Nothing to change when you use only the documented names. If you used an
internal, ask for an API for it. Names with a leading underscore are not API: 1.11.0 reports them
too (when the editor's object has one), 2.0.0 raises `AttributeError`. Setting your own attribute
on one of these objects (`ctx.mine = 1`) is reported as well; keep your state elsewhere.

<a id="f2-view-window"></a>
## F2: no `view.editor`, no `window.frame`

The Scintilla widget and the main frame behind a view / a window are the editor's own. Reading
`view.editor` or `window.frame` is reported in 1.11.0 and gone in 2.0.0; there is no replacement
(the API has `View.substr`, `Window.quick_panel`, ... for what plugins need).

## What cannot be reported

Some changes have no hook to warn from. They are listed here so you can check by hand.

- **Names with a leading underscore** on views and windows (`view._ed`): views are not wrapped
  (it would slow down every keystroke), so 1.11.0 cannot see these. They are not API and may
  break in any release. On the other objects (the context, tree views, debug sessions …) they
  are reported like other internals.
- **Checks against the editor's own classes** (`type(ctx).__name__ == "PluginRuntime"`,
  `isinstance(group.views, list)`): the context and the other objects are facades in 1.11.0,
  and the lists become tuples in 2.0.0, so such checks give other answers. Check against the API
  types instead: `isinstance(x, api.View)` keeps working.
- **Lists that become tuples, beyond changing them**: `group.views + [x]` is reported, but
  `group.views == [a, b]` cannot be (it would warn on every honest comparison); it is false once
  `views` is a tuple. Compare with `list(group.views) == [a, b]`.
- **When a `then` callback runs**: `open_file(...).then(fn)` and `dialog.then(fn)` run `fn` soon
  after the call, never inside it. Code that relied on `fn` having run when `then` returns has
  to move into `fn`.
- **Test fakes that subclass the API's classes**: an abstract method added in 2.0.0 makes a fake
  that lacks it fail at creation with a `TypeError` (loudly, not silently). Add the method to the
  fake when you move to `"api": 2`.
- **Code that never runs** in your session: read the sections above once, or let your tests run
  it.
