"""Which machine Steamcord runs on, and what differs there.

One plugin zip serves two hosts: Linux in Steam Gaming Mode (SteamOS, Bazzite,
CachyOS...) and Windows in Steam Big Picture, with the official Decky Loader
Windows build (the one Playhub installs). Everything host-specific that is not
Vesktop itself (see vesktop_win.py) is answered here.

Named `host` rather than `platform`: a platform.py next to main.py would shadow
the standard library module.

The host is `sys.platform`. Decky's Windows build stubs or fakes several POSIX
calls (uid, chown, chmod), so they say nothing about where we are.
"""

import os
import re
import subprocess
import sys
from pathlib import Path

WINDOWS = sys.platform == "win32"
NAME = "windows" if WINDOWS else "linux"

# Features that only exist on Linux: they sit on PipeWire, gamescope, KWin,
# v4l2loopback, evdev or the SteamOS session. Everything else (voice, chat,
# DMs, QR login, notifications, Rich Presence, Go Live video, clips, one
# Discord per Steam account, soundboard) shares the same code paths. The frontend
# mirrors this list in src/host.tsx. Share snapshots work on both hosts.
LINUX_ONLY = (
    "audio_routing",        # output/input pickers and the Discord voice sink
    "game_audio_share",     # game audio mixed into the call
    "chat_mix",             # game / Discord balance
    "virtual_camera",       # "Share screen (game mode)" through v4l2loopback
    "overlay",              # GTK in-game voice / POV overlay
    "keep_awake",           # SteamOS screen-saver inhibit
    "controller_shortcut",  # push-to-talk / mute combo read from evdev / hidraw
    "desktop_mode",         # Desktop Mode (KWin) options
)


def features():
    """{feature: available} for this host. Unknown names count as available."""
    return {**{name: not WINDOWS for name in LINUX_ONLY}, "stream_preview": True}


# CREATE_NO_WINDOW: a console program started from Decky (taskkill, ffmpeg)
# would otherwise flash a console window over Big Picture.
NO_WINDOW = 0x08000000 if WINDOWS else 0


def run_quiet(cmd, timeout):
    """Run a helper program without a console window; returns CompletedProcess."""
    return subprocess.run(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                          stderr=subprocess.STDOUT, timeout=timeout, creationflags=NO_WINDOW)


# ── where things live ───────────────────────────────────────────────────────
def settings_dir():
    """Steamcord's small JSON settings files.

    Linux keeps ~/.config, where every existing install already has them.
    Windows uses the settings folder Decky gives the plugin, which survives a
    reinstall of the plugin."""
    if not WINDOWS:
        return os.path.expanduser("~/.config")
    path = os.environ.get("DECKY_PLUGIN_SETTINGS_DIR") or os.path.join(
        os.environ.get("APPDATA") or str(Path.home()), "Playhub", "Discord")
    os.makedirs(path, exist_ok=True)
    return path


def settings_file(name):
    return os.path.join(settings_dir(), name)


def data_dir():
    """Large files Steamcord downloads for itself (the Windows Vesktop copy)."""
    if not WINDOWS:
        return os.path.expanduser("~/.local/share/steamcord")
    path = os.environ.get("DECKY_PLUGIN_RUNTIME_DIR") or os.path.join(
        os.environ.get("LOCALAPPDATA") or str(Path.home()), "Playhub", "Discord")
    os.makedirs(path, exist_ok=True)
    return path


def _registry_value(hive_name, key, name):
    """One registry value as a string, or None (always None off Windows)."""
    if not WINDOWS:
        return None
    import winreg
    try:
        with winreg.OpenKey(getattr(winreg, hive_name), key) as k:
            value, _ = winreg.QueryValueEx(k, name)
    except OSError:
        return None
    return str(value) if value not in (None, "") else None


def downloads_dir():
    """The user's Downloads folder (moved Downloads folders included on Windows)."""
    if WINDOWS:
        value = _registry_value(
            "HKEY_CURRENT_USER",
            r"Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders",
            "{374DE290-123F-4565-9164-39C4925E467B}")
        if value:
            path = os.path.expandvars(value)
            if os.path.isdir(path):
                return path
    return os.path.join(os.path.expanduser("~"), "Downloads")


def steam_dir():
    """Steam's folder on Windows (from Steam's own registry key), else None."""
    value = _registry_value("HKEY_CURRENT_USER", r"Software\Valve\Steam", "SteamPath")
    if value and os.path.isdir(value):
        return os.path.normpath(value)
    return None


def steam_clip_dirs():
    """Glob patterns of the folders where Steam keeps exported clips."""
    if not WINDOWS:
        return [os.path.expanduser("~/.local/share/Steam/userdata/*/gamerecordings/clips")]
    root = steam_dir()
    return [os.path.join(root, "userdata", "*", "gamerecordings", "clips")] if root else []


# ── Windows processes ───────────────────────────────────────────────────────
def processes():
    """[(pid, full path of its executable)] for every process we may query.

    psapi's EnumProcesses plus QueryFullProcessImageNameW: no psutil, no
    PowerShell, no console window, and the full path tells our private Vesktop
    apart from one the user runs. Processes we may not open are skipped.
    Empty off Windows."""
    if not WINDOWS:
        return []
    import ctypes
    from ctypes import wintypes

    psapi = ctypes.WinDLL("psapi")
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.QueryFullProcessImageNameW.argtypes = [
        wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)]
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]

    size = 4096
    while True:
        pids = (wintypes.DWORD * size)()
        returned = wintypes.DWORD()
        if not psapi.EnumProcesses(pids, ctypes.sizeof(pids), ctypes.byref(returned)):
            return []
        count = returned.value // ctypes.sizeof(wintypes.DWORD)
        if count < size:
            break
        size *= 2

    query_limited_information = 0x1000
    out = []
    buffer = ctypes.create_unicode_buffer(32768)
    for pid in pids[:count]:
        if not pid:
            continue
        handle = kernel32.OpenProcess(query_limited_information, False, pid)
        if not handle:
            continue
        try:
            length = wintypes.DWORD(len(buffer))
            if kernel32.QueryFullProcessImageNameW(handle, 0, buffer, ctypes.byref(length)):
                out.append((int(pid), buffer.value))
        finally:
            kernel32.CloseHandle(handle)
    return out


def exe_name(path):
    """'C:\\Games\\Foo\\Foo.exe' -> 'foo' (either separator, any host)."""
    base = re.split(r"[\\/]", path or "")[-1]
    return base[:-4].lower() if base.lower().endswith(".exe") else base.lower()


def pids_named(pattern):
    """PIDs whose executable name (no .exe) fully matches `pattern`, like `pgrep -x`."""
    rx = re.compile(pattern, re.I)
    me = os.getpid()
    return [pid for pid, path in processes() if pid != me and rx.fullmatch(exe_name(path))]


def pids_under(folder):
    """PIDs whose executable lives inside `folder`."""
    prefix = os.path.normcase(os.path.abspath(folder)).rstrip("\\/") + os.sep
    return [pid for pid, path in processes() if os.path.normcase(path).startswith(prefix)]


# Windows' own processes: never a game, so never sent to Discord's Rich Presence.
_SYSTEM_EXES = {
    "system", "registry", "smss", "csrss", "wininit", "winlogon", "services", "lsass",
    "svchost", "fontdrvhost", "dwm", "conhost", "runtimebroker", "sihost", "searchhost",
    "startmenuexperiencehost", "shellexperiencehost", "textinputhost", "ctfmon", "taskhostw",
    "explorer", "dllhost", "audiodg", "spoolsv", "msmpeng", "securityhealthservice",
}


def running_programs(limit=400):
    """Executable names of running programs ("Game.exe"), newest PIDs first,
    for matching against Discord's detectable games."""
    seen, out = set(), []
    windows_dir = os.path.normcase(os.environ.get("SystemRoot") or r"C:\Windows")
    for _pid, path in sorted(processes(), reverse=True):
        if os.path.normcase(path).startswith(windows_dir) or exe_name(path) in _SYSTEM_EXES:
            continue
        name = re.split(r"[\\/]", path)[-1]
        if name.lower() not in seen:
            seen.add(name.lower())
            out.append(name)
            if len(out) >= limit:
                break
    return out


def kill_tree(pid):
    """Stop a process and its children (taskkill /T /F). True if taskkill succeeded."""
    if not WINDOWS:
        return False
    return run_quiet(["taskkill", "/PID", str(pid), "/T", "/F"], 20).returncode == 0


def listening_pids(port):
    """Owners of IPv4 TCP listeners, used to prove the local CDP endpoint is ours.

    Native API only: no shell, netstat parsing or PID files. The CDP URL uses
    127.0.0.1, so IPv6-only listeners cannot be the endpoint being contacted.
    An unavailable table returns no owner: never attach to an unproven process.
    """
    if not WINDOWS:
        return set()
    import ctypes
    import socket
    from ctypes import wintypes

    class Row(ctypes.Structure):
        _fields_ = [(name, wintypes.DWORD) for name in (
            'state', 'local_addr', 'local_port', 'remote_addr', 'remote_port', 'pid')]

    api = ctypes.WinDLL('iphlpapi').GetExtendedTcpTable
    api.argtypes = [ctypes.c_void_p, ctypes.POINTER(wintypes.DWORD), wintypes.BOOL,
                    wintypes.ULONG, ctypes.c_int, wintypes.ULONG]
    api.restype = wintypes.DWORD
    size = wintypes.DWORD()
    for _ in range(4):
        buffer = ctypes.create_string_buffer(max(size.value, 4))
        result = api(buffer, ctypes.byref(size), False, 2, 3, 0)
        if result == 122:  # ERROR_INSUFFICIENT_BUFFER: table changed or first probe
            continue
        if result != 0:
            return set()
        count = wintypes.DWORD.from_buffer_copy(buffer.raw[:4]).value
        if 4 + count * ctypes.sizeof(Row) > len(buffer):
            return set()
        rows = (Row * count).from_buffer_copy(buffer.raw[4:4 + count * ctypes.sizeof(Row)])
        return {int(row.pid) for row in rows if socket.ntohs(row.local_port & 0xffff) == port
                and socket.ntohl(row.local_addr) in (0, 0x7f000001)}
    return set()


# ── the private Discord window ──────────────────────────────────────────────
# Vesktop is launched with --start-minimized (vesktop_win._command), which in
# Electron means the window is constructed with show:false and never shown: it
# is HIDDEN, not minimized. Showing it lets Discord's login CAPTCHA be solved
# with real mouse, touch and keyboard input instead of through the screenshot
# mirror that Game Mode on Linux forces us to use.
#
# These helpers only POSITION and RAISE that window; Electron must have shown
# it first (see Plugin.discord_window). ShowWindow on its own is not enough and
# was measured doing the wrong thing: the HWND becomes visible while Chromium
# still treats the page as hidden, so the renderer composites nothing and the
# window paints solid black. Nothing here is reachable on Linux.
_GW_OWNER = 4
_SW_HIDE = 0
_SW_RESTORE = 9
_HWND_TOPMOST = -1
_HWND_NOTOPMOST = -2
_SWP_NOSIZE = 0x0001
_SWP_NOMOVE = 0x0002
_SWP_SHOWWINDOW = 0x0040
_SM_CXSCREEN = 0
_SM_CYSCREEN = 1

# Chromium gives every top-level window of its own this class name, Electron's
# main window included. The size floor then separates that window from
# Vesktop's splash and from Chromium's message-only helpers: Vesktop sets a
# 940x500 minimum on the real one (MIN_WIDTH/MIN_HEIGHT in its constants.ts).
_WINDOW_CLASS = "Chrome_WidgetWin_"
_MIN_WINDOW = (500, 300)


def _user32():
    """user32 with the argtypes these helpers need. HWND is a pointer, so an
    undeclared handle argument would be truncated on 64-bit Windows."""
    import ctypes
    from ctypes import wintypes
    api = ctypes.WinDLL("user32", use_last_error=True)
    api.EnumWindows.argtypes = [ctypes.c_void_p, wintypes.LPARAM]
    api.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    api.GetSystemMetrics.argtypes = [ctypes.c_int]
    api.GetWindow.argtypes = [wintypes.HWND, wintypes.UINT]
    api.GetWindow.restype = wintypes.HWND
    api.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
    api.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    api.SetForegroundWindow.argtypes = [wintypes.HWND]
    api.SetWindowPos.argtypes = [wintypes.HWND, wintypes.HWND] + [ctypes.c_int] * 4 + [wintypes.UINT]
    api.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
    return api


def window_handles(pid):
    """Top-level Chromium windows belonging to `pid`, largest first.

    Owned windows (menus, tooltips), foreign window classes and anything under
    _MIN_WINDOW are skipped, so a caller that takes the first handle gets the
    main window rather than a splash or a helper.
    """
    if not WINDOWS:
        return []
    import ctypes
    from ctypes import wintypes

    api = _user32()
    found = []

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def visit(hwnd, _):
        owner = wintypes.DWORD()
        api.GetWindowThreadProcessId(hwnd, ctypes.byref(owner))
        if owner.value != pid or api.GetWindow(hwnd, _GW_OWNER):
            return True
        name = ctypes.create_unicode_buffer(64)
        api.GetClassNameW(hwnd, name, len(name))
        if not name.value.startswith(_WINDOW_CLASS):
            return True
        rect = wintypes.RECT()
        if not api.GetWindowRect(hwnd, ctypes.byref(rect)):
            return True
        width, height = rect.right - rect.left, rect.bottom - rect.top
        if width < _MIN_WINDOW[0] or height < _MIN_WINDOW[1]:
            return True
        found.append((width * height, int(hwnd)))
        return True

    # A partial enumeration is still usable, so the return value is not checked.
    api.EnumWindows(visit, 0)
    return [handle for _, handle in sorted(found, reverse=True)]


def present_window(handle):
    """Show `handle` centred and above Big Picture, and ask for focus.

    Topmost is the part that has to work: Windows may refuse foreground
    activation to a background process like this plugin, but a topmost window
    is visible over fullscreen Big Picture and takes focus once it is clicked.
    """
    if not WINDOWS:
        return False
    import ctypes
    from ctypes import wintypes

    api = _user32()
    rect = wintypes.RECT()
    x = y = 0
    flags = _SWP_SHOWWINDOW | _SWP_NOSIZE
    if api.GetWindowRect(handle, ctypes.byref(rect)):
        x = max(0, (api.GetSystemMetrics(_SM_CXSCREEN) - (rect.right - rect.left)) // 2)
        y = max(0, (api.GetSystemMetrics(_SM_CYSCREEN) - (rect.bottom - rect.top)) // 2)
    else:
        flags |= _SWP_NOMOVE
    api.ShowWindow(handle, _SW_RESTORE)
    api.SetWindowPos(handle, _HWND_TOPMOST, x, y, 0, 0, flags)
    api.SetForegroundWindow(handle)
    return True


def conceal_window(handle):
    """Put `handle` back as launch left it: hidden, and no longer topmost."""
    if not WINDOWS:
        return False
    api = _user32()
    api.SetWindowPos(handle, _HWND_NOTOPMOST, 0, 0, 0, 0, _SWP_NOMOVE | _SWP_NOSIZE)
    api.ShowWindow(handle, _SW_HIDE)
    return True
