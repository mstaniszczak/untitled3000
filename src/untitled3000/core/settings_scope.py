"""Setting scopes: which settings a project's ``.untitled/project.json`` may set.

Most settings change how the editor looks or behaves and any layer may set them. Settings
that name a **program** to run, its **command line** or **arguments**, its **environment**
or an **interpreter** have the scope ``"machine"``: they belong to this computer, and from
the project layer they apply only when the folder is *trusted* (:mod:`untitled3000.core.trust`).
Otherwise opening a folder someone else made could start a program that folder names. The
one exception to "names a program" is ``review.default_critical_paths``: it lowers a safety
signal when emptied, so a folder that is not trusted must not set it either.

:data:`MACHINE_SCOPE` is the declarative list (dotted keys, ``*`` = any one key segment). A
pattern covers its whole subtree: ``terminal.profiles`` holds back every profile a project
defines. :func:`split_layer` takes a layer apart into what applies and what is held back;
``SettingsLoader`` uses it for the project layer of an untrusted folder, and the Settings
Problems pane reports the held-back keys (``core.settings_check``).

:data:`NOT_MACHINE` lists the settings whose names look like they name a program (``*_path``,
``*command*``, ``*args``, ``env``, ``*_dir`` …) but do not start one, with the reason; a test
fails when a new setting of that shape is in neither list, so every new one gets a decision.

:data:`RETIRED_MACHINE` are machine keys the editor no longer has (their feature moved into a
language pack, which reads them as aliases of its own keys): they stay machine scope, so an
untrusted project cannot set them through the old name either.

**Plugins** declare their own machine settings (``"scope": "machine"`` in ``plugin.json``
``contributes.settings``, API 1.4.0). The plugin host registers them with
:func:`set_plugin_machine_keys` (``<plugin>.<key>``, replacing that plugin's earlier list;
an empty list removes it) and every function here consults the registry, so such a key is
held back exactly like a core one.

Pure functions, no wx, no I/O.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from typing import Any, Literal

type Scope = Literal["machine", "project"]

#: Retired editor machine keys (0.10.0: C / C++ moved to the ``cpp`` pack, which reads them
#: as aliases): still held back in an untrusted project.
RETIRED_MACHINE: tuple[str, ...] = (
    "debug.lldb_dap_path",  # lldb-dap debug adapter
    "debug.lldb_python_dir",  # folder lldb loads python3XY.dll from
    "debug.gdb_path",  # gdb
    "lsp.clangd.path",  # clangd
    "lsp.clangd.args",  # clangd's arguments
    "lsp.clangd.query_driver",  # compilers clangd may run
)

#: Settings a project may set only when the folder is trusted (see the module docs).
MACHINE_SCOPE: tuple[str, ...] = (
    "search.rg_path",  # ripgrep, run to list and search the project's files
    "git.path",  # git, run on every repository of the project
    "git.trust_wsl_repositories",  # switches git's own ownership check off
    "forge.gh_path",  # GitHub CLI
    "forge.glab_path",  # GitLab CLI
    "docker.docker_path",  # docker
    "plugins.uv_path",  # uv, creates plugin environments
    "lsp.servers.*.command",  # a language server's command line
    "lsp.servers.*.env",  # its environment
    "lsp.servers.*.settings.python.pythonPath",  # basedpyright runs this interpreter
    "format.formatters.*.command",  # a formatter's command line (API 1.8.0)
    "format.formatters.*.env",  # its environment
    "format.formatters.*.trusted_only",  # whether it runs for untrusted folders
    "format.formatters.*.enabled",  # a project must not switch a formatter on …
    "format.formatters.*.on_save",  # … or make it run on every save
    "format.formatters.*.languages",  # … or point it at other files
    "format.formatters.*.mode",  # how the text reaches it (a temp copy is a file it writes)
    "format.formatters.*.cwd",  # the folder it runs in
    "micropython.mip_index",  # where packages are downloaded from (https only)
    "micropython.unix_runner",  # picks docker or a program that runs the project's tests
    "micropython.unix_image",  # the image docker runs (and downloads on a click)
    "micropython.unix_command",  # a program run on every test run
    "micropython.test_timeout_s",  # the limit on a test run: a project must not lift it
    "micropython.mount_writable",  # lets the board change files on this computer
    "terminal.profiles",  # what a terminal runs: program, arguments, environment, folder
    "terminal.confirm_multiline_paste",  # a folder must not switch this safety question off
    "claude.config_dir",  # Claude Code's configuration (its hooks run programs)
    "review.coverage_file",  # a path the editor reads: an untrusted folder must not name one
    "review.coverage_command",  # pytest's arguments, run in the project's Python
    "review.coverage_test_command",  # the program the tests run, in the project's Python
    "review.default_critical_paths",  # not a program: a safety net a folder must not empty
    *RETIRED_MACHINE,
)

#: Settings whose names look like a program setting but are not, and why (see module docs).
NOT_MACHINE: dict[str, str] = {
    "import.source_data_dir": "a folder the Sublime Text import reads; nothing runs",
    "import.source_install_dir": "a folder the Sublime Text import reads; nothing runs",
    "lsp.servers.*.initialization_options": "data for the server, not a command",
    "micropython.sync_root": "a project folder copied to the board",
    "micropython.device_root": "a folder on the board",
    "docker.test_command": "runs inside the project's container, on a click",
    "terminal.claude.env_via": "how variables reach claude, not the variables",
    "terminal.default_profile": "picks one of the profiles; the profiles are machine scope",
    "terminal.claude_profile": "picks one of the profiles; the profiles are machine scope",
    "docker.terminal_profile": "picks one of the profiles; the profiles are machine scope",
}

#: Top-level keys of project.json (outside "settings") that name a program or an
#: interpreter: used only when the folder is trusted. ``claude`` is project config whose
#: ``config_dir`` is the only key read.
MACHINE_PROJECT_KEYS: tuple[str, ...] = ("python", "claude.config_dir")


def _matches(pattern: Sequence[str], path: Sequence[str]) -> bool:
    """``pattern`` is ``path`` or a prefix of it (``*`` = any one segment)."""
    if len(path) < len(pattern):
        return False
    return all(p == "*" or p == k for p, k in zip(pattern, path, strict=False))


_CORE_PATTERNS: tuple[tuple[str, ...], ...] = tuple(tuple(p.split(".")) for p in MACHINE_SCOPE)
_PLUGIN_KEYS: dict[str, tuple[tuple[str, ...], ...]] = {}  # plugin name → its machine keys
_PATTERNS: tuple[tuple[str, ...], ...] = _CORE_PATTERNS  # core + plugins (replaced whole)


def set_plugin_machine_keys(plugin: str, keys: Iterable[str]) -> bool:
    """Declare ``keys`` (dotted, with the plugin's namespace: ``myplugin.program``) as the
    machine settings of ``plugin``, replacing what it declared before; no keys forget the
    plugin. True when the registry changed."""
    global _PATTERNS
    new = tuple(sorted({tuple(k.split(".")) for k in keys}))
    if new == _PLUGIN_KEYS.get(plugin, ()):
        return False
    if new:
        _PLUGIN_KEYS[plugin] = new
    else:
        _PLUGIN_KEYS.pop(plugin, None)
    plugin_patterns = tuple(p for ps in _PLUGIN_KEYS.values() for p in ps)
    _PATTERNS = _CORE_PATTERNS + plugin_patterns
    return True


def plugin_machine_keys() -> dict[str, tuple[str, ...]]:
    """The registered plugin machine settings: plugin name → dotted keys (sorted)."""
    return {n: tuple(".".join(p) for p in ps) for n, ps in sorted(_PLUGIN_KEYS.items())}


def scope_of(key: str | Sequence[str]) -> Scope:
    """``"machine"`` when ``key`` (dotted, or its segments) is a machine setting or lies
    inside one (``terminal.profiles.x.command``), else ``"project"``."""
    parts = key.split(".") if isinstance(key, str) else tuple(key)
    return "machine" if any(_matches(p, parts) for p in _PATTERNS) else "project"


def is_machine_key(key: str | Sequence[str]) -> bool:
    return scope_of(key) == "machine"


def touches_machine(key: str | Sequence[str]) -> bool:
    """``key`` is a machine setting, lies inside one or holds one below it
    (``lsp.servers`` holds ``lsp.servers.*.command``): an untrusted project's value of it is
    held back, at least in part."""
    parts = key.split(".") if isinstance(key, str) else tuple(key)
    return is_machine_key(parts) or _may_contain_machine(parts)


def split_tree(
    tree: dict[str, Any], prefix: tuple[str, ...] = ()
) -> tuple[dict[str, Any], list[str]]:
    """``(kept, held_back)``: a copy of the nested settings ``tree`` without its machine
    settings, and their dotted keys (sorted; an object at a machine key is one entry)."""
    kept: dict[str, Any] = {}
    held: list[str] = []
    for k, v in tree.items():
        path = (*prefix, k)
        if is_machine_key(path):
            held.append(".".join(path))
            continue
        if isinstance(v, dict) and _may_contain_machine(path):
            sub, sub_held = split_tree(v, path)
            held += sub_held
            if sub or not v:
                kept[k] = sub
            continue
        kept[k] = v
    return kept, sorted(held)


def _may_contain_machine(path: Sequence[str]) -> bool:
    """Some machine pattern lies below ``path`` (worth walking into)."""
    return any(len(p) > len(path) and _matches(p[: len(path)], path) for p in _PATTERNS)


def held_back_keys(trees: Iterable[dict[str, Any]]) -> list[str]:
    """The machine settings in ``trees`` (dotted, sorted, without duplicates)."""
    out: set[str] = set()
    for t in trees:
        out.update(split_tree(t)[1])
    return sorted(out)


def machine_project_keys(raw: Any) -> list[str]:
    """The top-level project.json keys of :data:`MACHINE_PROJECT_KEYS` that ``raw`` (the
    parsed file) sets to something usable."""
    if not isinstance(raw, dict):
        return []
    out: list[str] = []
    py = raw.get("python")
    if (isinstance(py, str) and py.strip()) or (isinstance(py, dict) and py.get("interpreter")):
        out.append("python")
    claude = raw.get("claude")
    if isinstance(claude, dict):
        cd = claude.get("config_dir")
        if isinstance(cd, str) and cd.strip():
            out.append("claude.config_dir")
    return out
