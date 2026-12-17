"""Tiny OS-specific helpers behind portable functions.

The only package allowed to call OS APIs directly (ctypes/win32). Everything here must have a
sensible fallback on other platforms.
"""

from __future__ import annotations

import contextlib
import os
import stat
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Literal, Protocol

IS_WINDOWS = sys.platform == "win32"
IS_MACOS = sys.platform == "darwin"
IS_LINUX = sys.platform.startswith("linux")

type DriveType = Literal["local", "remote", "removable", "unknown"]


#: Named mutex a running editor holds on Windows; the installer's ``AppMutex`` checks it so
#: an update never replaces files under a running editor. Never change it (installers
#: already released look for this name).
APP_MUTEX = "Untitled3000.Running"

_running_marker: object = None


def announce_running() -> None:
    """Mark this process as a running editor (Windows: hold :data:`APP_MUTEX`); no-op
    elsewhere. Safe to call more than once."""
    global _running_marker
    if IS_WINDOWS and _running_marker is None:
        from untitled3000.platform import windows

        try:
            _running_marker = windows.create_mutex(APP_MUTEX)
        except OSError:
            _running_marker = None


def restore_child_environment() -> None:
    """Undo what a PyInstaller build on Linux does to the environment: its bootloader points
    ``LD_LIBRARY_PATH`` at the bundled libraries (saving the original in
    ``LD_LIBRARY_PATH_ORIG``). Our own process keeps them — the dynamic loader read the
    variable at startup — but programs we start (git, language servers, the browser,
    WebKit's helper processes) must get the user's environment, not our libraries.
    No-op elsewhere and when run from source."""
    if not IS_LINUX or not getattr(sys, "frozen", False):
        return
    original = os.environ.pop("LD_LIBRARY_PATH_ORIG", None)
    if original:
        os.environ["LD_LIBRARY_PATH"] = original
    else:
        os.environ.pop("LD_LIBRARY_PATH", None)


#: Environment variables the editor added for itself (:func:`leave_start_directory`); a
#: terminal the user works in gets the environment without them (:func:`user_environment`).
ADDED_ENV: set[str] = set()
NO_CWD_LOOKUP = "NoDefaultCurrentDirectoryInExePath"


def leave_start_directory(target: str | os.PathLike[str] | None = None) -> None:
    """Windows: never run a program found in the folder the editor was started in.

    ``CreateProcess`` (for a bare program name), ``cmd.exe`` and Python's ``shutil.which``
    look in the current directory before ``PATH``; started inside a folder (``untitled3000
    .``), a ``git.exe`` or ``rg.exe`` shipped by that folder would run. This sets
    ``NoDefaultCurrentDirectoryInExePath`` (honoured by all three; children inherit it —
    terminals do not, :func:`user_environment`) and changes the current directory to
    ``target`` (default: the user's home folder). Call it after relative command-line
    paths were made absolute. No-op elsewhere (POSIX never searches the current directory
    unless ``PATH`` says so)."""
    if not IS_WINDOWS:
        return
    if NO_CWD_LOOKUP not in os.environ:
        os.environ[NO_CWD_LOOKUP] = "1"
        ADDED_ENV.add(NO_CWD_LOOKUP)
    folder = os.fspath(target) if target is not None else os.path.expanduser("~")
    with contextlib.suppress(OSError):
        os.chdir(folder)


def user_environment() -> dict[str, str]:
    """The editor's environment without the variables it added for itself — for programs
    the user works in (terminals)."""
    return {k: v for k, v in os.environ.items() if k not in ADDED_ENV}


# Where user tools live on macOS / Linux (uv tool / pipx, Homebrew, cargo, ~/bin). An app
# started from Finder / the Dock (or a desktop launcher) gets a minimal PATH
# (/usr/bin:/bin:/usr/sbin:/sbin on macOS), not the terminal's — language servers, gh / glab,
# clangd … installed there would not be found.
TOOL_DIRS = (
    "~/.local/bin",
    "/opt/homebrew/bin",
    "/opt/homebrew/sbin",
    "/usr/local/bin",
    "~/.cargo/bin",
    "~/bin",
)


_inherited_path: str | None = None


def inherited_path() -> str:
    """``PATH`` as this process got it, before :func:`extend_tool_path` appended anything (the
    current one if that never ran)."""
    return os.environ.get("PATH", "") if _inherited_path is None else _inherited_path


def extend_tool_path(
    dirs: tuple[str, ...] = TOOL_DIRS, env: dict[str, str] | os._Environ[str] | None = None
) -> list[str]:
    """Append the existing :data:`TOOL_DIRS` missing from ``PATH`` (after the user's own
    entries, so their order wins); returns what was added. No-op on Windows."""
    global _inherited_path
    if env is None and _inherited_path is None:
        _inherited_path = os.environ.get("PATH", "")
    if IS_WINDOWS:
        return []
    env = os.environ if env is None else env
    current = [p for p in env.get("PATH", "").split(os.pathsep) if p]
    known = {os.path.realpath(p) for p in current}
    added: list[str] = []
    for d in dirs:
        full = os.path.expanduser(d)
        if os.path.isdir(full) and os.path.realpath(full) not in known:
            added.append(full)
            known.add(os.path.realpath(full))
    if added:
        env["PATH"] = os.pathsep.join([*current, *added])
    return added


def set_native_dark_mode(dark: bool) -> int:
    """Switch the existing native windows of the GUI thread (scroll bars, trees, lists,
    buttons, fields, title bars, popup menus) to dark or light at once — a live theme
    change. Windows only (:mod:`untitled3000.platform.windark`): returns the number of
    windows themed, 0 elsewhere (macOS / GTK switch through ``wx.App.SetAppearance``) or
    on failure. Call on the GUI thread."""
    if not IS_WINDOWS:
        return 0
    from untitled3000.platform import windark

    try:
        return windark.apply(dark)
    except OSError:
        return 0


class FolderPickerUnavailable(RuntimeError):
    """No native folder picker here (other OS, COM failure) — use the toolkit's dialog."""


def pick_folder(
    parent_hwnd: int | None,
    title: str = "Open Folder",
    initial: str | os.PathLike[str] | None = None,
) -> Path | None:
    r"""Native "select folder" dialog, modal over ``parent_hwnd``; ``None`` on cancel.

    Windows: the ``IFileOpenDialog`` folder picker (:mod:`untitled3000.platform.winfolder`),
    whose navigation pane includes **Linux** (WSL, ``\\wsl.localhost\<distro>``) — unlike
    ``wx.DirDialog``. Raises :class:`FolderPickerUnavailable` on other OSes or when the dialog
    cannot be created; callers fall back to their toolkit's directory dialog.
    """
    if not IS_WINDOWS:
        raise FolderPickerUnavailable("no native folder picker on this platform")
    from untitled3000.platform import winfolder

    try:
        chosen = winfolder.pick_folder(parent_hwnd, title, initial)
    except OSError as e:
        raise FolderPickerUnavailable(str(e)) from e
    return Path(chosen) if chosen else None


def right_alt_down() -> bool:
    """True while the right Alt key is held — on Windows that means AltGr (reported as Ctrl+Alt)."""
    if IS_WINDOWS:
        from untitled3000.platform import windows

        return windows.right_alt_down()
    return False


def prefers_reduced_motion() -> bool | None:
    """Did the user ask the OS for less motion? True / False on Windows (*Animation effects*
    in the accessibility settings); None = unknown. macOS (``NSWorkspace
    accessibilityDisplayShouldReduceMotion``) and Linux (the desktop's ``enable-animations``
    setting) are not queried yet, so callers treat None as "no preference"."""
    if IS_WINDOWS:
        from untitled3000.platform import windows

        animations = windows.client_area_animation()
        return None if animations is None else not animations
    return None


def drive_type(path: str) -> DriveType:
    r"""Kind of storage behind ``path`` (on Windows a drive root like ``C:\`` works best).

    Windows: ``GetDriveTypeW`` — fixed disks and RAM disks are ``local``, mapped network drives
    and UNC shares ``remote``, USB sticks / optical drives ``removable``. Linux / macOS: the
    mount table (:mod:`untitled3000.platform.posixfs`) — network file systems (NFS, SMB,
    sshfs, WSL's ``/mnt/c``) are ``remote``, everything else ``local``. Never touches the
    file system behind ``path``; ``unknown`` when the answer cannot be found.
    """
    if not IS_WINDOWS:
        from untitled3000.platform import posixfs

        return posixfs.mount_kind(path) or "unknown"
    from untitled3000.platform import windows

    try:
        t = windows.get_drive_type(path)
    except OSError, ValueError:
        return "unknown"
    if t in (windows.DRIVE_FIXED, windows.DRIVE_RAMDISK):
        return "local"
    if t == windows.DRIVE_REMOTE:
        return "remote"
    if t in (windows.DRIVE_REMOVABLE, windows.DRIVE_CDROM):
        return "removable"
    return "unknown"


def removable_roots() -> list[str]:
    r"""Roots of the mounted volumes a USB bootloader drive (a Pico in BOOTSEL mode) can
    appear as, read fresh (no cache: the drive was mounted a moment ago).

    Windows: the local and removable drive letters (not network drives, not optical).
    Linux: mount points of FAT / exFAT file systems; macOS: the same, from ``getmntinfo``.
    Only lists the roots (drive letters / mount points): it never reads the volumes, so it
    does not block on them; the caller then reads ``INFO_UF2.TXT`` from each root.
    """
    if IS_WINDOWS:
        from untitled3000.platform import windows

        keep = (windows.DRIVE_REMOVABLE, windows.DRIVE_FIXED)
        return [r for r in windows.logical_drive_roots() if windows.get_drive_type(r) in keep]
    from untitled3000.platform import posixfs

    try:
        mounts = posixfs.read_mac_mounts() if IS_MACOS else posixfs.read_linux_mounts()
    except OSError, ValueError:
        return []
    fat = {"vfat", "msdos", "exfat", "fat", "fat32", "fuseblk"}
    return [point for point, fstype in mounts if fstype.lower() in fat]


def reveal_command(path: str | os.PathLike[str]) -> list[str] | str | None:
    r"""Command that shows ``path`` selected in the system file manager (for
    ``subprocess.Popen``), or ``None`` where there is no such command (Linux: callers open
    the parent folder instead).

    Windows: the command *line* ``explorer.exe /select,"<path>"`` — a string, because
    Explorer splits its arguments at commas: an unquoted ``C:\a,b\x.txt`` selected the
    wrong item, and an argument list would quote the path only when it has a space (a
    Windows path never contains ``"``). macOS: ``open -R <path>`` (Finder).
    """
    p = os.fspath(path)
    if IS_WINDOWS:
        # an absolute path: CreateProcess would look for a bare name in the current folder
        windir = os.environ.get("SYSTEMROOT") or r"C:\Windows"
        explorer = subprocess.list2cmdline([os.path.join(windir, "explorer.exe")])
        return f'{explorer} /select,"{p}"'
    if IS_MACOS:
        return ["open", "-R", p]
    return None


def open_in_file_manager(path: str | os.PathLike[str]) -> bool:
    """Open a folder in the system file manager where the OS has a direct call for it
    (Windows: ``os.startfile``). Returns ``False`` elsewhere; callers then use the toolkit's
    default-application opener."""
    if not IS_WINDOWS:
        return False
    os.startfile(path)  # type: ignore[attr-defined]
    return True


def default_apps_registered(exe: str | os.PathLike[str]) -> bool:
    """Windows knows ``exe`` as an app for text files (Setup's *associations* task); False
    elsewhere and for a copy Setup did not register (portable, from source)."""
    if not IS_WINDOWS:
        return False
    from untitled3000.platform import winassoc

    return winassoc.is_registered(os.fspath(exe))


def windows_build() -> int:
    """The Windows build number (22621 = Windows 11 22H2); 0 elsewhere."""
    return int(sys.getwindowsversion().build) if IS_WINDOWS else 0  # type: ignore[attr-defined]


def open_default_apps_settings(uri: str) -> None:
    """Open the ``ms-settings:`` page ``uri`` (Windows only; a no-op elsewhere)."""
    if not IS_WINDOWS:
        return
    from untitled3000.platform import winassoc

    winassoc.open_settings(uri)


def pid_alive(pid: int) -> bool:
    """Whether a process with ``pid`` runs on this machine (stale lock files of a crashed
    editor). Windows: ``OpenProcess``; elsewhere ``kill(pid, 0)`` — never sends a signal.
    A process we may not inspect counts as running; ``pid <= 0`` never does."""
    if pid <= 0:
        return False
    if IS_WINDOWS:
        from untitled3000.platform import windows

        return windows.process_alive(pid)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def redirection_guard() -> bool:
    """Windows: this process cannot follow junctions / symbolic links made by an
    unprivileged user (RedirectionGuard, inherited from whoever started us — e.g. an Inno
    Setup 6.7+ installer's "Launch" checkbox) and neither can anything it starts: uv's
    Pythons (``cpython-3.x-…`` links), Scoop's ``current`` folders, pnpm stores …
    ``False`` elsewhere and when it cannot be asked."""
    if not IS_WINDOWS:
        return False
    from untitled3000.platform import windows

    try:
        return windows.redirection_guard_enforced()
    except OSError, AttributeError:
        return False


class UserPath:
    r"""The user ``PATH`` new terminals get on Windows: the ``Path`` value of
    ``HKCU\Environment`` (``core.shell_command.UserPath``). Writing it broadcasts
    ``WM_SETTINGCHANGE`` so Explorer — and what it starts from then on — sees the change.
    Blocking (registry, a broadcast of up to a few seconds): call it off the GUI thread."""

    def read(self) -> str:
        from untitled3000.platform import winenv

        return winenv.read_user_path()

    def write(self, value: str) -> None:
        from untitled3000.platform import winenv

        winenv.write_user_path(value)
        winenv.broadcast_environment_change()

    @staticmethod
    def expand(value: str) -> str:
        r"""``%USERPROFILE%\…`` → the path, as Windows expands ``REG_EXPAND_SZ`` entries."""
        return os.path.expandvars(value)


def user_path() -> UserPath | None:
    """The user ``PATH`` store on Windows; None elsewhere (Linux / macOS: the shell's start-up
    files decide, the editor does not edit them)."""
    return UserPath() if IS_WINDOWS else None


#: IsReparseTagNameSurrogate: the reparse point stands for another named entity (a junction, a
#: symbolic link, a WSL symbolic link) — unlike e.g. a OneDrive placeholder, which is the file
_NAME_SURROGATE = 0x20000000


def is_redirected(path: str | os.PathLike[str]) -> bool:
    """``path`` leads somewhere else: a symbolic link, or on Windows a junction / another
    name-surrogate reparse point (``os.path.islink`` does not see junctions). One ``lstat``,
    never followed. False when ``path`` does not exist; True when it cannot be examined
    (callers then leave it alone)."""
    try:
        st = os.lstat(path)
    except FileNotFoundError, NotADirectoryError:
        return False
    except OSError, ValueError:
        return True
    if stat.S_ISLNK(st.st_mode):
        return True
    if IS_WINDOWS and getattr(st, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        return bool(getattr(st, "st_reparse_tag", 0) & _NAME_SURROGATE)
    return False


def make_directory_link(target: str | os.PathLike[str], link: str | os.PathLike[str]) -> None:
    """``link`` → directory ``target``: a junction on Windows (no privilege needed), a
    symbolic link elsewhere. Raises ``OSError``."""
    if IS_WINDOWS:
        import _winapi

        _winapi.CreateJunction(os.fspath(target), os.fspath(link))  # pyright: ignore[reportAttributeAccessIssue]
    else:
        os.symlink(target, link, target_is_directory=True)


# -- overlapping child windows (ui/editor/sticky.py) -------------------------------------------
def clip_siblings(hwnd: int) -> bool:
    """Stop the child window ``hwnd`` from drawing over the sibling windows above it.

    Windows: sets ``WS_CLIPSIBLINGS`` on the native window (``winclip.py``; wx's
    ``CLIP_SIBLINGS`` flag does not reach a Scintilla control's window); True when the
    window has the style afterwards. False elsewhere: GTK and macOS composite sibling
    windows in z-order themselves.
    """
    if not IS_WINDOWS or not hwnd:
        return False
    from untitled3000.platform import winclip

    return winclip.clip_siblings(hwnd)


# -- quiet test windows (tests/ui/conftest.py) --------------------------------------------------
def hide_from_taskbar(hwnd: int) -> bool:
    """Keep the not yet shown top-level window ``hwnd`` off the taskbar and Alt+Tab.

    For the GUI tests' quiet windows only — the editor never calls it. Windows: a hidden
    owner window and no ``WS_EX_APPWINDOW`` (``winquiet.py``); True when that worked.
    False elsewhere: the caller sets wx's ``FRAME_NO_TASKBAR`` style instead (honoured
    after creation by wxGTK; macOS has no per-window taskbar buttons).
    """
    if not IS_WINDOWS or not hwnd:
        return False
    from untitled3000.platform import winquiet

    return winquiet.hide_from_taskbar(hwnd)


# -- window capture (tools/gen_screenshots.py) ------------------------------------------------
type ScreenRect = tuple[int, int, int, int]  # left, top, right, bottom (physical pixels)


def print_window(hwnd: int, hdc: int, *, client_only: bool = True) -> bool:
    """Draw the window ``hwnd`` into the device context ``hdc`` without looking at the screen.

    Windows: ``PrintWindow`` with ``PW_RENDERFULLCONTENT`` — works while the window is
    covered and includes WebView2 content. False elsewhere or on failure: the caller copies
    the window from a toolkit DC instead (that needs the window visible on top).
    """
    if not IS_WINDOWS or not hwnd or not hdc:
        return False
    from untitled3000.platform import wincapture

    return wincapture.print_window(hwnd, hdc, client_only=client_only)


def popup_menu_windows() -> list[tuple[int, ScreenRect]]:
    """The open native popup menus as ``(window handle, screen rect)``, topmost first.
    Windows only (menus are ``#32768`` windows); empty elsewhere."""
    if not IS_WINDOWS:
        return []
    from untitled3000.platform import wincapture

    return wincapture.menu_windows()


def press_popup_menu_key(hwnd: int, key: str) -> None:
    """Press ``key`` (``up``, ``down``, ``left``, ``right``, ``enter``) in the open native
    popup menu ``hwnd`` (from :func:`popup_menu_windows`), e.g. Right opens the highlighted
    item's submenu. Windows only; a no-op elsewhere."""
    if IS_WINDOWS:
        from untitled3000.platform import wincapture

        wincapture.post_key(hwnd, key)


def close_popup_menu() -> None:
    """Close the native popup menu this thread shows (Windows ``EndMenu``); no-op elsewhere."""
    if IS_WINDOWS:
        from untitled3000.platform import wincapture

        wincapture.end_menu()


def capture_web_view(native: object, done: Callable[[bytes | None], None]) -> bool:
    """Start a PNG capture of a web view's visible page; ``done(png | None)`` runs later on
    the GUI thread (while the event loop runs). ``native`` is
    ``wx.html2.WebView.GetNativeBackend()``.

    Windows (WebView2): ``ICoreWebView2::CapturePreview``. False when not available (other
    platforms, another backend) — the caller keeps what :func:`print_window` drew.
    """
    if not IS_WINDOWS:
        return False
    try:
        handle = int(native)  # pyright: ignore[reportArgumentType]  (sip.voidptr)
    except TypeError, ValueError:
        return False
    from untitled3000.platform import wincapture

    try:
        return wincapture.capture_webview2(handle, done)
    except OSError:
        return False


# -- single instance (core/instance.py, services/single_instance.py) ----------------------------
class InstanceServer(Protocol):
    """The endpoint of the editor that owns the instance (from :func:`claim_instance`)."""

    def serve(self, handler: Callable[[bytes], bytes]) -> None:
        """Answer requests from now on: ``handler(request) -> reply`` runs on a listener
        thread (never the GUI thread), once per connection. Connections made before
        ``serve`` wait (the owner is still starting)."""
        ...

    def close(self) -> None: ...


class InstanceUnavailable(OSError):
    """No editor owns the instance (it exited meanwhile): the caller may claim it."""


def claim_instance(
    instance: str, *, max_bytes: int, runtime_dir: Path | None = None
) -> InstanceServer | None:
    r"""Become the editor that owns ``instance`` (an id from ``core.instance.instance_id``);
    ``None`` when another process of this user owns it. Only the current user can reach
    the endpoint: Windows — a named pipe ``\.\pipe\Untitled3000-<SID>-<session>-<id>``
    with a DACL for this user only (:mod:`untitled3000.platform.wininstance`); Linux /
    macOS — a Unix socket in a 0700 folder of this user, ownership by ``flock``
    (:mod:`untitled3000.platform.posixinstance`). ``runtime_dir``: that folder (tests;
    ignored on Windows). Raises ``OSError`` when no endpoint can be made at all."""
    if IS_WINDOWS:
        from untitled3000.platform import wininstance

        return wininstance.PipeServer.claim(wininstance.pipe_name(instance), max_bytes)
    from untitled3000.platform import posixinstance

    return posixinstance.SocketServer.claim(instance, max_bytes, runtime_dir)


def send_to_instance(
    instance: str,
    data: bytes,
    *,
    max_bytes: int,
    connect_timeout: float,
    reply_timeout: float,
    runtime_dir: Path | None = None,
) -> bytes:
    """Send ``data`` to the editor owning ``instance``; its reply. On Windows the owner is
    also allowed to take the foreground (``AllowSetForegroundWindow``). Raises
    :class:`InstanceUnavailable` (nobody owns it), ``TimeoutError`` (no answer in time:
    the owner hangs), ``PermissionError`` (an endpoint of another user) or ``OSError``."""
    if IS_WINDOWS:
        from untitled3000.platform import wininstance

        try:
            return wininstance.send(
                wininstance.pipe_name(instance),
                data,
                max_bytes=max_bytes,
                connect_timeout=connect_timeout,
                reply_timeout=reply_timeout,
            )
        except wininstance.NoServer as e:
            raise InstanceUnavailable(str(e)) from None
    from untitled3000.platform import posixinstance

    try:
        return posixinstance.send(
            instance,
            data,
            max_bytes=max_bytes,
            connect_timeout=connect_timeout,
            reply_timeout=reply_timeout,
            base=runtime_dir,
        )
    except posixinstance.NoServer as e:
        raise InstanceUnavailable(str(e)) from None


def bring_to_front(hwnd: int) -> bool:
    """Windows: restore the top-level window ``hwnd`` if minimised and make it the
    foreground window (works when the process that asked for it allowed us — see
    :func:`send_to_instance`). False elsewhere or when Windows refused: the caller uses
    the toolkit's ``Raise`` / ``RequestUserAttention``."""
    if not IS_WINDOWS or not hwnd:
        return False
    from untitled3000.platform import wininstance

    return wininstance.bring_to_front(hwnd)
