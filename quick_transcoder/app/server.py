import os
import secrets
import subprocess
import sys
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.trustedhost import TrustedHostMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from .config import (
    FFMPEG_PATH,
    FFPROBE_PATH,
    PERFORMANCE_MODES,
    TRANSCODE_PROFILES,
    UI_DIR,
    VIDEO_EXTS,
)
from .engine import QuickTranscodeEngine
from .shell_integration import get_shell_status, install_context_menu, uninstall_context_menu


class IngestPayload(BaseModel):
    paths: List[str] = []
    preset: Optional[str] = None
    autostart: bool = False
    focus: bool = True


class SettingsPayload(BaseModel):
    preset: Optional[str] = None
    perf_mode: Optional[str] = None
    output_mode: Optional[str] = None
    output_dir: Optional[str] = None
    trash_mode: Optional[str] = None
    trash_originals: Optional[bool] = None
    remember_trash_for_instant: Optional[bool] = None
    add_to_sendto: Optional[bool] = None
    add_to_start_menu: Optional[bool] = None
    raise_explorer_limit: Optional[bool] = None


class ControlPayload(BaseModel):
    action: str
    item_id: Optional[int] = None


class OpenLocationPayload(BaseModel):
    path: str


class ShellInstallPayload(BaseModel):
    include_sendto: bool = True
    include_start_menu: bool = True
    raise_explorer_limit: bool = True


class PickFolderPayload(BaseModel):
    mode: str = "output"  # "output" or "ingest"


def create_app(
    engine: QuickTranscodeEngine,
    auth_token: str,
    focus_cb: Optional[Callable[[], None]] = None,
) -> FastAPI:
    app = FastAPI(title="Quick Transcode", version="1.0.0")

    app.add_middleware(
        TrustedHostMiddleware,
        allowed_hosts=["127.0.0.1", "localhost", "testserver"],
    )

    @app.get("/api/health")
    def health() -> Dict[str, Any]:
        return {
            "status": "ok",
            "app": "quick_transcode",
            "pid": os.getpid(),
            "ffmpeg_ready": bool(FFMPEG_PATH),
            "ffprobe_ready": bool(FFPROBE_PATH),
        }

    @app.post("/api/ingest")
    def ingest(payload: IngestPayload, request: Request) -> Dict[str, Any]:
        supplied = request.headers.get("X-QT-Token")
        if supplied is not None:
            if not secrets.compare_digest(supplied, auth_token):
                raise HTTPException(status_code=403, detail="Invalid IPC token")
        else:
            client_host = request.client.host if request.client else ""
            if client_host not in ("127.0.0.1", "::1", "testclient", "localhost"):
                raise HTTPException(status_code=403, detail="Missing IPC token")

        added = engine.ingest_paths(
            payload.paths,
            preset=payload.preset,
            autostart=payload.autostart,
        )
        if payload.focus and focus_cb:
            try:
                focus_cb()
            except Exception:
                pass
        return {"status": "ok", "added_count": len(added), "added": added}

    @app.get("/api/state")
    def get_state() -> Dict[str, Any]:
        snap = engine.get_snapshot()
        snap["profiles"] = TRANSCODE_PROFILES
        snap["performance_modes"] = PERFORMANCE_MODES
        snap["shell_status"] = get_shell_status()
        snap["ffmpeg_ready"] = bool(FFMPEG_PATH)
        snap["ffprobe_ready"] = bool(FFPROBE_PATH)
        return snap

    @app.post("/api/settings")
    def update_settings(payload: SettingsPayload) -> Dict[str, Any]:
        patch = {k: v for k, v in payload.model_dump().items() if v is not None}
        if patch.get("output_mode") == "custom_folder":
            out_dir = patch.get("output_dir") or engine.settings.get("output_dir", "")
            if out_dir and not Path(out_dir).exists():
                raise HTTPException(status_code=400, detail="Selected output folder does not exist")
        updated = engine.settings.update(patch)
        engine.apply_settings_to_queue(patch)
        return {"status": "ok", "settings": updated}

    @app.post("/api/control")
    def control(payload: ControlPayload) -> Dict[str, Any]:
        act = payload.action
        iid = payload.item_id
        if act == "start":
            engine.start_queue()
        elif act == "pause":
            engine.pause_queue()
        elif act == "resume":
            engine.resume_queue()
        elif act == "pause_job" and iid is not None:
            engine.pause_job(iid)
        elif act == "resume_job" and iid is not None:
            engine.resume_job(iid)
        elif act == "cancel_job" and iid is not None:
            engine.cancel_job(iid)
        elif act == "retry_job" and iid is not None:
            engine.retry_job(iid)
        elif act == "remove_job" and iid is not None:
            engine.remove_job(iid)
        elif act == "clear_finished":
            engine.clear_finished()
        elif act == "clear_all":
            engine.clear_all()
        elif act == "trash_completed_originals":
            res = engine.trash_completed_originals()
            return {"status": "ok", **res}
        elif act == "trash_job_original" and iid is not None:
            res = engine.trash_completed_originals(item_id=iid)
            return {"status": "ok", **res}
        else:
            raise HTTPException(status_code=400, detail=f"Unsupported control action: {act}")
        return {"status": "ok"}

    @app.post("/api/pick_files")
    def pick_files() -> Dict[str, Any]:
        import tkinter as tk
        from tkinter import filedialog

        ext_glob = ";".join(f"*{ext}" for ext in sorted(VIDEO_EXTS))
        try:
            root = tk.Tk()
            root.withdraw()
            root.attributes("-topmost", True)
            selected = filedialog.askopenfilenames(
                title="Select Video Files to Transcode",
                filetypes=[
                    ("Video Files", ext_glob),
                    ("All Files", "*.*"),
                ],
                master=root,
            )
            root.destroy()
            paths = [str(Path(p).resolve()) for p in selected] if selected else []
            added = engine.ingest_paths(paths, autostart=False) if paths else []
            return {"selected": bool(paths), "count": len(added), "paths": paths}
        except Exception as exc:
            return {"selected": False, "count": 0, "error": str(exc)}

    @app.post("/api/pick_folder")
    def pick_folder(payload: Optional[PickFolderPayload] = None) -> Dict[str, Any]:
        import tkinter as tk
        from tkinter import filedialog

        mode = payload.mode if payload else "output"
        title = (
            "Select Folder of Videos to Transcode"
            if mode == "ingest"
            else "Select Custom Output Folder for _H265.mp4"
        )
        try:
            root = tk.Tk()
            root.withdraw()
            root.attributes("-topmost", True)
            chosen = filedialog.askdirectory(title=title, master=root)
            root.destroy()
            if not chosen:
                return {"selected": False, "path": ""}
            resolved = str(Path(chosen).resolve())
            if mode == "ingest":
                added = engine.ingest_paths([resolved], autostart=False)
                return {"selected": True, "path": resolved, "added_count": len(added)}
            updated = engine.settings.update({"output_mode": "custom_folder", "output_dir": resolved})
            engine.apply_settings_to_queue({"output_mode": "custom_folder", "output_dir": resolved})
            return {"selected": True, "path": resolved, "settings": updated}
        except Exception as exc:
            return {"selected": False, "path": "", "error": str(exc)}

    @app.post("/api/open_location")
    def open_location(payload: OpenLocationPayload) -> Dict[str, Any]:
        target = Path(payload.path)
        if not target.exists():
            if target.parent.exists():
                target = target.parent
            else:
                raise HTTPException(status_code=404, detail="Path not found on disk")

        if sys.platform == "win32":
            if target.is_file():
                subprocess.Popen(["explorer", "/select,", str(target.resolve())])
            else:
                subprocess.Popen(["explorer", str(target.resolve())])
        elif sys.platform == "darwin":
            subprocess.Popen(["open", "-R", str(target.resolve())])
        return {"status": "ok"}

    @app.get("/api/shell/status")
    def shell_status() -> Dict[str, Any]:
        return get_shell_status()

    @app.post("/api/shell/install")
    def shell_install(payload: Optional[ShellInstallPayload] = None) -> Dict[str, Any]:
        include_sendto = payload.include_sendto if payload else bool(engine.settings.get("add_to_sendto", True))
        include_start_menu = (
            payload.include_start_menu if payload else bool(engine.settings.get("add_to_start_menu", True))
        )
        raise_explorer_limit = (
            payload.raise_explorer_limit if payload else bool(engine.settings.get("raise_explorer_limit", True))
        )
        engine.settings.update(
            {
                "add_to_sendto": include_sendto,
                "add_to_start_menu": include_start_menu,
                "raise_explorer_limit": raise_explorer_limit,
            }
        )
        return install_context_menu(
            include_sendto=include_sendto,
            include_start_menu=include_start_menu,
            raise_explorer_limit=raise_explorer_limit,
        )

    @app.post("/api/shell/uninstall")
    def shell_uninstall() -> Dict[str, Any]:
        return uninstall_context_menu()

    @app.get("/")
    def index():
        return FileResponse(str(UI_DIR / "index.html"))

    if UI_DIR.is_dir():
        app.mount("/ui", StaticFiles(directory=str(UI_DIR)), name="ui")

    return app
