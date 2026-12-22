import os
import subprocess
import sys
import time
from pathlib import Path
from unittest.mock import patch

import pytest

QT_ROOT = Path(__file__).resolve().parent.parent
if str(QT_ROOT) not in sys.path:
    sys.path.insert(0, str(QT_ROOT))

from app.advisor import analyze_video_suitability, probe_video
from app.config import FFMPEG_PATH, FFPROBE_PATH, SettingsStore
from app.engine import QuickTranscodeEngine
from app.ledger import HistoryLedger
import psutil


def _make_test_clip(path: Path, filter_expr: str, vcodec: str, extra_args: list[str]) -> None:
    cmd = [
        FFMPEG_PATH,
        "-y",
        "-f", "lavfi",
        "-i", filter_expr,
        "-t", "2",
        "-c:v", vcodec,
        *extra_args,
        str(path),
    ]
    res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    assert res.returncode == 0, f"FFmpeg clip generation failed: {res.stderr}"


def _wait_for_queue_idle(engine: QuickTranscodeEngine, timeout_sec: float = 45.0) -> dict:
    deadline = time.time() + timeout_sec
    while time.time() < deadline:
        snap = engine.get_snapshot()
        summary = snap["summary"]
        if not summary["is_running"] and summary["pending"] == 0:
            return snap
        time.sleep(0.25)
    raise AssertionError("Timed out waiting for QuickTranscodeEngine queue to finish")


@pytest.mark.skipif(not FFMPEG_PATH, reason="FFmpeg binary not available")
def test_advisor_and_engine_zero_bloat_and_safe_trash(tmp_path: Path):
    high_clip = tmp_path / "high_bitrate_cam.mp4"
    compact_clip = tmp_path / "tiny_compact.mp4"

    # High bitrate H.264 testsrc2 (uncompressed-like bitrate -> huge savings)
    _make_test_clip(
        high_clip,
        "testsrc2=size=1280x720:rate=30",
        "libx264",
        ["-b:v", "18M", "-maxrate", "20M", "-bufsize", "4M", "-pix_fmt", "yuv420p"],
    )
    # Ultra-tiny already-compact HEVC clip with moving pattern (guaranteed bloat / <3% savings at CQ 22)
    _make_test_clip(
        compact_clip,
        "testsrc2=size=640x360:rate=24",
        "libx265",
        ["-b:v", "120k", "-maxrate", "140k", "-bufsize", "200k", "-pix_fmt", "yuv420p"],
    )

    probed_high = probe_video(high_clip)
    assert probed_high["has_video"] is True
    assert probed_high["width"] == 1280
    advice_high = analyze_video_suitability(
        codec=probed_high["codec"],
        width=probed_high["width"],
        height=probed_high["height"],
        duration_sec=probed_high["duration_sec"],
        size_bytes=high_clip.stat().st_size,
        reported_bitrate=probed_high["bitrate"],
        fps=probed_high["fps"],
    )
    assert advice_high["suitability"] == "high_savings"
    assert advice_high["is_recommended"] is True

    probed_low = probe_video(compact_clip)
    advice_low = analyze_video_suitability(
        codec=probed_low["codec"],
        width=probed_low["width"],
        height=probed_low["height"],
        duration_sec=probed_low["duration_sec"],
        size_bytes=compact_clip.stat().st_size,
        reported_bitrate=probed_low["bitrate"],
        fps=probed_low["fps"],
    )
    assert advice_low["suitability"] == "already_hevc"
    assert advice_low["is_recommended"] is False

    # Set distinct mtime to verify timestamp preservation
    old_mtime = time.time() - 86400
    os.utime(high_clip, (old_mtime, old_mtime))

    settings = SettingsStore(tmp_path / "settings.json")
    settings.update({"trash_originals": True, "preset": "nvenc_hq_10bit"})
    ledger = HistoryLedger(tmp_path / "quick_history.db")
    engine = QuickTranscodeEngine(ledger=ledger, settings=settings)

    trashed_paths = []

    def fake_send2trash(p: str) -> None:
        trashed_paths.append(Path(p).resolve())

    with patch("app.engine.send2trash", side_effect=fake_send2trash):
        added = engine.ingest_paths([str(high_clip), str(compact_clip)], autostart=False)
        assert len(added) == 2

        # Ensure _H265 files are ignored on ingest
        ignored_h265 = tmp_path / "already_H265.mp4"
        ignored_h265.write_bytes(b"fake")
        assert engine.ingest_paths([str(ignored_h265)], autostart=False) == []

        engine.start_queue()
        snap = _wait_for_queue_idle(engine)

    items_by_name = {it["filename"]: it for it in snap["items"]}

    high_res = items_by_name["high_bitrate_cam.mp4"]
    assert high_res["status"] == "completed", f"Unexpected high clip error: {high_res['error_msg']}"
    assert high_res["saved_bytes"] > 0
    assert high_res["trashed_original"] is True
    out_high = Path(high_res["output_path"])
    assert out_high.is_file()
    assert abs(out_high.stat().st_mtime - old_mtime) < 2.0

    compact_res = items_by_name["tiny_compact.mp4"]
    assert compact_res["status"] == "already_optimal"
    assert compact_res["trashed_original"] is False
    assert not (tmp_path / "tiny_compact_H265.mp4").exists()

    # Only the verified, space-saving original was sent to Recycle Bin
    assert trashed_paths == [high_clip.resolve()]

    stats = ledger.get_lifetime_stats()
    assert stats["total_count"] == 1
    assert stats["total_saved_bytes"] == high_res["saved_bytes"]


def test_direct_ffmpeg_bypasses_chocolatey_shim():
    if sys.platform == "win32" and Path(r"C:\ProgramData\chocolatey\lib\ffmpeg\tools\ffmpeg\bin\ffmpeg.exe").is_file():
        assert "\\chocolatey\\bin\\" not in FFMPEG_PATH.replace("/", "\\").lower()
        assert "\\chocolatey\\bin\\" not in FFPROBE_PATH.replace("/", "\\").lower()


@pytest.mark.skipif(not FFMPEG_PATH, reason="FFmpeg binary not available")
def test_after_queue_trash_and_manual_post_queue_recycle(tmp_path: Path):
    clip_a = tmp_path / "batch_a.mp4"
    clip_b = tmp_path / "batch_b.mp4"
    compact = tmp_path / "batch_compact.mp4"

    for c in (clip_a, clip_b):
        _make_test_clip(
            c,
            "testsrc2=size=1280x720:rate=30",
            "libx264",
            ["-b:v", "18M", "-maxrate", "20M", "-bufsize", "4M", "-pix_fmt", "yuv420p"],
        )
    _make_test_clip(
        compact,
        "testsrc2=size=640x360:rate=24",
        "libx265",
        ["-b:v", "120k", "-maxrate", "140k", "-bufsize", "200k", "-pix_fmt", "yuv420p"],
    )

    # 1) Automatic after_queue mode
    settings = SettingsStore(tmp_path / "settings_aq.json")
    settings.update({"trash_mode": "after_queue", "preset": "nvenc_hq_10bit"})
    ledger = HistoryLedger(tmp_path / "hist_aq.db")
    engine = QuickTranscodeEngine(ledger=ledger, settings=settings)

    trashed_events = []

    def fake_send2trash(p: str) -> None:
        # Verify batch_b is already completed before batch_a gets recycled
        snap_now = engine.get_snapshot()
        statuses = {it["filename"]: it["status"] for it in snap_now["items"]}
        trashed_events.append((Path(p).name, dict(statuses)))

    with patch("app.engine.send2trash", side_effect=fake_send2trash):
        engine.ingest_paths([str(clip_a), str(clip_b), str(compact)], autostart=False)
        engine.start_queue()
        snap = _wait_for_queue_idle(engine)

    # Allow post-queue trash step to finish
    deadline = time.time() + 5.0
    while time.time() < deadline and len(trashed_events) < 2:
        time.sleep(0.1)

    assert [name for name, _ in trashed_events] == ["batch_a.mp4", "batch_b.mp4"]
    # When first original was trashed, ALL items in the queue were already in final states
    first_statuses = trashed_events[0][1]
    assert first_statuses["batch_a.mp4"] == "completed"
    assert first_statuses["batch_b.mp4"] == "completed"
    assert first_statuses["batch_compact.mp4"] == "already_optimal"

    assert ledger.lookup(str(clip_a), clip_a.stat().st_size)["trashed_original"] == 1
    assert ledger.lookup(str(clip_b), clip_b.stat().st_size)["trashed_original"] == 1
    assert ledger.lookup(str(compact), compact.stat().st_size)["trashed_original"] == 0

    # 2) Keep mode + on-demand post-queue Recycle Originals button
    clip_c = tmp_path / "manual_c.mp4"
    _make_test_clip(
        clip_c,
        "testsrc2=size=1280x720:rate=30",
        "libx264",
        ["-b:v", "18M", "-maxrate", "20M", "-bufsize", "4M", "-pix_fmt", "yuv420p"],
    )
    settings2 = SettingsStore(tmp_path / "settings_keep.json")
    settings2.update({"trash_mode": "keep", "preset": "nvenc_hq_10bit"})
    ledger2 = HistoryLedger(tmp_path / "hist_keep.db")
    engine2 = QuickTranscodeEngine(ledger=ledger2, settings=settings2)

    engine2.ingest_paths([str(clip_c)], autostart=False)
    engine2.start_queue()
    snap2 = _wait_for_queue_idle(engine2)
    assert snap2["summary"]["untrashed_completed_count"] == 1
    assert snap2["summary"]["untrashed_completed_orig_bytes"] == clip_c.stat().st_size

    manual_trashed = []
    with patch("app.engine.send2trash", side_effect=lambda p: manual_trashed.append(Path(p).resolve())):
        res = engine2.trash_completed_originals()

    assert res["trashed_count"] == 1
    assert res["failed_count"] == 0
    assert manual_trashed == [clip_c.resolve()]
    snap2_after = engine2.get_snapshot()
    assert snap2_after["summary"]["untrashed_completed_count"] == 0
    assert ledger2.lookup(str(clip_c), clip_c.stat().st_size)["trashed_original"] == 1


@pytest.mark.skipif(not FFMPEG_PATH, reason="FFmpeg binary not available")
def test_pause_suspends_ffmpeg_and_shutdown_kills_cleanly(tmp_path: Path):
    # Longer 1080p clip + software x265 ensures FFmpeg stays active long enough to pause and kill
    clip = tmp_path / "long_clip.mp4"
    cmd = [
        FFMPEG_PATH,
        "-y",
        "-f", "lavfi",
        "-i", "testsrc2=size=1920x1080:rate=30",
        "-t", "6",
        "-c:v", "libx264",
        "-preset", "ultrafast",
        "-b:v", "15M",
        "-pix_fmt", "yuv420p",
        str(clip),
    ]
    res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    assert res.returncode == 0, res.stderr

    settings = SettingsStore(tmp_path / "settings_kill.json")
    settings.update({"preset": "cpu_x265_hq", "perf_mode": "stealth"})
    ledger = HistoryLedger(tmp_path / "hist_kill.db")
    engine = QuickTranscodeEngine(ledger=ledger, settings=settings)

    engine.ingest_paths([str(clip)], autostart=False)
    engine.start_queue()

    # Wait until FFmpeg process is actively running
    pid = None
    deadline = time.time() + 15.0
    while time.time() < deadline:
        job = engine._current_job
        if job and job.process and job.process.poll() is None:
            pid = job.process.pid
            break
        time.sleep(0.05)

    assert pid is not None, "FFmpeg process did not start in time"
    assert psutil.pid_exists(pid)

    # Pause must actually suspend the OS process
    engine.pause_queue()
    time.sleep(0.25)
    proc_status = psutil.Process(pid).status()
    assert proc_status == psutil.STATUS_STOPPED, f"Expected stopped/suspended FFmpeg, got {proc_status}"

    # Shutdown must kill the suspended process immediately and delete partial output
    engine.shutdown()
    kill_deadline = time.time() + 4.0
    while time.time() < kill_deadline and psutil.pid_exists(pid):
        time.sleep(0.1)

    assert not psutil.pid_exists(pid), f"Orphan FFmpeg PID {pid} survived shutdown"
    assert not (tmp_path / "long_clip_H265.mp4").exists(), "Partial _H265.mp4 output was not cleaned up"
