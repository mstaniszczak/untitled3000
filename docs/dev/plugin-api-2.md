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

Status of the rows while 1.11.0 is being built: `on_will_save(languages=)` warns; the
`open_file(then=)` and mutation (D1) rows are pending R10c, and the attribute rows (F1-F3)
pending R10b: they are in the table but nothing reports them yet.

<a id="p1-open-file"></a>
## P1: `open_file` returns a result

`window.open_file(path, then=fn)` becomes `window.open_file(path).then(fn)`.

<a id="n1-syntaxes"></a>
## N1: `on_will_save(languages=)` becomes `syntaxes=`

<a id="d1-shared-lists"></a>
## D1: shared lists become tuples

`TabGroup.views` and `StoppedEvent.frames` cannot be changed in place.

<a id="f1-f3-internals"></a>
## F1, F3: only the API's own names

The plugin context and every other object the API hands out have the names of
`untitled3000.api` and nothing else. In 1.11.0 each of them is a facade: a name of the editor's
object that is not in the API (`ctx.host`, `ctx.record`, `tree_view.rt`, `pending.set_result`,
`session.fire_stopped` ...) still works and is reported once per call site; in 2.0.0 it is an
`AttributeError`. Nothing to change when you use only the documented names. If you used an
internal, ask for an API for it. Names with a leading underscore are not API and may break in any
release.

<a id="f2-view-window"></a>
## F2: no `view.editor`, no `window.frame`

The Scintilla widget and the main frame behind a view / a window are the editor's own. Reading
`view.editor` or `window.frame` is reported in 1.11.0 and gone in 2.0.0; there is no replacement
(the API has `View.substr`, `Window.quick_panel`, ... for what plugins need).
