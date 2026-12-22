import argparse
import ctypes
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

try:
    import winreg
except ImportError:  # pragma: no cover
    winreg = None

from .config import APP_DIR, ICON_PATH, VIDEO_EXTS, generate_app_icon

VERB_KEY_NAME = "QuickTranscode"
SENDTO_SHORTCUT_NAME = "Quick Transcode.lnk"
START_MENU_SHORTCUT_NAME = "Quick Transcode.lnk"
EXPLORER_REG_PATH = r"Software\Microsoft\Windows\CurrentVersion\Explorer"
EXPLORER_MULTI_INVOKE_VALUE = "MultipleInvokePromptMinimum"
RECOMMENDED_EXPLORER_LIMIT = 100

MENU_ENTRIES: List[Tuple[str, str, Optional[str], bool]] = [
    ("01_open", "Open in Quick Transcode...", None, False),
    ("02_nvenc_hq", "Instant: NVENC 10-Bit HQ (Recommended)", "nvenc_hq_10bit", True),
    ("03_nvenc_compact", "Instant: NVENC Space Saver (CQ 26)", "nvenc_compact", True),
    ("04_nvenc_master", "Instant: NVENC Ultra Master (CQ 18)", "nvenc_lossless", True),
    ("05_cpu_x265", "Instant: CPU x265 HQ (Software)", "cpu_x265_hq", True),
]


def _python_has_runtime_deps(pythonw_path: Path) -> bool:
    """Verify the Python installation next to pythonw.exe has Quick Transcode dependencies."""
    py_exe = pythonw_path.with_name("python.exe")
    if not py_exe.is_file():
        return False
    try:
        res = subprocess.run(
            [str(py_exe), "-c", "import fastapi, uvicorn, webview, send2trash, psutil, PIL"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=0x08000000 if sys.platform == "win32" else 0,
            timeout=5,
        )
        return res.returncode == 0
    except Exception:
        return False


_CACHED_PYTHONW: Optional[str] = None


def resolve_pythonw_executable(refresh: bool = False) -> str:
    """Resolve pythonw.exe whose environment has Quick Transcode's runtime dependencies (cached)."""
    global _CACHED_PYTHONW
    if _CACHED_PYTHONW and not refresh:
        return _CACHED_PYTHONW

    candidates: List[Path] = []
    seen: set[str] = set()

    def _add(p: Optional[Path]) -> None:
        if p and p.is_file():
            key = str(p.resolve()).lower()
            if key not in seen:
                seen.add(key)
                candidates.append(p.resolve())

    _add(Path(sys.executable).with_name("pythonw.exe"))
    which_pw = shutil.which("pythonw")
    if which_pw:
        _add(Path(which_pw))

    if sys.platform == "win32":
        py_base = Path(os.environ.get("LOCALAPPDATA", "")) / "Programs" / "Python"
        if py_base.is_dir():
            for child in sorted(py_base.iterdir(), reverse=True):
                _add(child / "pythonw.exe")
        for root_dir in (Path(r"C:\Program Files"), Path(r"C:\Python311"), Path(r"C:\Python312"), Path(r"C:\Python313")):
            _add(root_dir / "pythonw.exe")

    for cand in candidates:
        if _python_has_runtime_deps(cand):
            _CACHED_PYTHONW = str(cand)
            return _CACHED_PYTHONW

    if candidates:
        _CACHED_PYTHONW = str(candidates[0])
        return _CACHED_PYTHONW
    _CACHED_PYTHONW = str(Path(sys.executable))
    return _CACHED_PYTHONW


def get_launcher_path() -> Path:
    return (APP_DIR / "launcher.py").resolve()


def get_default_sendto_dir() -> Path:
    appdata = os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")
    return Path(appdata) / "Microsoft" / "Windows" / "SendTo"


def get_default_start_menu_dir() -> Path:
    appdata = os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")
    return Path(appdata) / "Microsoft" / "Windows" / "Start Menu" / "Programs"


def build_verb_command(
    pythonw_exe: str,
    launcher_path: Path,
    preset: Optional[str],
    autostart: bool,
) -> str:
    parts = [f'"{pythonw_exe}"', f'"{launcher_path}"']
    if preset:
        parts.extend(["--preset", preset])
    if autostart:
        parts.append("--autostart")
    parts.append('"%1"')
    return " ".join(parts)


def _delete_reg_tree(root: Any, subkey: str) -> bool:
    """Recursively delete a registry key and all subkeys if present."""
    if winreg is None:
        return False
    try:
        with winreg.OpenKey(root, subkey, 0, winreg.KEY_READ | winreg.KEY_WRITE) as key:
            while True:
                try:
                    child = winreg.EnumKey(key, 0)
                except OSError:
                    break
                _delete_reg_tree(root, f"{subkey}\\{child}")
        winreg.DeleteKey(root, subkey)
        return True
    except FileNotFoundError:
        return False


def _write_cascading_verb(
    base_reg_prefix: str,
    parent_shell_rel: str,
    ico_path: Path,
    pythonw_exe: str,
    launcher_path: Path,
) -> None:
    root = winreg.HKEY_CURRENT_USER
    verb_path = f"{base_reg_prefix}\\{parent_shell_rel}\\{VERB_KEY_NAME}"
    # Clean old subkeys first so removed/renamed presets never linger
    _delete_reg_tree(root, verb_path)

    with winreg.CreateKeyEx(root, verb_path, 0, winreg.KEY_WRITE) as key:
        winreg.SetValueEx(key, "MUIVerb", 0, winreg.REG_SZ, "Quick Transcode")
        winreg.SetValueEx(key, "SubCommands", 0, winreg.REG_SZ, "")
        winreg.SetValueEx(key, "Icon", 0, winreg.REG_SZ, str(ico_path))
        winreg.SetValueEx(key, "MultiSelectModel", 0, winreg.REG_SZ, "Player")

    for sub_id, label, preset, autostart in MENU_ENTRIES:
        sub_path = f"{verb_path}\\shell\\{sub_id}"
        with winreg.CreateKeyEx(root, sub_path, 0, winreg.KEY_WRITE) as skey:
            winreg.SetValueEx(skey, "MUIVerb", 0, winreg.REG_SZ, label)
            winreg.SetValueEx(skey, "Icon", 0, winreg.REG_SZ, str(ico_path))
            winreg.SetValueEx(skey, "MultiSelectModel", 0, winreg.REG_SZ, "Player")

        cmd_str = build_verb_command(pythonw_exe, launcher_path, preset, autostart)
        with winreg.CreateKeyEx(root, f"{sub_path}\\command", 0, winreg.KEY_WRITE) as ckey:
            winreg.SetValueEx(ckey, "", 0, winreg.REG_SZ, cmd_str)


def _create_shortcut(
    lnk_path: Path,
    pythonw_exe: str,
    launcher_path: Path,
    ico_path: Path,
    description: str,
) -> bool:
    lnk_path.parent.mkdir(parents=True, exist_ok=True)

    ps_script = (
        "$ws = New-Object -ComObject WScript.Shell; "
        f"$s = $ws.CreateShortcut('{str(lnk_path).replace(chr(39), chr(39)*2)}'); "
        f"$s.TargetPath = '{pythonw_exe.replace(chr(39), chr(39)*2)}'; "
        f"$s.Arguments = '\"{str(launcher_path)}\"'; "
        f"$s.WorkingDirectory = '{str(APP_DIR).replace(chr(39), chr(39)*2)}'; "
        f"$s.IconLocation = '{str(ico_path).replace(chr(39), chr(39)*2)},0'; "
        f"$s.Description = '{description.replace(chr(39), chr(39)*2)}'; "
        "$s.Save()"
    )
    res = subprocess.run(
        ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", ps_script],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        creationflags=0x08000000 if sys.platform == "win32" else 0,
        timeout=15,
    )
    return res.returncode == 0 and lnk_path.is_file()


def _get_explorer_invoke_limit() -> int:
    if sys.platform != "win32" or winreg is None:
        return 15
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, EXPLORER_REG_PATH, 0, winreg.KEY_READ) as key:
            val, _ = winreg.QueryValueEx(key, EXPLORER_MULTI_INVOKE_VALUE)
            return int(val)
    except Exception:
        return 15


def _raise_explorer_invoke_limit(min_limit: int = RECOMMENDED_EXPLORER_LIMIT) -> bool:
    """Raise Explorer's per-user multi-select threshold if it is below min_limit."""
    if sys.platform != "win32" or winreg is None:
        return False
    current = _get_explorer_invoke_limit()
    if current >= min_limit:
        return False
    try:
        with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, EXPLORER_REG_PATH, 0, winreg.KEY_WRITE) as key:
            winreg.SetValueEx(key, EXPLORER_MULTI_INVOKE_VALUE, 0, winreg.REG_DWORD, int(min_limit))
        return True
    except Exception:
        return False


def _notify_shell_assoc_changed() -> None:
    if sys.platform != "win32":
        return
    try:
        ctypes.windll.shell32.SHChangeNotify(0x08000000, 0x0000, None, None)
    except Exception:
        pass


def install_context_menu(
    include_sendto: bool = True,
    include_start_menu: bool = True,
    raise_explorer_limit: bool = True,
    base_reg_prefix: str = r"Software\Classes",
    sendto_dir: Optional[Path] = None,
    start_menu_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """Install per-user cascading File Explorer right-click menu, optional SendTo & Start Menu shortcuts."""
    if sys.platform != "win32" or winreg is None:
        return {"installed": False, "error": "Windows Registry integration is only available on Windows."}

    ico_path = generate_app_icon(ICON_PATH)
    pythonw_exe = resolve_pythonw_executable()
    launcher_path = get_launcher_path()

    reg_targets = [f"SystemFileAssociations\\{ext}\\shell" for ext in sorted(VIDEO_EXTS)]
    reg_targets.append("Directory\\shell")

    for parent_shell_rel in reg_targets:
        _write_cascading_verb(base_reg_prefix, parent_shell_rel, ico_path, pythonw_exe, launcher_path)

    target_sendto = Path(sendto_dir) if sendto_dir else get_default_sendto_dir()
    sendto_ok = False
    if include_sendto:
        sendto_ok = _create_shortcut(
            target_sendto / SENDTO_SHORTCUT_NAME,
            pythonw_exe,
            launcher_path,
            ico_path,
            "Open selected videos in Quick Transcode",
        )

    target_start_menu = Path(start_menu_dir) if start_menu_dir else get_default_start_menu_dir()
    start_menu_ok = False
    if include_start_menu:
        start_menu_ok = _create_shortcut(
            target_start_menu / START_MENU_SHORTCUT_NAME,
            pythonw_exe,
            launcher_path,
            ico_path,
            "Quick Transcode - Standalone H.265 Video Transcoder",
        )

    explorer_limit_updated = False
    if base_reg_prefix.lower() == r"software\classes":
        if raise_explorer_limit:
            explorer_limit_updated = _raise_explorer_invoke_limit(RECOMMENDED_EXPLORER_LIMIT)
        _notify_shell_assoc_changed()

    status = get_shell_status(
        base_reg_prefix=base_reg_prefix,
        sendto_dir=target_sendto,
        start_menu_dir=target_start_menu,
    )
    status["sendto_created"] = sendto_ok
    status["start_menu_created"] = start_menu_ok
    status["explorer_limit_updated"] = explorer_limit_updated
    return status


def uninstall_context_menu(
    base_reg_prefix: str = r"Software\Classes",
    sendto_dir: Optional[Path] = None,
    start_menu_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """Remove all Quick Transcode context menu registry entries, SendTo shortcut, and Start Menu shortcut."""
    if sys.platform != "win32" or winreg is None:
        return {"installed": False, "removed_keys": 0}

    removed = 0
    reg_targets = [f"SystemFileAssociations\\{ext}\\shell\\{VERB_KEY_NAME}" for ext in sorted(VIDEO_EXTS)]
    reg_targets.append(f"Directory\\shell\\{VERB_KEY_NAME}")

    for rel in reg_targets:
        if _delete_reg_tree(winreg.HKEY_CURRENT_USER, f"{base_reg_prefix}\\{rel}"):
            removed += 1

    target_sendto = Path(sendto_dir) if sendto_dir else get_default_sendto_dir()
    lnk_path = target_sendto / SENDTO_SHORTCUT_NAME
    sendto_removed = False
    if lnk_path.is_file():
        try:
            lnk_path.unlink()
            sendto_removed = True
        except Exception:
            pass

    target_start_menu = Path(start_menu_dir) if start_menu_dir else get_default_start_menu_dir()
    start_lnk = target_start_menu / START_MENU_SHORTCUT_NAME
    start_menu_removed = False
    if start_lnk.is_file():
        try:
            start_lnk.unlink()
            start_menu_removed = True
        except Exception:
            pass

    if base_reg_prefix.lower() == r"software\classes":
        _notify_shell_assoc_changed()

    status = get_shell_status(
        base_reg_prefix=base_reg_prefix,
        sendto_dir=target_sendto,
        start_menu_dir=target_start_menu,
    )
    status["removed_keys"] = removed
    status["sendto_removed"] = sendto_removed
    status["start_menu_removed"] = start_menu_removed
    return status


def get_shell_status(
    base_reg_prefix: str = r"Software\Classes",
    sendto_dir: Optional[Path] = None,
    start_menu_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """Check whether Quick Transcode right-click menu, SendTo, and Start Menu shortcuts are registered."""
    if sys.platform != "win32" or winreg is None:
        return {
            "installed": False,
            "registered_extensions": 0,
            "total_extensions": len(VIDEO_EXTS),
            "directory_registered": False,
            "sendto_installed": False,
            "start_menu_installed": False,
            "start_menu_path": "",
            "explorer_invoke_limit": 15,
            "pythonw_path": "",
        }

    ext_count = 0
    for ext in sorted(VIDEO_EXTS):
        key_path = f"{base_reg_prefix}\\SystemFileAssociations\\{ext}\\shell\\{VERB_KEY_NAME}"
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key_path, 0, winreg.KEY_READ):
                ext_count += 1
        except FileNotFoundError:
            pass

    dir_registered = False
    try:
        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            f"{base_reg_prefix}\\Directory\\shell\\{VERB_KEY_NAME}",
            0,
            winreg.KEY_READ,
        ):
            dir_registered = True
    except FileNotFoundError:
        pass

    target_sendto = Path(sendto_dir) if sendto_dir else get_default_sendto_dir()
    sendto_installed = (target_sendto / SENDTO_SHORTCUT_NAME).is_file()

    target_start_menu = Path(start_menu_dir) if start_menu_dir else get_default_start_menu_dir()
    start_lnk = target_start_menu / START_MENU_SHORTCUT_NAME
    start_menu_installed = start_lnk.is_file()

    return {
        "installed": ext_count == len(VIDEO_EXTS) and dir_registered,
        "registered_extensions": ext_count,
        "total_extensions": len(VIDEO_EXTS),
        "directory_registered": dir_registered,
        "sendto_installed": sendto_installed,
        "start_menu_installed": start_menu_installed,
        "start_menu_path": str(start_lnk),
        "explorer_invoke_limit": _get_explorer_invoke_limit(),
        "pythonw_path": resolve_pythonw_executable(),
        "icon_path": str(ICON_PATH),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Quick Transcode Explorer context menu installer")
    parser.add_argument("--install", action="store_true", help="Install per-user right-click menu and shortcuts")
    parser.add_argument("--uninstall", action="store_true", help="Remove right-click menu and shortcuts")
    parser.add_argument("--status", action="store_true", help="Print JSON installation status")
    parser.add_argument("--no-sendto", action="store_true", help="Skip creating Windows SendTo shortcut")
    parser.add_argument("--no-start-menu", action="store_true", help="Skip creating Windows Start Menu shortcut")
    parser.add_argument("--no-explorer-limit", action="store_true", help="Do not raise Explorer 15-file multi-select cap")
    args = parser.parse_args()

    if args.uninstall:
        res = uninstall_context_menu()
    elif args.install:
        res = install_context_menu(
            include_sendto=not args.no_sendto,
            include_start_menu=not args.no_start_menu,
            raise_explorer_limit=not args.no_explorer_limit,
        )
    else:
        res = get_shell_status()

    print(json.dumps(res, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
