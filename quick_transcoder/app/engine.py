import collections
import os
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

import psutil
from send2trash import send2trash

from .advisor import analyze_video_suitability, probe_video
from .config import (
    FFMPEG_PATH,
    PERFORMANCE_MODES,
    TRANSCODE_PROFILES,
    VALID_TRASH_MODES,
    VIDEO_EXTS,
    SettingsStore,
)
from .ledger import HistoryLedger
from .proc_guard import (
    get_job_guard,
    kill_process_tree,
    resume_process_tree,
    suspend_process_tree,
)

BELOW_NORMAL_PRIORITY_CLASS = 0x00004000
IDLE_PRIORITY_CLASS = 0x00000040
CREATE_NO_WINDOW = 0x08000000


@dataclass
class QueueItem:
    id: int
    source_path: str
    filename: str
    folder_path: str
    output_path: str
    profile: str
    original_size: int
    converted_size: int = 0
    saved_bytes: int = 0
    status: str = "probing"  # probing, ready, pending, transcoding, paused, completed, already_optimal, failed, cancelled
    progress: float = 0.0
    fps: float = 0.0
    speed: str = ""
    error_msg: str = ""
    trashed_original: bool = False
    trash_when_done: bool = False
    trash_mode: str = "keep"  # keep, after_queue, per_file
    previously_transcoded: bool = False
    previous_note: str = ""
    probe_meta: Dict[str, Any] = field(default_factory=dict)
    src_duration_sec: float = 0.0

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "source_path": self.source_path,
            "filename": self.filename,
            "folder_path": self.folder_path,
            "output_path": self.output_path,
            "profile": self.profile,
            "profile_name": TRANSCODE_PROFILES.get(self.profile, {}).get("short_name", self.profile),
            "original_size": self.original_size,
            "converted_size": self.converted_size,
            "saved_bytes": self.saved_bytes,
            "status": self.status,
            "progress": self.progress,
            "fps": self.fps,
            "speed": self.speed,
            "error_msg": self.error_msg,
            "trashed_original": self.trashed_original,
            "trash_when_done": self.trash_when_done,
            "trash_mode": self.trash_mode,
            "previously_transcoded": self.previously_transcoded,
            "previous_note": self.previous_note,
            "probe_meta": dict(self.probe_meta),
            "src_duration_sec": self.src_duration_sec,
        }


def compute_output_path(source_path: Path, output_mode: str, output_dir: str) -> Path:
    """Compute collision-safe _H265.mp4 output path without overwriting source."""
    stem = source_path.stem
    if output_mode == "custom_folder" and output_dir:
        dest_dir = Path(output_dir).resolve()
    else:
        dest_dir = source_path.parent

    candidate = dest_dir / f"{stem}_H265.mp4"
    if candidate.resolve() == source_path.resolve():
        candidate = dest_dir / f"{stem}_compressed_H265.mp4"
    return candidate


class QuickTranscodeJob:
    """Executes a single FFmpeg transcode with progress monitoring and 5-point verification."""

    def __init__(
        self,
        item: QueueItem,
        perf_mode: str,
        trash_checker: Callable[[QueueItem], bool],
        update_cb: Callable[[int, Dict[str, Any]], None],
        ledger: HistoryLedger,
    ):
        self.item = item
        self.perf_mode = perf_mode
        self.trash_checker = trash_checker
        self.update_cb = update_cb
        self.ledger = ledger

        self.process: Optional[subprocess.Popen] = None
        self._proc_lock = threading.Lock()
        self.is_paused = False
        self.is_cancelled = False
        self._did_fallback = False

    def pause(self) -> None:
        with self._proc_lock:
            self.is_paused = True
            proc = self.process
        if proc and proc.poll() is None:
            suspend_process_tree(proc.pid)
        self.update_cb(self.item.id, {"status": "paused", "fps": 0.0, "speed": "0x"})

    def resume(self) -> None:
        with self._proc_lock:
            self.is_paused = False
            proc = self.process
        if proc and proc.poll() is None:
            resume_process_tree(proc.pid)
        self.update_cb(self.item.id, {"status": "transcoding"})

    def cancel(self) -> None:
        with self._proc_lock:
            self.is_cancelled = True
            self.is_paused = False
            proc = self.process
        if proc and proc.poll() is None:
            kill_process_tree(proc.pid, popen_proc=proc, wait_timeout=3.0)

    def run(self) -> None:
        src = Path(self.item.source_path)
        out = Path(self.item.output_path)

        if self.is_cancelled:
            self.update_cb(self.item.id, {"status": "cancelled", "fps": 0.0, "speed": ""})
            return

        if not FFMPEG_PATH or not os.path.isfile(FFMPEG_PATH):
            self.update_cb(self.item.id, {"status": "failed", "error_msg": "FFmpeg executable not found"})
            return
        if not src.is_file():
            self.update_cb(self.item.id, {"status": "failed", "error_msg": "Source video file no longer exists"})
            return

        profile_key = self.item.profile
        if sys.platform == "darwin" and (profile_key.startswith("nvenc_") or profile_key not in TRANSCODE_PROFILES):
            profile_key = "vt_hq_10bit"
        default_key = "vt_hq_10bit" if sys.platform == "darwin" else "nvenc_hq_10bit"
        profile = TRANSCODE_PROFILES.get(profile_key, TRANSCODE_PROFILES[default_key])
        perf = PERFORMANCE_MODES.get(self.perf_mode, PERFORMANCE_MODES["balanced"])

        out.parent.mkdir(parents=True, exist_ok=True)
        orig_stat = src.stat()
        orig_size = orig_stat.st_size
        orig_mtime = orig_stat.st_mtime

        src_duration = self.item.src_duration_sec
        if src_duration <= 0 and not self.is_cancelled:
            probed = probe_video(src)
            src_duration = float(probed.get("duration_sec") or 0.0)
            if src_duration > 0:
                self.update_cb(self.item.id, {"src_duration_sec": src_duration})

        if self.is_cancelled:
            self.update_cb(self.item.id, {"status": "cancelled", "fps": 0.0, "speed": ""})
            return

        self._execute_ffmpeg(src, out, profile_key, profile, perf, orig_size, orig_mtime, src_duration)

    def _execute_ffmpeg(
        self,
        src: Path,
        out: Path,
        profile_key: str,
        profile: Dict[str, Any],
        perf: Dict[str, Any],
        orig_size: int,
        orig_mtime: float,
        src_duration: float,
    ) -> None:
        cmd = [
            FFMPEG_PATH,
            "-y",
            "-nostats",
            "-loglevel", "error",
            "-i", str(src),
            "-c:v", profile["vcodec"],
        ]
        cmd.extend(profile["params"])

        if profile["acodec"] == "copy":
            cmd.extend(["-c:a", "copy"])
        else:
            cmd.extend(["-c:a", "aac", "-b:a", profile.get("audio_bitrate", "192k")])

        cmd.extend([
            "-map_metadata", "0",
            "-movflags", "+use_metadata_tags+faststart",
            "-threads", str(perf["cpu_threads"]),
            "-progress", "pipe:1",
            str(out),
        ])

        popen_kwargs: Dict[str, Any] = {
            "stdout": subprocess.PIPE,
            "stderr": subprocess.PIPE,
            "text": True,
            "bufsize": 1,
        }
        if sys.platform == "win32":
            flags = CREATE_NO_WINDOW
            if perf["os_priority"] == "IDLE":
                flags |= IDLE_PRIORITY_CLASS
            elif perf["os_priority"] == "BELOW_NORMAL":
                flags |= BELOW_NORMAL_PRIORITY_CLASS
            popen_kwargs["creationflags"] = flags

        # Never launch FFmpeg while paused or already cancelled
        while self.is_paused and not self.is_cancelled:
            time.sleep(0.15)

        if self.is_cancelled:
            self._cleanup_output(out)
            self.update_cb(self.item.id, {"status": "cancelled", "fps": 0.0, "speed": ""})
            return

        proc: Optional[subprocess.Popen] = None
        try:
            proc = subprocess.Popen(cmd, **popen_kwargs)
            get_job_guard().assign_process(proc)

            with self._proc_lock:
                self.process = proc
                cancelled_now = self.is_cancelled
                paused_now = self.is_paused

            if cancelled_now:
                kill_process_tree(proc.pid, popen_proc=proc, wait_timeout=3.0)
                self._cleanup_output(out)
                self.update_cb(self.item.id, {"status": "cancelled", "fps": 0.0, "speed": ""})
                return

            if sys.platform != "win32" and perf.get("os_priority") in ("IDLE", "BELOW_NORMAL"):
                try:
                    psutil.Process(proc.pid).nice(10 if perf["os_priority"] == "BELOW_NORMAL" else 19)
                except Exception:
                    pass

            if paused_now:
                suspend_process_tree(proc.pid)
                self.update_cb(self.item.id, {"status": "paused", "fps": 0.0, "speed": "0x"})
            else:
                self.update_cb(self.item.id, {"status": "transcoding", "progress": 0.0, "error_msg": ""})

            stderr_lines: collections.deque = collections.deque(maxlen=40)

            def _drain_stderr() -> None:
                try:
                    if proc and proc.stderr:
                        for err_line in proc.stderr:
                            stderr_lines.append(err_line)
                except Exception:
                    pass

            stderr_thread = threading.Thread(target=_drain_stderr, daemon=True)
            stderr_thread.start()

            last_emit = 0.0
            cur_progress = 0.0
            cur_speed = ""
            cur_fps = 0.0

            if proc.stdout:
                for raw_line in proc.stdout:
                    if self.is_cancelled:
                        break
                    while self.is_paused and not self.is_cancelled:
                        time.sleep(0.2)
                    if self.is_cancelled:
                        break

                    line = raw_line.strip()
                    if not line or "=" not in line:
                        continue

                    key, val = line.split("=", 1)
                    val = val.strip()

                    if key in ("out_time_ms", "out_time_us"):
                        try:
                            cur_sec = int(val) / 1_000_000.0
                            if src_duration > 0:
                                cur_progress = min(99.9, round((cur_sec / src_duration) * 100.0, 1))
                        except Exception:
                            pass
                    elif key == "speed":
                        cur_speed = val
                    elif key == "fps":
                        try:
                            cur_fps = float(val)
                        except Exception:
                            pass

                    now = time.time()
                    if not self.is_paused and (now - last_emit >= 0.35):
                        last_emit = now
                        self.update_cb(
                            self.item.id,
                            {"progress": cur_progress, "speed": cur_speed, "fps": cur_fps},
                        )

            if self.is_cancelled:
                if proc.poll() is None:
                    kill_process_tree(proc.pid, popen_proc=proc, wait_timeout=3.0)
                else:
                    try:
                        proc.wait(timeout=2.0)
                    except Exception:
                        pass
                stderr_thread.join(timeout=1.0)
                self._cleanup_output(out)
                self.update_cb(self.item.id, {"status": "cancelled", "fps": 0.0, "speed": ""})
                return

            proc.wait()
            stderr_thread.join(timeout=1.0)

            if self.is_cancelled:
                self._cleanup_output(out)
                self.update_cb(self.item.id, {"status": "cancelled", "fps": 0.0, "speed": ""})
                return

            # Check 1: Non-zero return code (fallback from hardware NVENC/VT to CPU libx265 once)
            if proc.returncode != 0:
                err_msg = "".join(stderr_lines).strip()
                if profile.get("vcodec") in ("hevc_nvenc", "hevc_videotoolbox") and not self._did_fallback:
                    self._did_fallback = True
                    self._cleanup_output(out)
                    cpu_profile = TRANSCODE_PROFILES["cpu_x265_hq"]
                    self._execute_ffmpeg(src, out, "cpu_x265_hq", cpu_profile, perf, orig_size, orig_mtime, src_duration)
                    return

                self._cleanup_output(out)
                self.update_cb(
                    self.item.id,
                    {"status": "failed", "error_msg": f"FFmpeg error: {err_msg[-260:]}" if err_msg else "FFmpeg exited with error"},
                )
                return

            # Checks 2 & 3: Output exists > 1KB, ffprobe validates video stream & duration match
            verified, verify_err = self._verify_output(out, src_duration)
            if not verified:
                if profile.get("vcodec") in ("hevc_nvenc", "hevc_videotoolbox") and not self._did_fallback:
                    self._did_fallback = True
                    self._cleanup_output(out)
                    cpu_profile = TRANSCODE_PROFILES["cpu_x265_hq"]
                    self._execute_ffmpeg(src, out, "cpu_x265_hq", cpu_profile, perf, orig_size, orig_mtime, src_duration)
                    return

                self._cleanup_output(out)
                self.update_cb(self.item.id, {"status": "failed", "error_msg": verify_err})
                return

            # Check 4: Preserve original timestamps
            try:
                os.utime(str(out), (orig_mtime, orig_mtime))
            except Exception:
                pass

            conv_size = out.stat().st_size

            # Check 5: Zero-Bloat Guarantee (<3% savings or bloated output -> discard output, keep original)
            if conv_size >= orig_size:
                bloat_mb = (conv_size - orig_size) / (1024 * 1024)
                self._cleanup_output(out)
                reason = f"Original already smaller (+{bloat_mb:.1f} MB bloat prevented). Kept original."
                self.ledger.record(
                    source_path=str(src),
                    filename=src.name,
                    original_size=orig_size,
                    converted_size=conv_size,
                    saved_bytes=0,
                    profile=profile_key,
                    output_path="",
                    status="already_optimal",
                    trashed_original=False,
                )
                self.update_cb(
                    self.item.id,
                    {
                        "status": "already_optimal",
                        "progress": 100.0,
                        "converted_size": conv_size,
                        "saved_bytes": 0,
                        "fps": 0.0,
                        "speed": "",
                        "error_msg": reason,
                        "trashed_original": False,
                    },
                )
                return

            saved_bytes = orig_size - conv_size
            if saved_bytes < (orig_size * 0.03):
                saved_mb = saved_bytes / (1024 * 1024)
                self._cleanup_output(out)
                reason = f"Negligible savings (<3%, {saved_mb:.1f} MB). Kept original."
                self.ledger.record(
                    source_path=str(src),
                    filename=src.name,
                    original_size=orig_size,
                    converted_size=conv_size,
                    saved_bytes=0,
                    profile=profile_key,
                    output_path="",
                    status="already_optimal",
                    trashed_original=False,
                )
                self.update_cb(
                    self.item.id,
                    {
                        "status": "already_optimal",
                        "progress": 100.0,
                        "converted_size": conv_size,
                        "saved_bytes": 0,
                        "fps": 0.0,
                        "speed": "",
                        "error_msg": reason,
                        "trashed_original": False,
                    },
                )
                return

            # All 5 checks passed with >= 3% space savings.
            # Optionally move verified original to Windows Recycle Bin.
            trashed = False
            trash_err = ""
            if self.trash_checker(self.item):
                try:
                    send2trash(str(src))
                    trashed = True
                except Exception as exc:
                    trash_err = f"Compressed OK, but Recycle Bin move failed: {exc}"

            self.ledger.record(
                source_path=str(src),
                filename=src.name,
                original_size=orig_size,
                converted_size=conv_size,
                saved_bytes=saved_bytes,
                profile=profile_key,
                output_path=str(out),
                status="completed",
                trashed_original=trashed,
            )

            self.update_cb(
                self.item.id,
                {
                    "status": "completed",
                    "progress": 100.0,
                    "original_size": orig_size,
                    "converted_size": conv_size,
                    "saved_bytes": saved_bytes,
                    "fps": 0.0,
                    "speed": "",
                    "trashed_original": trashed,
                    "error_msg": trash_err,
                },
            )
        except Exception as exc:
            if proc is not None and proc.poll() is None:
                kill_process_tree(proc.pid, popen_proc=proc, wait_timeout=3.0)
            self._cleanup_output(out)
            self.update_cb(self.item.id, {"status": "failed", "error_msg": str(exc)})
        finally:
            with self._proc_lock:
                if self.process is proc:
                    self.process = None

    @staticmethod
    def _verify_output(out: Path, src_duration: float) -> tuple[bool, str]:
        if not out.exists() or out.stat().st_size <= 1024:
            return False, "Output file missing or smaller than 1 KB"

        probed = probe_video(out)
        if not probed.get("has_video"):
            return False, "Output verification failed: no valid video stream found"

        out_duration = float(probed.get("duration_sec") or 0.0)
        if src_duration > 0 and out_duration > 0:
            if abs(out_duration - src_duration) > 1.5:
                return False, f"Duration mismatch (source {src_duration:.1f}s vs output {out_duration:.1f}s)"
        return True, ""

    @staticmethod
    def _cleanup_output(out: Path) -> None:
        if out.exists():
            try:
                out.unlink()
            except Exception:
                pass


class QuickTranscodeEngine:
    """Standalone batch queue, metadata prober, and NVENC worker coordinator."""

    def __init__(self, ledger: HistoryLedger, settings: SettingsStore):
        self.ledger = ledger
        self.settings = settings

        self._lock = threading.RLock()
        self._items: Dict[int, QueueItem] = {}
        self._order: List[int] = []
        self._next_id = 1

        self._current_job: Optional[QuickTranscodeJob] = None
        self._is_running = False
        self._is_paused = False
        self._shutting_down = False
        self._worker_gen = 0
        self._autostart_timer: Optional[threading.Timer] = None
        self._probe_pool = ThreadPoolExecutor(max_workers=4)

    def ingest_paths(
        self,
        paths: List[str],
        preset: Optional[str] = None,
        autostart: bool = False,
    ) -> List[Dict[str, Any]]:
        """Expand files/folders, queue unique video items, probe metadata, and optionally debounce-autostart."""
        if self._shutting_down:
            return []

        cfg = self.settings.get_all()
        chosen_preset = preset if (preset and preset in TRANSCODE_PROFILES) else cfg["preset"]

        if preset and preset in TRANSCODE_PROFILES:
            self.settings.update({"preset": preset})

        cfg_trash_mode = cfg.get("trash_mode", "keep")
        if cfg_trash_mode not in VALID_TRASH_MODES:
            cfg_trash_mode = "keep"

        if autostart:
            trash_mode_default = cfg_trash_mode if cfg.get("remember_trash_for_instant") else "keep"
        else:
            trash_mode_default = cfg_trash_mode

        discovered: List[Path] = []
        seen_resolved: set[str] = set()

        for raw in paths:
            if not raw:
                continue
            p = Path(str(raw).strip().strip('"'))
            if not p.exists():
                continue
            if p.is_dir():
                for root, _, filenames in os.walk(str(p)):
                    for fname in sorted(filenames):
                        candidate = Path(root) / fname
                        if candidate.suffix.lower() in VIDEO_EXTS and not candidate.stem.lower().endswith("_h265"):
                            res = str(candidate.resolve())
                            if res.lower() not in seen_resolved:
                                seen_resolved.add(res.lower())
                                discovered.append(candidate.resolve())
            elif p.is_file():
                if p.suffix.lower() in VIDEO_EXTS and not p.stem.lower().endswith("_h265"):
                    res = str(p.resolve())
                    if res.lower() not in seen_resolved:
                        seen_resolved.add(res.lower())
                        discovered.append(p.resolve())

        added_items: List[QueueItem] = []
        with self._lock:
            active_paths = {
                Path(it.source_path).resolve().as_posix().lower()
                for it in self._items.values()
                if it.status not in ("failed", "cancelled")
            }

            auto_queue = autostart or (self._is_running and not self._is_paused)
            initial_status = "pending" if auto_queue else "ready"

            for src_path in discovered:
                norm_key = src_path.as_posix().lower()
                if norm_key in active_paths:
                    continue
                active_paths.add(norm_key)

                try:
                    size_bytes = src_path.stat().st_size
                except Exception:
                    continue

                out_path = compute_output_path(src_path, cfg["output_mode"], cfg["output_dir"])
                item_id = self._next_id
                self._next_id += 1

                item = QueueItem(
                    id=item_id,
                    source_path=str(src_path),
                    filename=src_path.name,
                    folder_path=str(src_path.parent),
                    output_path=str(out_path),
                    profile=chosen_preset,
                    original_size=size_bytes,
                    status=initial_status,
                    trash_when_done=(trash_mode_default != "keep"),
                    trash_mode=trash_mode_default,
                )
                self._items[item_id] = item
                self._order.append(item_id)
                added_items.append(item)

        for item in added_items:
            if not self._shutting_down:
                try:
                    self._probe_pool.submit(self._probe_item, item.id)
                except RuntimeError:
                    pass

        if autostart and discovered and not self._shutting_down:
            self._schedule_autostart()

        return [it.to_dict() for it in added_items]

    def _schedule_autostart(self) -> None:
        with self._lock:
            if self._shutting_down:
                return
            if self._autostart_timer is not None:
                self._autostart_timer.cancel()
            timer = threading.Timer(1.2, self._trigger_autostart)
            timer.daemon = True
            self._autostart_timer = timer
            timer.start()

    def _trigger_autostart(self) -> None:
        with self._lock:
            self._autostart_timer = None
            if self._shutting_down:
                return
        self.start_queue()

    def _probe_item(self, item_id: int) -> None:
        with self._lock:
            item = self._items.get(item_id)
            if not item:
                return
            src = Path(item.source_path)
            size_bytes = item.original_size

        probed = probe_video(src)
        advice = analyze_video_suitability(
            codec=probed.get("codec"),
            width=probed.get("width") or 0,
            height=probed.get("height") or 0,
            duration_sec=probed.get("duration_sec") or 0.0,
            size_bytes=size_bytes,
            reported_bitrate=probed.get("bitrate") or 0,
            fps=probed.get("fps") or 0.0,
        )
        hist = self.ledger.lookup(str(src), size_bytes)

        meta = {
            "codec": (probed.get("codec") or "").upper() or "VIDEO",
            "width": probed.get("width") or 0,
            "height": probed.get("height") or 0,
            "fps": probed.get("fps") or 0.0,
            "duration_sec": probed.get("duration_sec") or 0.0,
            **advice,
        }

        with self._lock:
            current = self._items.get(item_id)
            if not current:
                return
            current.probe_meta = meta
            current.src_duration_sec = float(probed.get("duration_sec") or 0.0)
            if hist:
                current.previously_transcoded = True
                current.previous_note = f"Previously {hist['status']} ({hist['profile']})"
            if current.status == "probing":
                current.status = "ready"

    def _update_item(self, item_id: int, fields: Dict[str, Any]) -> None:
        with self._lock:
            item = self._items.get(item_id)
            if not item:
                return
            for k, v in fields.items():
                if hasattr(item, k):
                    setattr(item, k, v)

    def _should_trash_per_file(self, item: QueueItem) -> bool:
        with self._lock:
            live = self._items.get(item.id)
            if live:
                return live.trash_mode == "per_file"
        return self.settings.get("trash_mode", "keep") == "per_file"

    def apply_settings_to_queue(self, patch: Dict[str, Any]) -> None:
        """Apply changed preset, output destination, or trash mode to queue items."""
        cfg = self.settings.get_all()
        new_trash_mode = cfg.get("trash_mode", "keep")
        with self._lock:
            for item in self._items.values():
                if item.status in ("probing", "ready", "pending"):
                    if "preset" in patch:
                        item.profile = cfg["preset"]
                    if "output_mode" in patch or "output_dir" in patch:
                        item.output_path = str(
                            compute_output_path(Path(item.source_path), cfg["output_mode"], cfg["output_dir"])
                        )
                if "trash_mode" in patch or "trash_originals" in patch:
                    if item.status in ("probing", "ready", "pending", "transcoding", "paused"):
                        item.trash_mode = new_trash_mode
                        item.trash_when_done = new_trash_mode != "keep"
                    elif item.status == "completed" and not item.trashed_original and self._is_running:
                        if new_trash_mode in ("keep", "after_queue"):
                            item.trash_mode = new_trash_mode
                            item.trash_when_done = new_trash_mode != "keep"

    def start_queue(self) -> None:
        with self._lock:
            if self._shutting_down:
                return
            for item in self._items.values():
                if item.status in ("probing", "ready"):
                    item.status = "pending"
            self._is_paused = False
            if self._current_job and self._current_job.is_paused:
                self._current_job.resume()
            if not self._is_running:
                self._is_running = True
                gen = self._worker_gen
                threading.Thread(target=self._worker_loop, args=(gen,), daemon=True).start()

    def pause_queue(self) -> None:
        with self._lock:
            self._is_paused = True
            if self._current_job:
                self._current_job.pause()

    def resume_queue(self) -> None:
        self.start_queue()

    def pause_job(self, item_id: int) -> None:
        with self._lock:
            if self._current_job and self._current_job.item.id == item_id:
                self._current_job.pause()
                self._is_paused = True
            elif item_id in self._items and self._items[item_id].status == "pending":
                self._items[item_id].status = "paused"

    def resume_job(self, item_id: int) -> None:
        with self._lock:
            if self._current_job and self._current_job.item.id == item_id:
                self._current_job.resume()
                self._is_paused = False
                return
            item = self._items.get(item_id)
            if item and item.status in ("paused", "ready"):
                item.status = "pending"
                item.error_msg = ""
        self.start_queue()

    def cancel_job(self, item_id: int) -> None:
        with self._lock:
            if self._current_job and self._current_job.item.id == item_id:
                self._current_job.cancel()
                return
            item = self._items.get(item_id)
            if item and item.status in ("probing", "ready", "pending", "paused"):
                item.status = "cancelled"
                item.fps = 0.0
                item.speed = ""

    def retry_job(self, item_id: int) -> None:
        with self._lock:
            item = self._items.get(item_id)
            if not item or item.status in ("transcoding",):
                return
            cfg = self.settings.get_all()
            item.profile = cfg["preset"]
            item.output_path = str(compute_output_path(Path(item.source_path), cfg["output_mode"], cfg["output_dir"]))
            item.status = "pending"
            item.progress = 0.0
            item.fps = 0.0
            item.speed = ""
            item.error_msg = ""
            item.saved_bytes = 0
            item.converted_size = 0
            item.trashed_original = False
            item.trash_mode = cfg.get("trash_mode", "keep")
            item.trash_when_done = item.trash_mode != "keep"
        self.start_queue()

    def remove_job(self, item_id: int) -> None:
        with self._lock:
            if self._current_job and self._current_job.item.id == item_id:
                self._current_job.cancel()
            self._items.pop(item_id, None)
            self._order = [oid for oid in self._order if oid != item_id]

    def clear_finished(self) -> None:
        with self._lock:
            done_ids = {
                iid
                for iid, it in self._items.items()
                if it.status in ("completed", "already_optimal", "failed", "cancelled")
            }
            for iid in done_ids:
                self._items.pop(iid, None)
            self._order = [oid for oid in self._order if oid not in done_ids]

    def clear_all(self) -> None:
        job_to_cancel: Optional[QuickTranscodeJob] = None
        with self._lock:
            self._worker_gen += 1
            if self._autostart_timer is not None:
                self._autostart_timer.cancel()
                self._autostart_timer = None
            if self._current_job:
                job_to_cancel = self._current_job
                self._current_job = None
            self._is_running = False
            self._is_paused = False
            self._items.clear()
            self._order.clear()
        if job_to_cancel is not None:
            job_to_cancel.cancel()

    def shutdown(self) -> None:
        """Immediately stop all active FFmpeg encodes, timers, and probe workers on app close."""
        job_to_cancel: Optional[QuickTranscodeJob] = None
        partial_out: Optional[Path] = None
        with self._lock:
            self._shutting_down = True
            self._worker_gen += 1
            if self._autostart_timer is not None:
                self._autostart_timer.cancel()
                self._autostart_timer = None
            if self._current_job:
                job_to_cancel = self._current_job
                partial_out = Path(job_to_cancel.item.output_path)
                self._current_job = None
            self._is_running = False
            self._is_paused = False

        if job_to_cancel is not None:
            job_to_cancel.cancel()
            if partial_out is not None and partial_out.exists():
                try:
                    # Only remove partial output if job didn't already finish cleanly
                    if job_to_cancel.item.status != "completed":
                        partial_out.unlink()
                except Exception:
                    pass

        try:
            self._probe_pool.shutdown(wait=False, cancel_futures=True)
        except Exception:
            pass

    def trash_completed_originals(self, item_id: Optional[int] = None) -> Dict[str, Any]:
        """Safely move verified completed originals to Windows Recycle Bin (batch or single item)."""
        candidates: List[tuple[int, Path, Path, int]] = []
        with self._lock:
            if item_id is not None:
                target_items = [self._items[item_id]] if item_id in self._items else []
            else:
                target_items = [self._items[iid] for iid in self._order if iid in self._items]

            for it in target_items:
                if it.status == "completed" and not it.trashed_original and it.saved_bytes > 0 and it.output_path:
                    candidates.append((it.id, Path(it.source_path), Path(it.output_path), it.original_size))

        trashed_count = 0
        reclaimed_orig_bytes = 0
        failed_count = 0
        errors: List[str] = []

        for iid, src, out, orig_size in candidates:
            if not out.is_file() or out.stat().st_size <= 1024:
                failed_count += 1
                msg = "Skipped Recycle Bin: verified _H265 output not found on disk."
                errors.append(f"{src.name}: {msg}")
                self._update_item(iid, {"error_msg": msg})
                continue

            if not src.is_file():
                # Already gone from disk
                self._update_item(iid, {"trashed_original": True, "error_msg": ""})
                self.ledger.mark_trashed(str(src), orig_size)
                trashed_count += 1
                continue

            try:
                send2trash(str(src))
                self._update_item(iid, {"trashed_original": True, "error_msg": ""})
                self.ledger.mark_trashed(str(src), orig_size)
                trashed_count += 1
                reclaimed_orig_bytes += orig_size
            except Exception as exc:
                failed_count += 1
                msg = f"Recycle Bin move failed: {exc}"
                errors.append(f"{src.name}: {msg}")
                self._update_item(iid, {"error_msg": msg})

        return {
            "trashed_count": trashed_count,
            "reclaimed_orig_bytes": reclaimed_orig_bytes,
            "failed_count": failed_count,
            "errors": errors,
        }

    def _run_after_queue_trash(self) -> None:
        """Move verified completed originals tagged with trash_mode='after_queue' to Recycle Bin."""
        candidates: List[tuple[int, Path, Path, int]] = []
        with self._lock:
            if self._shutting_down:
                return
            for iid in self._order:
                it = self._items.get(iid)
                if (
                    it
                    and it.status == "completed"
                    and not it.trashed_original
                    and it.trash_mode == "after_queue"
                    and it.saved_bytes > 0
                    and it.output_path
                ):
                    candidates.append((it.id, Path(it.source_path), Path(it.output_path), it.original_size))

        for iid, src, out, orig_size in candidates:
            if self._shutting_down:
                break
            if not out.is_file() or out.stat().st_size <= 1024:
                self._update_item(iid, {"error_msg": "Skipped Recycle Bin: verified _H265 output missing."})
                continue
            if not src.is_file():
                continue
            try:
                send2trash(str(src))
                self._update_item(iid, {"trashed_original": True, "error_msg": ""})
                self.ledger.mark_trashed(str(src), orig_size)
            except Exception as exc:
                self._update_item(iid, {"error_msg": f"Compressed OK, but Recycle Bin move failed: {exc}"})

    def _worker_loop(self, gen: int) -> None:
        had_cancel = False
        while True:
            while True:
                with self._lock:
                    if self._shutting_down or self._worker_gen != gen:
                        return
                    if not self._is_paused:
                        break
                time.sleep(0.2)

            next_item: Optional[QueueItem] = None
            perf_mode = self.settings.get("perf_mode", "balanced")

            with self._lock:
                if self._shutting_down or self._worker_gen != gen:
                    return
                for iid in self._order:
                    candidate = self._items.get(iid)
                    if candidate and candidate.status == "pending":
                        next_item = candidate
                        break

                if not next_item:
                    has_paused_items = any(it.status == "paused" for it in self._items.values())
                    should_run_post_trash = not had_cancel and not has_paused_items and not self._is_paused
                    self._is_running = False
                    self._current_job = None
                    break

                job = QuickTranscodeJob(
                    item=next_item,
                    perf_mode=perf_mode,
                    trash_checker=self._should_trash_per_file,
                    update_cb=self._update_item,
                    ledger=self.ledger,
                )
                self._current_job = job

            job.run()

            if job.is_cancelled:
                had_cancel = True

            with self._lock:
                if self._current_job is job:
                    self._current_job = None

            if self._shutting_down or self._worker_gen != gen:
                return

            time.sleep(0.15)

        if should_run_post_trash and not self._shutting_down and self._worker_gen == gen:
            self._run_after_queue_trash()

    def get_snapshot(self) -> Dict[str, Any]:
        """Return full thread-safe UI state snapshot."""
        with self._lock:
            items = [self._items[iid].to_dict() for iid in self._order if iid in self._items]
            total = len(items)
            completed = sum(1 for it in items if it["status"] == "completed")
            optimal = sum(1 for it in items if it["status"] == "already_optimal")
            failed = sum(1 for it in items if it["status"] == "failed")
            pending = sum(1 for it in items if it["status"] in ("pending", "ready", "probing"))
            active = next((it for it in items if it["status"] in ("transcoding", "paused")), None)

            total_orig = sum(it["original_size"] for it in items)
            actual_saved = sum(it["saved_bytes"] for it in items if it["status"] == "completed")
            est_remaining_saved = sum(
                int((it["probe_meta"] or {}).get("est_savings_bytes", 0))
                for it in items
                if it["status"] in ("probing", "ready", "pending", "transcoding", "paused")
            )

            if total == 0:
                overall_progress = 0.0
            else:
                weighted = sum(
                    100.0
                    if it["status"] in ("completed", "already_optimal", "failed", "cancelled")
                    else (it["progress"] if it["status"] in ("transcoding", "paused") else 0.0)
                    for it in items
                )
                overall_progress = round(weighted / total, 1)

            any_trash_enabled = any(
                it["trash_mode"] != "keep"
                for it in items
                if it["status"] in ("probing", "ready", "pending", "transcoding", "paused")
            )
            any_trash_after_queue = any(
                it["trash_mode"] == "after_queue" and not it["trashed_original"]
                for it in items
                if it["status"] in ("probing", "ready", "pending", "transcoding", "paused", "completed")
            )
            any_trash_per_file = any(
                it["trash_mode"] == "per_file"
                for it in items
                if it["status"] in ("probing", "ready", "pending", "transcoding", "paused")
            )
            untrashed_completed = [
                it
                for it in items
                if it["status"] == "completed" and not it["trashed_original"] and it["saved_bytes"] > 0
            ]
            untrashed_completed_count = len(untrashed_completed)
            untrashed_completed_orig_bytes = sum(it["original_size"] for it in untrashed_completed)

            summary = {
                "total": total,
                "completed": completed,
                "already_optimal": optimal,
                "failed": failed,
                "pending": pending,
                "has_active": active is not None,
                "active_job": active,
                "is_running": self._is_running,
                "is_paused": self._is_paused,
                "overall_progress": overall_progress,
                "total_orig_bytes": total_orig,
                "actual_saved_bytes": actual_saved,
                "est_saved_bytes": actual_saved + est_remaining_saved,
                "any_trash_enabled": any_trash_enabled,
                "any_trash_after_queue": any_trash_after_queue,
                "any_trash_per_file": any_trash_per_file,
                "untrashed_completed_count": untrashed_completed_count,
                "untrashed_completed_orig_bytes": untrashed_completed_orig_bytes,
            }

        return {
            "items": items,
            "summary": summary,
            "settings": self.settings.get_all(),
            "lifetime": self.ledger.get_lifetime_stats(),
        }
