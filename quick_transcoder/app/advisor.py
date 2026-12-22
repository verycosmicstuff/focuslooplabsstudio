import json
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, Optional

from .config import FFPROBE_PATH
from .proc_guard import get_job_guard, kill_process_tree

CREATE_NO_WINDOW = 0x08000000 if sys.platform == "win32" else 0


def format_bitrate(bps: int) -> str:
    """Format bits-per-second into human-readable Mbps or kbps."""
    if not bps or bps <= 0:
        return "N/A"
    if bps >= 1_000_000:
        return f"{bps / 1_000_000:.1f} Mbps"
    return f"{bps / 1_000:.0f} kbps"


def _parse_fps(rate_str: Optional[str]) -> float:
    if not rate_str or rate_str in ("0/0", "N/A"):
        return 0.0
    try:
        if "/" in rate_str:
            num_s, den_s = rate_str.split("/", 1)
            num, den = float(num_s), float(den_s)
            return round(num / den, 2) if den > 0 else 0.0
        return round(float(rate_str), 2)
    except Exception:
        return 0.0


def probe_video(path: Path) -> Dict[str, Any]:
    """Run ffprobe JSON inspection on a video file and extract core stream metadata."""
    meta: Dict[str, Any] = {
        "codec": "",
        "width": 0,
        "height": 0,
        "duration_sec": 0.0,
        "bitrate": 0,
        "fps": 0.0,
        "pix_fmt": "",
        "audio_codec": "",
        "has_video": False,
    }
    if not FFPROBE_PATH:
        return meta

    cmd = [
        FFPROBE_PATH,
        "-v", "error",
        "-print_format", "json",
        "-show_format",
        "-show_streams",
        str(path),
    ]
    popen_kwargs: Dict[str, Any] = {
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "text": True,
    }
    if sys.platform == "win32":
        popen_kwargs["creationflags"] = CREATE_NO_WINDOW

    proc = None
    try:
        proc = subprocess.Popen(cmd, **popen_kwargs)
        get_job_guard().assign_process(proc)
        stdout, _stderr = proc.communicate(timeout=10)
        if proc.returncode != 0 or not stdout:
            return meta
        payload = json.loads(stdout)
    except subprocess.TimeoutExpired:
        if proc is not None:
            kill_process_tree(proc.pid, proc, wait_timeout=2.0)
        return meta
    except Exception:
        if proc is not None and proc.poll() is None:
            kill_process_tree(proc.pid, proc, wait_timeout=2.0)
        return meta

    fmt = payload.get("format") or {}
    streams = payload.get("streams") or []

    try:
        meta["duration_sec"] = float(fmt.get("duration") or 0.0)
    except Exception:
        meta["duration_sec"] = 0.0

    try:
        meta["bitrate"] = int(float(fmt.get("bit_rate") or 0))
    except Exception:
        meta["bitrate"] = 0

    for stream in streams:
        codec_type = stream.get("codec_type")
        if codec_type == "video" and not meta["has_video"]:
            meta["has_video"] = True
            meta["codec"] = str(stream.get("codec_name") or "").lower()
            meta["width"] = int(stream.get("width") or 0)
            meta["height"] = int(stream.get("height") or 0)
            meta["pix_fmt"] = str(stream.get("pix_fmt") or "")
            meta["fps"] = _parse_fps(stream.get("avg_frame_rate") or stream.get("r_frame_rate"))
            if not meta["duration_sec"]:
                try:
                    meta["duration_sec"] = float(stream.get("duration") or 0.0)
                except Exception:
                    pass
            if not meta["bitrate"]:
                try:
                    meta["bitrate"] = int(float(stream.get("bit_rate") or 0))
                except Exception:
                    pass
        elif codec_type == "audio" and not meta["audio_codec"]:
            meta["audio_codec"] = str(stream.get("codec_name") or "").lower()

    return meta


def analyze_video_suitability(
    codec: Optional[str],
    width: int,
    height: int,
    duration_sec: float,
    size_bytes: int,
    reported_bitrate: int = 0,
    fps: float = 0.0,
) -> Dict[str, Any]:
    """Evaluate whether transcoding to H.265 will yield meaningful space savings."""
    effective_bitrate = reported_bitrate or 0
    if effective_bitrate <= 0 and duration_sec > 0 and size_bytes > 0:
        effective_bitrate = int((size_bytes * 8) / duration_sec)

    norm_codec = (codec or "").lower().strip()
    norm_width = width or 1920
    norm_height = height or 1080
    pixels = norm_width * norm_height

    if pixels >= 3840 * 1800 or norm_width >= 3200:
        res_label = "4K"
        target_bitrate = 18_000_000
        bloat_threshold = 14_000_000
        high_savings_threshold = 40_000_000
    elif pixels >= 2560 * 1200 or norm_width >= 2400:
        res_label = "1440p"
        target_bitrate = 10_000_000
        bloat_threshold = 8_000_000
        high_savings_threshold = 22_000_000
    elif pixels >= 1600 * 900 or norm_width >= 1600:
        res_label = "1080p"
        target_bitrate = 5_000_000
        bloat_threshold = 3_800_000
        high_savings_threshold = 12_000_000
    elif pixels >= 1000 * 600 or norm_width >= 1000:
        res_label = "720p"
        target_bitrate = 2_500_000
        bloat_threshold = 2_000_000
        high_savings_threshold = 6_000_000
    else:
        res_label = "SD"
        target_bitrate = 1_200_000
        bloat_threshold = 950_000
        high_savings_threshold = 3_000_000

    bitrate_str = format_bitrate(effective_bitrate)

    if any(k in norm_codec for k in ("prores", "dnxhd", "mjpeg", "cineform", "raw")):
        est_pct = 80
        return {
            "effective_bitrate": effective_bitrate,
            "bitrate_formatted": bitrate_str,
            "res_label": res_label,
            "suitability": "high_savings",
            "suitability_label": "High Savings (~80%)",
            "suitability_color": "var(--accent-emerald)",
            "est_savings_pct": est_pct,
            "est_savings_bytes": int(size_bytes * 0.80),
            "is_recommended": True,
            "explanation": "Uncompressed or ProRes footage. Converting to H.265 reclaims ~80% space without visible loss.",
        }

    if any(k in norm_codec for k in ("hevc", "h265", "av1", "vp9")):
        if effective_bitrate >= high_savings_threshold * 2:
            est_pct = min(85, max(30, int((1.0 - (target_bitrate / effective_bitrate)) * 100)))
            return {
                "effective_bitrate": effective_bitrate,
                "bitrate_formatted": bitrate_str,
                "res_label": res_label,
                "suitability": "high_savings",
                "suitability_label": f"Camera HEVC (~{est_pct}%)",
                "suitability_color": "var(--accent-emerald)",
                "est_savings_pct": est_pct,
                "est_savings_bytes": int(size_bytes * (est_pct / 100.0)),
                "is_recommended": True,
                "explanation": f"High-bitrate camera HEVC ({bitrate_str}). Can compress cleanly to delivery HEVC.",
            }
        return {
            "effective_bitrate": effective_bitrate,
            "bitrate_formatted": bitrate_str,
            "res_label": res_label,
            "suitability": "already_hevc",
            "suitability_label": "Already H.265",
            "suitability_color": "var(--accent-blue)",
            "est_savings_pct": 0,
            "est_savings_bytes": 0,
            "is_recommended": False,
            "explanation": f"Already {norm_codec.upper()} at {bitrate_str}. Zero-Bloat guard will protect against pointless re-encoding.",
        }

    if 0 < effective_bitrate <= bloat_threshold:
        return {
            "effective_bitrate": effective_bitrate,
            "bitrate_formatted": bitrate_str,
            "res_label": res_label,
            "suitability": "already_compact",
            "suitability_label": "Already Compact (Bloat Risk)",
            "suitability_color": "var(--accent-rose)",
            "est_savings_pct": 0,
            "est_savings_bytes": 0,
            "is_recommended": False,
            "explanation": f"Bitrate ({bitrate_str}) is below target H.265 ({format_bitrate(target_bitrate)}). Zero-Bloat guard will keep original if <3% saved.",
        }

    if 0 < effective_bitrate < high_savings_threshold:
        est_pct = min(50, max(20, int((1.0 - (target_bitrate / effective_bitrate)) * 100)))
        return {
            "effective_bitrate": effective_bitrate,
            "bitrate_formatted": bitrate_str,
            "res_label": res_label,
            "suitability": "moderate_savings",
            "suitability_label": f"Moderate (~{est_pct}%)",
            "suitability_color": "var(--accent-amber)",
            "est_savings_pct": est_pct,
            "est_savings_bytes": int(size_bytes * (est_pct / 100.0)),
            "is_recommended": True,
            "explanation": f"Moderate bitrate {res_label} clip ({bitrate_str}). Expected reduction: ~{est_pct}%.",
        }

    if effective_bitrate >= high_savings_threshold:
        est_pct = min(85, max(50, int((1.0 - (target_bitrate / effective_bitrate)) * 100)))
        return {
            "effective_bitrate": effective_bitrate,
            "bitrate_formatted": bitrate_str,
            "res_label": res_label,
            "suitability": "high_savings",
            "suitability_label": f"High Savings (~{est_pct}%)",
            "suitability_color": "var(--accent-emerald)",
            "est_savings_pct": est_pct,
            "est_savings_bytes": int(size_bytes * (est_pct / 100.0)),
            "is_recommended": True,
            "explanation": f"High-bitrate footage ({bitrate_str}). Excellent candidate for ~{est_pct}% reduction.",
        }

    return {
        "effective_bitrate": 0,
        "bitrate_formatted": "Unknown",
        "res_label": res_label,
        "suitability": "moderate_savings",
        "suitability_label": "Standard (~40%)",
        "suitability_color": "var(--accent-amber)",
        "est_savings_pct": 40,
        "est_savings_bytes": int(size_bytes * 0.40),
        "is_recommended": True,
        "explanation": "Bitrate unavailable. Standard ~40% reduction estimated.",
    }
