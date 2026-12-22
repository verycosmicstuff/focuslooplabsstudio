import json
import os
import shutil
import sys
import threading
from pathlib import Path
from typing import Any, Dict, Optional

APP_DIR = Path(__file__).resolve().parent.parent
UI_DIR = APP_DIR / "ui"
ICON_PATH = UI_DIR / "quick_transcode.ico"

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8769

VIDEO_EXTS = {
    ".mp4",
    ".mov",
    ".mkv",
    ".avi",
    ".m4v",
    ".webm",
    ".mts",
    ".m2ts",
    ".mpg",
    ".mpeg",
    ".wmv",
    ".ts",
    ".3gp",
    ".prores",
}

TRANSCODE_PROFILES: Dict[str, Dict[str, Any]] = {
    "nvenc_hq_10bit": {
        "name": "NVIDIA NVENC 10-Bit HQ (Recommended)",
        "short_name": "NVENC 10-Bit HQ",
        "desc": "Visually lossless HEVC/H.265 using RTX hardware encoder with 10-bit color preservation.",
        "vcodec": "hevc_nvenc",
        "params": [
            "-preset", "p6",
            "-tune", "hq",
            "-rc", "vbr",
            "-cq", "22",
            "-pix_fmt", "p010le",
            "-tag:v", "hvc1",
        ],
        "acodec": "copy",
    },
    "nvenc_compact": {
        "name": "NVIDIA NVENC Space Saver (CQ 26)",
        "short_name": "NVENC Space Saver",
        "desc": "Aggressive file size reduction (70-85% smaller) while retaining crisp 4K playback.",
        "vcodec": "hevc_nvenc",
        "params": [
            "-preset", "p5",
            "-rc", "vbr",
            "-cq", "26",
            "-pix_fmt", "p010le",
            "-tag:v", "hvc1",
        ],
        "acodec": "aac",
        "audio_bitrate": "192k",
    },
    "nvenc_lossless": {
        "name": "NVIDIA NVENC Ultra Master (CQ 18)",
        "short_name": "NVENC Ultra Master",
        "desc": "Pristine archival quality, near identical to original high bitrate camera footage.",
        "vcodec": "hevc_nvenc",
        "params": [
            "-preset", "p7",
            "-tune", "hq",
            "-rc", "vbr",
            "-cq", "18",
            "-pix_fmt", "p010le",
            "-tag:v", "hvc1",
        ],
        "acodec": "copy",
    },
    "cpu_x265_hq": {
        "name": "CPU libx265 (High Efficiency Software)",
        "short_name": "CPU x265 HQ",
        "desc": "Maximum compression efficiency using CPU cores when GPU NVENC is unavailable.",
        "vcodec": "libx265",
        "params": [
            "-crf", "22",
            "-preset", "medium",
            "-pix_fmt", "yuv420p10le",
            "-tag:v", "hvc1",
        ],
        "acodec": "copy",
    },
    "vt_hq_10bit": {
        "name": "Apple VideoToolbox 10-Bit HQ",
        "short_name": "VideoToolbox HQ",
        "desc": "Hardware-accelerated HEVC 10-bit using Apple Silicon Media Engine.",
        "vcodec": "hevc_videotoolbox",
        "params": ["-q:v", "65", "-pix_fmt", "p010le", "-tag:v", "hvc1"],
        "acodec": "copy",
    },
}

PERFORMANCE_MODES: Dict[str, Dict[str, Any]] = {
    "stealth": {
        "name": "Stealth",
        "desc": "Ultra low CPU & GPU priority, 2 threads max. Stays quiet in the background.",
        "os_priority": "IDLE",
        "cpu_threads": 2,
    },
    "balanced": {
        "name": "Balanced",
        "desc": "Below-normal priority with NVENC GPU acceleration. Smooth multitasking.",
        "os_priority": "BELOW_NORMAL",
        "cpu_threads": 4,
    },
    "turbo": {
        "name": "Turbo",
        "desc": "Normal priority & full CPU allocation for maximum batch throughput.",
        "os_priority": "NORMAL",
        "cpu_threads": 8,
    },
}


def get_data_dir(override: Optional[str] = None) -> Path:
    """Resolve and create the standalone data directory for Quick Transcode."""
    raw = override or os.environ.get("QUICK_TRANSCODE_DATA_DIR")
    if raw:
        p = Path(raw).resolve()
        p.mkdir(parents=True, exist_ok=True)
        return p

    local_data = APP_DIR / "data"
    try:
        local_data.mkdir(parents=True, exist_ok=True)
        probe_file = local_data / ".perm_check"
        probe_file.write_text("ok", encoding="utf-8")
        probe_file.unlink()
        return local_data
    except Exception:
        appdata = os.environ.get("LOCALAPPDATA") or os.environ.get("APPDATA") or str(Path.home())
        fallback = Path(appdata) / "QuickTranscode" / "data"
        fallback.mkdir(parents=True, exist_ok=True)
        return fallback


def _find_choco_real_binary(name: str) -> str:
    """Locate the real FFmpeg/FFprobe executable inside Chocolatey lib/, bypassing shim wrappers."""
    choco_direct = Path(r"C:\ProgramData\chocolatey\lib\ffmpeg\tools\ffmpeg\bin") / f"{name}.exe"
    if choco_direct.is_file():
        return str(choco_direct)

    choco_lib = Path(r"C:\ProgramData\chocolatey\lib")
    if choco_lib.is_dir():
        try:
            for pattern in (f"ffmpeg*/**/{name}.exe", f"ffmpeg*/tools/**/{name}.exe"):
                matches = sorted(choco_lib.glob(pattern))
                for match in matches:
                    if match.is_file():
                        return str(match)
        except Exception:
            pass
    return ""


def _is_choco_shim(path_str: str) -> bool:
    norm = str(path_str or "").replace("/", "\\").lower()
    return "\\chocolatey\\bin\\" in norm


def _resolve_binary(name: str) -> str:
    """Locate real ffmpeg or ffprobe from bundled bin/, PATH (bypassing Chocolatey shims), Chocolatey lib/, or WinGet."""
    for candidate in (APP_DIR / "bin" / name, APP_DIR / "bin" / f"{name}.exe"):
        if candidate.is_file():
            return str(candidate)

    found = shutil.which(name)
    if found:
        if sys.platform == "win32" and _is_choco_shim(found):
            real_choco = _find_choco_real_binary(name)
            if real_choco:
                return real_choco
        return found

    if sys.platform == "darwin":
        for mp in (
            Path(f"/opt/homebrew/bin/{name}"),
            Path(f"/usr/local/bin/{name}"),
            Path(f"/usr/bin/{name}"),
        ):
            if mp.is_file():
                return str(mp)

    real_choco = _find_choco_real_binary(name)
    if real_choco:
        return real_choco

    choco_bin = Path(rf"C:\ProgramData\chocolatey\bin\{name}.exe")
    if choco_bin.is_file():
        return str(choco_bin)

    winget_base = Path(os.environ.get("LOCALAPPDATA", "")) / "Microsoft" / "WinGet" / "Packages"
    if winget_base.is_dir():
        try:
            matches = list(winget_base.glob(f"**/{name}.exe"))
            if matches:
                return str(matches[0])
        except Exception:
            pass

    return ""


FFMPEG_PATH = _resolve_binary("ffmpeg")
FFPROBE_PATH = _resolve_binary("ffprobe")


VALID_TRASH_MODES = ("keep", "after_queue", "per_file")


class SettingsStore:
    """Thread-safe JSON persistence for Quick Transcode preferences."""

    DEFAULTS: Dict[str, Any] = {
        "preset": "nvenc_hq_10bit",
        "perf_mode": "balanced",
        "output_mode": "same_folder",
        "output_dir": "",
        "trash_mode": "keep",
        "trash_originals": False,
        "remember_trash_for_instant": False,
        "add_to_sendto": True,
        "add_to_start_menu": True,
        "raise_explorer_limit": True,
    }

    def __init__(self, settings_path: Path):
        self.path = Path(settings_path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._data = dict(self.DEFAULTS)
        self._load()

    def _load(self) -> None:
        with self._lock:
            if not self.path.is_file():
                self._save_locked()
                return
            try:
                loaded = json.loads(self.path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    merged = dict(self.DEFAULTS)
                    merged.update({k: v for k, v in loaded.items() if k in self.DEFAULTS})
                    if merged["preset"] not in TRANSCODE_PROFILES:
                        merged["preset"] = self.DEFAULTS["preset"]
                    if merged["perf_mode"] not in PERFORMANCE_MODES:
                        merged["perf_mode"] = self.DEFAULTS["perf_mode"]
                    if merged["output_mode"] not in ("same_folder", "custom_folder"):
                        merged["output_mode"] = "same_folder"

                    # Migrate legacy trash_originals boolean if trash_mode wasn't stored yet
                    if "trash_mode" not in loaded or merged["trash_mode"] not in VALID_TRASH_MODES:
                        merged["trash_mode"] = "after_queue" if bool(loaded.get("trash_originals")) else "keep"
                    merged["trash_originals"] = merged["trash_mode"] != "keep"

                    self._data = merged
            except Exception:
                self._data = dict(self.DEFAULTS)

    def _save_locked(self) -> None:
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self._data, indent=2), encoding="utf-8")
        os.replace(str(tmp), str(self.path))

    def get_all(self) -> Dict[str, Any]:
        with self._lock:
            return dict(self._data)

    def get(self, key: str, default: Any = None) -> Any:
        with self._lock:
            return self._data.get(key, default)

    def update(self, patch: Dict[str, Any]) -> Dict[str, Any]:
        with self._lock:
            # Handle legacy trash_originals boolean if trash_mode is not explicitly provided
            if "trash_originals" in patch and "trash_mode" not in patch:
                enabled = bool(patch["trash_originals"])
                self._data["trash_originals"] = enabled
                self._data["trash_mode"] = "per_file" if enabled else "keep"

            for k, v in patch.items():
                if k not in self.DEFAULTS:
                    continue
                if k == "preset" and v not in TRANSCODE_PROFILES:
                    continue
                if k == "perf_mode" and v not in PERFORMANCE_MODES:
                    continue
                if k == "output_mode" and v not in ("same_folder", "custom_folder"):
                    continue
                if k == "trash_mode":
                    if v not in VALID_TRASH_MODES:
                        continue
                    self._data["trash_mode"] = v
                    self._data["trash_originals"] = v != "keep"
                    continue
                if k == "trash_originals":
                    continue
                if k in (
                    "remember_trash_for_instant",
                    "add_to_sendto",
                    "add_to_start_menu",
                    "raise_explorer_limit",
                ):
                    v = bool(v)
                if k == "output_dir":
                    v = str(v or "").strip()
                self._data[k] = v
            self._save_locked()
            return dict(self._data)


def generate_app_icon(icon_path: Optional[Path] = None, force: bool = False) -> Path:
    """Generate a crisp multi-size dark theme .ico icon using Pillow."""
    target = Path(icon_path) if icon_path else ICON_PATH
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.is_file() and not force:
        return target

    from PIL import Image, ImageDraw

    size = 256
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)

    # Outer dark slate rounded card with subtle cyan rim
    pad = 10
    draw.rounded_rectangle(
        [pad, pad, size - pad, size - pad],
        radius=54,
        fill=(11, 15, 25, 255),
        outline=(6, 182, 212, 235),
        width=8,
    )

    # Inner dark panel
    draw.rounded_rectangle(
        [26, 26, size - 26, size - 26],
        radius=42,
        fill=(17, 24, 39, 255),
    )

    # Compression chevron + play arrow motif in cyan & emerald
    # Left compression chevrons (>)
    draw.line([(56, 86), (92, 128), (56, 170)], fill=(6, 182, 212, 255), width=16, joint="curve")
    # Center emerald play triangle
    draw.polygon([(112, 76), (186, 128), (112, 180)], fill=(16, 185, 129, 255))
    # Right compression vertical bar
    draw.rounded_rectangle([192, 78, 210, 178], radius=8, fill=(6, 182, 212, 255))

    icon_sizes = [(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)]
    img.save(str(target), format="ICO", sizes=icon_sizes)
    return target
