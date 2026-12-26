"""Small Windows helpers for the app: the telemetry switch, start with Windows, opening files.

Everything here is per Windows user (HKEY_CURRENT_USER); nothing needs admin rights.
On other systems the functions do nothing and say so, so the app can still run for testing.
"""
import os
import subprocess
import sys

IS_WINDOWS = sys.platform == "win32"
if IS_WINDOWS:
    import ctypes
    import winreg

TELEMETRY_VAR = "GRPC_CLIENT_SERVER_ENABLED"
RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
RUN_NAME = "SC Telemetry"


def _broadcast_env_change():
    """Tell Windows (Explorer, launchers started later) that the user's environment changed - what setx does."""
    HWND_BROADCAST, WM_SETTINGCHANGE, SMTO_ABORTIFHUNG = 0xFFFF, 0x001A, 0x0002
    result = ctypes.c_ulong()
    ctypes.windll.user32.SendMessageTimeoutW(HWND_BROADCAST, WM_SETTINGCHANGE, 0, "Environment",
                                             SMTO_ABORTIFHUNG, 5000, ctypes.byref(result))


def telemetry_enabled():
    """True / False, or None where it can't be checked (not Windows)."""
    if not IS_WINDOWS:
        return None
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as k:
            value, _ = winreg.QueryValueEx(k, TELEMETRY_VAR)
            return str(value).strip().lower() == "true"
    except OSError:
        return False


def set_telemetry(on):
    """Same as enable-telemetry.bat / disable-telemetry.bat. Returns an error text or None."""
    if not IS_WINDOWS:
        return "only on Windows"
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment", 0, winreg.KEY_SET_VALUE) as k:
            if on:
                winreg.SetValueEx(k, TELEMETRY_VAR, 0, winreg.REG_SZ, "true")
            else:
                try:
                    winreg.DeleteValue(k, TELEMETRY_VAR)
                except FileNotFoundError:
                    pass
        _broadcast_env_change()
    except OSError as e:
        return str(e)
    return None


def launch_command():
    """How Windows should start this app at sign-in (the exe, or Python running app.py while developing)."""
    if getattr(sys, "frozen", False):
        return f'"{sys.executable}" --minimized'
    pyw = os.path.join(os.path.dirname(sys.executable), "pythonw.exe")
    exe = pyw if os.path.exists(pyw) else sys.executable
    return f'"{exe}" "{os.path.abspath(sys.argv[0])}" --minimized'


def start_with_windows():
    if not IS_WINDOWS:
        return False
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as k:
            winreg.QueryValueEx(k, RUN_NAME)
            return True
    except OSError:
        return False


def set_start_with_windows(on):
    if not IS_WINDOWS:
        return "only on Windows"
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as k:
            if on:
                winreg.SetValueEx(k, RUN_NAME, 0, winreg.REG_SZ, launch_command())
            else:
                try:
                    winreg.DeleteValue(k, RUN_NAME)
                except FileNotFoundError:
                    pass
    except OSError as e:
        return str(e)
    return None


def refresh_start_with_windows():
    """If "Start with Windows" is on but points at another exe (renamed in 0.9: SC Telemetry.exe -> pd Avionics.exe,
    or the folder moved), point it at this one. The entry's name stays RUN_NAME. Returns True if it was rewritten."""
    if not IS_WINDOWS or not getattr(sys, "frozen", False):
        return False
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_QUERY_VALUE | winreg.KEY_SET_VALUE) as k:
            try:
                value, _ = winreg.QueryValueEx(k, RUN_NAME)
            except FileNotFoundError:
                return False
            want = launch_command()
            if value == want:
                return False
            winreg.SetValueEx(k, RUN_NAME, 0, winreg.REG_SZ, want)
            return True
    except OSError:
        return False


def recycle(path):
    """Move a file or folder to the Recycle Bin (it can be restored from there). True if it went; False where
    that isn't possible (not Windows, or the shell refused) - the caller decides what to do then."""
    if not IS_WINDOWS or not os.path.exists(path):
        return False
    from ctypes import wintypes

    class SHFILEOPSTRUCTW(ctypes.Structure):
        _fields_ = [("hwnd", wintypes.HWND), ("wFunc", wintypes.UINT), ("pFrom", wintypes.LPCWSTR),
                    ("pTo", wintypes.LPCWSTR), ("fFlags", ctypes.c_ushort), ("fAnyOperationsAborted", wintypes.BOOL),
                    ("hNameMappings", ctypes.c_void_p), ("lpszProgressTitle", wintypes.LPCWSTR)]
    FO_DELETE, FOF_SILENT, FOF_NOCONFIRMATION, FOF_ALLOWUNDO, FOF_NOERRORUI = 3, 0x4, 0x10, 0x40, 0x400
    op = SHFILEOPSTRUCTW(wFunc=FO_DELETE, pFrom=os.path.abspath(path) + "\0",       # double-0 terminated list
                         fFlags=FOF_SILENT | FOF_NOCONFIRMATION | FOF_ALLOWUNDO | FOF_NOERRORUI)
    try:
        ok = ctypes.windll.shell32.SHFileOperationW(ctypes.byref(op)) == 0 and not op.fAnyOperationsAborted
    except OSError:
        return False
    return ok and not os.path.exists(path)


def open_path(path):
    """Open a file or folder the way a double-click would (plugin and profile files go to the Stream Deck app)."""
    if IS_WINDOWS:
        os.startfile(path)
    elif sys.platform == "darwin":
        subprocess.Popen(["open", path])
    else:
        subprocess.Popen(["xdg-open", path])


def data_dir():
    """Settings, the log and recordings: %APPDATA%\\SC Telemetry on Windows."""
    base = os.environ.get("APPDATA") if IS_WINDOWS else None
    path = os.path.join(base, "SC Telemetry") if base else os.path.join(os.path.expanduser("~"), ".sc-telemetry")
    os.makedirs(path, exist_ok=True)
    return path


def streamdeck_plugin_installed(plugin_id):
    """None where it can't be checked."""
    base = os.environ.get("APPDATA")
    if not IS_WINDOWS or not base:
        return None
    return os.path.isdir(os.path.join(base, "Elgato", "StreamDeck", "Plugins", plugin_id + ".sdPlugin"))


def running_exe(name):
    """Full path of a running program (e.g. StarCitizen.exe), or None if it isn't running or can't be seen."""
    if not IS_WINDOWS:
        return None
    ps = (f"Get-CimInstance Win32_Process -Filter \"Name='{name}'\" | Select-Object -First 1 "
          "-ExpandProperty ExecutablePath")
    try:
        r = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", ps], capture_output=True,
                           text=True, timeout=15, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except (OSError, subprocess.SubprocessError):
        return None
    path = r.stdout.strip().splitlines()[0] if r.stdout.strip() else ""
    return path if path and os.path.isfile(path) else None
