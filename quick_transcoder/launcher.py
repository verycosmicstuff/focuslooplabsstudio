import argparse
import atexit
import ctypes
import json
import os
import random
import secrets
import signal
import socket
import sys
import threading
import time
import traceback
import urllib.request
from pathlib import Path
from typing import Any, Dict, Optional

APP_DIR = Path(__file__).resolve().parent
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

import uvicorn

from app.config import (
    DEFAULT_HOST,
    DEFAULT_PORT,
    ICON_PATH,
    SettingsStore,
    generate_app_icon,
    get_data_dir,
)
from app.engine import QuickTranscodeEngine
from app.ledger import HistoryLedger
from app.proc_guard import get_job_guard
from app.server import create_app

ERROR_ALREADY_EXISTS = 183
DEFAULT_MUTEX_NAME = r"Local\FocusloopQuickTranscodeSingleInstance"


def _acquire_mutex(mutex_name: str) -> tuple[Any, bool]:
    """Acquire a named Windows mutex. Returns (handle, is_primary)."""
    if sys.platform != "win32":
        return None, True
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateMutexW.restype = ctypes.c_void_p
    kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_bool, ctypes.c_wchar_p]
    handle = kernel32.CreateMutexW(None, True, mutex_name)
    last_err = ctypes.get_last_error()
    if last_err == ERROR_ALREADY_EXISTS:
        if handle:
            kernel32.CloseHandle(ctypes.c_void_p(handle))
        return None, False
    return handle, True


def _release_mutex(handle: Any) -> None:
    if sys.platform != "win32" or not handle:
        return
    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.ReleaseMutex(ctypes.c_void_p(handle))
        kernel32.CloseHandle(ctypes.c_void_p(handle))
    except Exception:
        pass


def _pick_port(preferred: int) -> int:
    if preferred > 0:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            try:
                s.bind((DEFAULT_HOST, preferred))
                return preferred
            except OSError:
                pass
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind((DEFAULT_HOST, 0))
        return int(s.getsockname()[1])


def _wait_for_health(host: str, port: int, timeout_sec: float = 10.0) -> bool:
    deadline = time.time() + timeout_sec
    url = f"http://{host}:{port}/api/health"
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=0.5) as resp:
                if resp.status == 200:
                    return True
        except Exception:
            time.sleep(0.04)
    return False


def _read_instance_info(instance_path: Path) -> Optional[Dict[str, Any]]:
    if not instance_path.is_file():
        return None
    try:
        data = json.loads(instance_path.read_text(encoding="utf-8"))
        if isinstance(data, dict) and data.get("port") and data.get("token"):
            return data
    except Exception:
        pass
    return None


def _forward_to_primary(
    instance_path: Path,
    paths: list[str],
    preset: Optional[str],
    autostart: bool,
    timeout_sec: float = 30.0,
) -> bool:
    deadline = time.time() + timeout_sec
    while time.time() < deadline:
        info = _read_instance_info(instance_path)
        if info:
            port = int(info["port"])
            token = str(info["token"])
            url = f"http://{DEFAULT_HOST}:{port}/api/ingest"
            body = json.dumps(
                {
                    "paths": paths,
                    "preset": preset,
                    "autostart": autostart,
                    "focus": True,
                }
            ).encode("utf-8")
            req = urllib.request.Request(
                url,
                data=body,
                method="POST",
                headers={
                    "Content-Type": "application/json",
                    "X-QT-Token": token,
                },
            )
            try:
                with urllib.request.urlopen(req, timeout=5.0) as resp:
                    if resp.status == 200:
                        return True
            except Exception:
                pass
        time.sleep(random.uniform(0.04, 0.12))
    return False


def _write_instance_atomic(instance_path: Path, port: int, token: str) -> None:
    instance_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = instance_path.with_suffix(".tmp")
    payload = {"pid": os.getpid(), "port": port, "token": token}
    tmp.write_text(json.dumps(payload), encoding="utf-8")
    os.replace(str(tmp), str(instance_path))


def _remove_instance_if_mine(instance_path: Path) -> None:
    info = _read_instance_info(instance_path)
    if info and info.get("pid") == os.getpid():
        try:
            instance_path.unlink(missing_ok=True)
        except Exception:
            pass


def _ensure_std_streams(data_dir: Path) -> None:
    """Under pythonw.exe, sys.stdout and sys.stderr are None, which crashes uvicorn logging."""
    if sys.stdout is not None and sys.stderr is not None:
        return
    try:
        data_dir.mkdir(parents=True, exist_ok=True)
        log_file = open(data_dir / "launcher.log", "a", encoding="utf-8", buffering=1)
    except Exception:
        log_file = open(os.devnull, "w", encoding="utf-8")
    if sys.stdout is None:
        sys.stdout = log_file
    if sys.stderr is None:
        sys.stderr = log_file


def main() -> int:
    parser = argparse.ArgumentParser(description="Quick Transcode standalone launcher")
    parser.add_argument("paths", nargs="*", help="Video files or folders to transcode")
    parser.add_argument("--preset", default=None, help="Preset key override")
    parser.add_argument("--autostart", action="store_true", help="Automatically begin transcoding after batch window")
    parser.add_argument("--headless", action="store_true", help="Run API server without PyWebView window (for tests)")
    parser.add_argument("--data-dir", default=None, help="Override standalone data directory")
    parser.add_argument("--mutex-name", default=DEFAULT_MUTEX_NAME, help="Override single-instance mutex name")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT, help="Preferred loopback port (0 = ephemeral)")
    args = parser.parse_args()

    data_dir = get_data_dir(args.data_dir)
    _ensure_std_streams(data_dir)
    instance_path = data_dir / "instance.json"

    mutex_handle, is_primary = _acquire_mutex(args.mutex_name)
    if not is_primary:
        ok = _forward_to_primary(instance_path, args.paths, args.preset, args.autostart)
        return 0 if ok else 1

    server: Optional[uvicorn.Server] = None
    engine: Optional[QuickTranscodeEngine] = None
    try:
        # Remove any stale instance.json left behind by a previously crashed primary
        try:
            instance_path.unlink(missing_ok=True)
        except Exception:
            pass

        # Ensure the Windows Job Object is active before spawning any subprocesses
        get_job_guard()

        settings = SettingsStore(data_dir / "settings.json")
        ledger = HistoryLedger(data_dir / "quick_history.db")
        engine = QuickTranscodeEngine(ledger=ledger, settings=settings)
        atexit.register(engine.shutdown)

        auth_token = secrets.token_hex(16)
        port = _pick_port(args.port)

        window_ref: Dict[str, Any] = {"win": None}

        def focus_window() -> None:
            win = window_ref.get("win")
            if win is not None:
                try:
                    win.restore()
                except Exception:
                    pass
                try:
                    win.show()
                except Exception:
                    pass

        fastapi_app = create_app(engine=engine, auth_token=auth_token, focus_cb=focus_window)
        config = uvicorn.Config(
            fastapi_app,
            host=DEFAULT_HOST,
            port=port,
            backlog=2048,
            log_level="warning",
            log_config=None,
            access_log=False,
        )
        server = uvicorn.Server(config)
        server_thread = threading.Thread(target=server.run, daemon=True)
        server_thread.start()

        if not _wait_for_health(DEFAULT_HOST, port, timeout_sec=10.0):
            return 1

        _write_instance_atomic(instance_path, port, auth_token)

        if args.paths:
            engine.ingest_paths(args.paths, preset=args.preset, autostart=args.autostart)
        elif args.preset:
            settings.update({"preset": args.preset})

        if args.headless:
            print(json.dumps({"pid": os.getpid(), "port": port, "token": auth_token}), flush=True)
            stop_event = threading.Event()

            def _handle_sig(_signum: int, _frame: Any) -> None:
                stop_event.set()

            signal.signal(signal.SIGINT, _handle_sig)
            signal.signal(signal.SIGTERM, _handle_sig)
            while not stop_event.is_set():
                time.sleep(0.1)
        else:
            import webview

            if sys.platform == "win32":
                try:
                    ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("focuslooplabs.quicktranscode")
                except Exception:
                    pass

            ico_path = generate_app_icon(ICON_PATH)
            url = f"http://{DEFAULT_HOST}:{port}"
            win = webview.create_window(
                title="Quick Transcode",
                url=url,
                width=900,
                height=670,
                min_size=(740, 520),
                background_color="#0b0f19",
                text_select=False,
            )
            window_ref["win"] = win

            def _on_window_closing() -> None:
                if engine is not None:
                    engine.shutdown()

            try:
                win.events.closing += _on_window_closing
                win.events.closed += _on_window_closing
            except Exception:
                pass

            webview.start(icon=str(ico_path) if ico_path.exists() else None, debug=False)

        return 0
    except Exception:
        try:
            with open(data_dir / "launcher.log", "a", encoding="utf-8") as lf:
                lf.write(f"\n[{time.strftime('%Y-%m-%d %H:%M:%S')}] Unhandled crash:\n")
                lf.write(traceback.format_exc())
        except Exception:
            pass
        return 1
    finally:
        if engine is not None:
            try:
                engine.shutdown()
            except Exception:
                pass
        if server is not None:
            server.should_exit = True
        _remove_instance_if_mine(instance_path)
        _release_mutex(mutex_handle)
        get_job_guard().close()


if __name__ == "__main__":
    raise SystemExit(main())
