# Plugin API 2.0: migration guide (skeleton)

Editor 0.11.0 (Plugin API **1.11.0**) adds the new spellings and warns about the old ones;
nothing breaks. Editor 0.12.0 (API **2.0.0**) removes them: a plugin that declares `"api": 2`
in `plugin.json` is strict, the others run in compatibility mode (the old spellings still work,
with warnings) until 0.13.0. The table of retired names is `src/untitled3000/api/_deprecation.py`
(one row per name; each row's `guide` is an anchor on this page). This page is a skeleton: the
before / after code for every row is filled in with the 0.11.0 docs.

## Seeing the warnings

A deprecated use is reported once per call site, in the Plugins log (`Plugins: Show Log`) and
the editor's log file. Set `U3K_PLUGIN_API_DEPRECATIONS=error` (or `"api": 2` in the manifest)
and every use raises `api.PluginApiDeprecationWarning` at the call site instead.

Without an editor (a plugin's own unit tests on fakes, scripts) the warning is a Python
`warnings` warning, which Python hides by default: it shows under pytest, or with
`python -W default`. Make it fail with
`filterwarnings = ["error::untitled3000.api.PluginApiDeprecationWarning"]`.

The runtime only sees code that runs. When a plugin is installed or reloaded the editor also
reads its source (`core/plugin_api_lint.py`, nothing is run) and lists the retired keyword and
attribute spellings it finds in a separate section of *Plugins: Show API Warnings*. It follows
names, not values, so it may miss aliased uses. A plugin repository runs the same check with
`python -m untitled3000.core.plugin_api_lint <plugin folder>` (exit 1 when something is found).

Status of the rows while 1.11.0 is being built: `open_file(then=)`, `on_will_save(languages=)`
and the mutation rows (D1) warn; the attribute rows (F1-F3) are pending R10b: they are in the
table but nothing reports them yet.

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
inside it, and never after your plugin stopped. (A closed window used to raise `RuntimeError` from `open_file` itself; now the
Pending fails with it.) In 1.11 `then=` keeps its timing and warns.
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
