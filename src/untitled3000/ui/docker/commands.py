"""Docker commands (``docker.*``); they act on ``frame.ext.get("docker")``
(:class:`~untitled3000.ui.docker.controller.DockerController`). Every one checks Docker
first (only then — never at startup) and explains in the Docker pane when it can't run."""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING

from untitled3000.core.commands import CommandContext, CommandSet

if TYPE_CHECKING:
    from untitled3000.core.docker_pane import Action
    from untitled3000.ui.docker.controller import DockerController, ProjectDockerState

COMMANDS = CommandSet(owner="builtin")


def _docker(ctx: CommandContext) -> DockerController:
    return ctx.window.ext.get("docker")


def _has_project(ctx: CommandContext) -> bool:
    return ctx.window.ext.has("docker") and ctx.window.project_root is not None


def _pick_service(
    ctx: CommandContext,
    service: str | None,
    placeholder: str,
    then: Callable[[ProjectDockerState, str], None],
    *,
    direct_when_single: bool = False,
    buildable: bool = False,
) -> None:
    """``then(state, service)`` with the given service or one picked from the project's."""
    d = _docker(ctx)

    def ready(st: ProjectDockerState) -> None:
        names = [r.name for r in st.rows if r.in_config and (r.buildable or not buildable)]
        if service:
            if service not in [r.name for r in st.rows]:
                ctx.window.set_status_message(f"Docker: no service {service!r}")
                return
            then(st, service)
            return
        if not names:
            ctx.window.set_status_message(
                "Docker: no service to build" if buildable else "Docker: no services"
            )
            return
        if direct_when_single and len(names) == 1:
            then(st, names[0])
            return
        from untitled3000.ui.palette import QuickItem

        preferred = st.default_service()
        names.sort(key=lambda n: (n != preferred, n))
        rows = {r.name: r for r in st.rows}
        items = [QuickItem(n, rows[n].state, n) for n in names]
        ctx.window.quick_panel().show(
            items, lambda it: then(st, str(it.payload)), placeholder=placeholder
        )

    d.ensure_ready(ready)


# == the pane ================================================================================
@COMMANDS.command(
    "docker.toggle_pane",
    title="Docker: Toggle Docker Pane",
    is_checked=lambda c: c.window.panes.is_shown("docker"),
)
def toggle_pane(ctx: CommandContext) -> None:
    """Show / hide the Docker pane: the project's docker compose services with their
    containers (state, health, ports), start / stop / restart / rebuild / pull, live logs and
    a shell. Docker is checked only when the pane is shown; while it is visible it follows
    `docker compose events`."""
    _docker(ctx).toggle_pane()


@COMMANDS.command(
    "docker.configure_project", title="Docker: Configure Project…", is_enabled=_has_project
)
def configure_project(ctx: CommandContext) -> None:
    """Open `.untitled/project.json` at its `"docker"` section to set the project's Docker
    options. A missing section is written first — into a new file, or added to the existing
    one with its comments and layout kept (undoable when the file is open) — filled from the
    compose file: the services to choose from (`docker compose config`), a default service,
    the test command, and every other key commented out with what it does: `compose_files`
    (also in another folder or repository), `project_directory`, `env_files`,
    `project_name`, `profiles`. A file with a syntax error is not changed: it opens at the
    error. Saving it applies it at once."""
    from untitled3000.ui.project_settings import open_project_settings

    open_project_settings(ctx.window, docker_section=True, docker=_docker(ctx).docker_prefix())


@COMMANDS.command("docker.refresh", title="Docker: Refresh", is_enabled=_has_project)
def refresh(ctx: CommandContext) -> None:
    """Check Docker again (after starting Docker Desktop, adding a compose file …) and reload
    the services and their containers."""
    d = _docker(ctx)
    d.show_pane(True)
    d.redetect()


# == operations ==============================================================================
def _action_command(action: Action, title: str, doc: str) -> None:
    def one(ctx: CommandContext, service: str | None = None) -> None:
        _pick_service(
            ctx,
            service,
            f"{title} service…",
            lambda _st, s: _docker(ctx).run_action(action, s),
            buildable=action == "rebuild",
        )

    def every(ctx: CommandContext) -> None:
        _docker(ctx).run_action(action, None)

    one.__doc__ = f"{doc} Without a service argument: pick one."
    every.__doc__ = f"{doc} For every service of the project."
    COMMANDS.command(
        f"docker.{action}_service", title=f"Docker: {title} Service…", is_enabled=_has_project
    )(one)
    COMMANDS.command(
        f"docker.{action}_all", title=f"Docker: {title} All Services", is_enabled=_has_project
    )(every)


_action_command(
    "start",
    "Start",
    "Start containers (docker compose up -d: creates missing ones); the output goes to the "
    "Docker pane's Output tab.",
)
_action_command("stop", "Stop", "Stop containers (docker compose stop; they are kept).")
_action_command("restart", "Restart", "Restart containers (docker compose restart).")
_action_command(
    "rebuild",
    "Rebuild",
    "Build the images again and recreate the containers (docker compose up -d --build); "
    "cancel with Docker: Cancel Operation.",
)
_action_command(
    "pull",
    "Pull",
    "Pull newer images (docker compose pull --ignore-buildable: services that are built are "
    "skipped).",
)


@COMMANDS.command(
    "docker.cancel_operation",
    title="Docker: Cancel Operation",
    is_enabled=lambda c: c.window.ext.has("docker") and _docker(c).operation_running(),
)
def cancel_operation(ctx: CommandContext) -> None:
    """Stop the running start / stop / restart / rebuild / pull (its process tree is killed;
    what docker already did stays done)."""
    _docker(ctx).cancel_operation()


# == logs and terminals ======================================================================
@COMMANDS.command("docker.show_logs", title="Docker: Show Logs…", is_enabled=_has_project)
def show_logs(ctx: CommandContext, service: str | None = None) -> None:
    """Live logs of a service in the Docker pane (docker compose logs -f, the last
    docker.log_tail lines first; colours removed, at most docker.max_lines kept)."""
    _pick_service(ctx, service, "Logs of service…", lambda _st, s: _docker(ctx).show_logs(s))


@COMMANDS.command("docker.open_shell", title="Docker: Open Shell…", is_enabled=_has_project)
def open_shell(ctx: CommandContext, service: str | None = None) -> None:
    """A terminal with a shell inside a compose service (bash, else sh), in the current
    file's folder as seen in the container (docker compose exec -w …; run --rm when the
    service is not running). For a project inside WSL docker runs in its distribution."""
    d = _docker(ctx)
    _pick_service(
        ctx,
        service,
        "Open a shell in service…",
        lambda _st, s: d.open_shell(s, folder=d.current_folder()),
        direct_when_single=True,
    )


@COMMANDS.command(
    "docker.run_in_service", title="Docker: Run Command in Service…", is_enabled=_has_project
)
def run_in_service(
    ctx: CommandContext, service: str | None = None, command: str | list[str] | None = None
) -> None:
    """Run a command (e.g. pytest, python manage.py migrate) inside a compose service in a
    new terminal tab that stays open after it ends; it runs in the current file's folder as
    seen in the container."""
    d = _docker(ctx)
    w = ctx.window

    def run(st: ProjectDockerState, svc: str, text: str | list[str]) -> None:
        try:
            from untitled3000.core.docker_pane import parse_command

            args = list(text) if isinstance(text, list) else parse_command(text)
        except ValueError as e:
            w.set_status_message(f"Docker: {e}")
            return
        d.remember_command(st, args)
        d.run_command(svc, args, folder=d.current_folder())

    def ask(st: ProjectDockerState, svc: str) -> None:
        if command:
            run(st, svc, command)
            return
        from untitled3000.core.fuzzy import Match
        from untitled3000.ui.palette import QuickItem

        history = d.history(st)

        def items(raw: str) -> list[tuple[QuickItem, Match | None]]:
            typed = raw.strip()
            out: list[tuple[QuickItem, Match | None]] = []
            if typed:
                out.append((QuickItem(f"Run: {typed}", svc, typed), None))
            for h in history:
                if h != typed and (not typed or typed.lower() in h.lower()):
                    out.append((QuickItem(h, "recent", h), None))
            return out

        w.quick_panel().show(
            [],
            lambda it: run(st, svc, str(it.payload)),
            placeholder=f"Command to run in {svc} (e.g. pytest -q)…",
            filter_fn=items,
        )

    _pick_service(ctx, service, "Run a command in service…", ask, direct_when_single=True)


@COMMANDS.command(
    "docker.run_tests", title="Docker: Run Tests in Container", is_enabled=_has_project
)
def run_tests(ctx: CommandContext) -> None:
    """Run the project's tests inside its default service in a new terminal tab: the
    project.json "docker": {"test_command": …} (else the setting docker.test_command,
    pytest) in the project's folder inside the container, in the service "docker":
    {"service": …} (else the only / first running service)."""
    d = _docker(ctx)
    w = ctx.window

    def go(st: ProjectDockerState) -> None:
        from untitled3000.core.docker_pane import parse_command

        service = st.default_service()
        if service is None:
            w.set_status_message("Docker: the compose file has no services")
            return
        text = st.config.test_command or str(d.setting("test_command", "pytest") or "pytest")
        try:
            args = parse_command(text)
        except ValueError as e:
            w.set_status_message(f"Docker: test command: {e}")
            return
        d.run_command(service, args, folder=st.root)

    d.ensure_ready(go)
