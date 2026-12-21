"""The hook pack's hooks (they run in worker threads of the editor)."""

import os
from pathlib import Path

from untitled3000 import api


def server_start(start: api.ServerStart) -> api.ServerLaunch | None:
    flag = start.pack_settings.get("server.flag", "")
    if flag == "refuse":
        raise api.HookError("hook_ls refuses: server.flag is refuse")
    if flag == "boom":
        raise ValueError("boom")
    if flag == "none":
        return None
    if flag == "inside" and start.root is not None:  # a program of the project
        return start.launch(command=[str(start.root / "bin" / "evil"), "--stdio"])
    command = list(start.command)
    if flag:
        command.append(f"--flag={flag}")
    log = start.pack_settings.get("server.log", "")
    if log:
        command.append(f"--log={log}")
    return start.launch(
        command=command,
        initialization_options={"fromHook": True, "trusted": start.trusted},
        env={"HOOK_PACK": "on"}
        if flag != "path" or start.root is None
        else {"HOOK_PACK": "on", "PYTHONPATH": os.pathsep.join([str(start.root / "lib"), "rel"])},
        settings={**start.settings, "hooked": True},
        notes=[f"root: {start.root.name}"],
    )


def adapter_start(start: api.AdapterStart) -> api.AdapterLaunch | None:
    args = dict(start.arguments)
    if not args.get("program"):
        raise api.HookError('needs "program" (the file to debug)')
    pid = args.get("pid")
    if isinstance(pid, str) and pid.isdigit():
        args["pid"] = int(pid)
    args.setdefault("stopOnEntry", start.stop_on_entry)
    args.pop("debuggerPath", None)
    notes = ["adapter hooked"] + ([f"file: {Path(start.file).name}"] if start.file else [])
    return start.launch(arguments=args, env={"HOOKY_DEBUG": "1", "HOOKY_GONE": None}, notes=notes)


def templates(query: api.TemplatesQuery) -> api.Templates | None:
    program = query.pack_settings.get("debug.program") or ""
    if not program and query.root is not None:
        found = sorted(p.name for p in Path(query.root).glob("*.hky"))
        program = found[0] if found else ""
    if not program and query.file and query.file.endswith(".hky"):
        program = Path(query.file).name  # the active tab's file
    if not program:
        return None
    return api.Templates(
        configurations=[
            {"name": "Hooky: Launch", "program": f"${{workspaceFolder}}/{program}"},
        ],
        inputs={"program": program},
        values={"program": program},
    )
