import os
import sys
import time
import json
import hashlib
import subprocess
import threading
from pathlib import Path
from typing import Optional, List, Dict, Any
from fastapi import FastAPI, HTTPException, BackgroundTasks, Request, UploadFile, File, Form, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.trustedhost import TrustedHostMiddleware
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
import psutil
from PIL import Image
import asyncio

import src.config
from src.config import (
    BASE_DIR, DATA_DIR, THUMBNAILS_DIR, FACES_DIR, PERFORMANCE_MODES, DEFAULT_PORT, DEFAULT_HOST,
    RAW_EXTS, PHOTO_EXTS, VIDEO_EXTS, ALL_MEDIA_EXTS, shard_path, resolve_cache_path
)
from src.core.jobs import job_manager
from src.core.db import get_db, init_db, db_transaction
from src.core.models import (
    SourceCreate, SourceExclusionsUpdate, SourceUpdate, CullingAction, TranscodeRequest,
    OrganizeRule, FileTagsUpdate, FileNotesUpdate, BatchTagAction,
    FaceScanRequest, PersonRenameRequest, PersonMergeRequest, FaceAssignRequest,
    SemanticSearchRequest, SemanticSimilarRequest, ScriptMatchRequest, SemanticIndexRequest
)
from src.analyzer.face_engine import face_engine
try:
    from src.analyzer.semantic_engine import semantic_engine
except Exception as _sem_err:
    semantic_engine = None
from src.core.tag_manager import TagManager
from src.core.logger import get_logger, LOG_FILE, LOGS_DIR
from src.core.session import get_session_state, save_session_state, record_last_task
from src.scanner.indexer import SourceIndexer
from src.scanner.meta_extractor import generate_thumbnail
from src.scanner.volume import (
    get_or_create_volume_uuid, read_volume_uuid, verify_volume_match,
    update_source_mount_path, find_source_by_volume_uuid
)
from src.analyzer.culler import CullingEngine, compute_blur_score
from src.analyzer.deduper import DuplicateDetector
from src.transcoder.engine import transcode_queue, TRANSCODE_PROFILES
from src.transcoder.handbrake import HandBrakeBridge
from src.sync.tracker import SyncTracker
from src.sync.doctor import backup_doctor
from src.organizer.manager import FileOrganizer
from src.analyzer.video_advisor import analyze_video_suitability, format_bitrate
from src.proofing.watermarker import (
    watermark_manager, generate_watermark_preview, process_single_image, open_image_source
)
from src.proofing.contact_sheet import (
    generate_contact_sheet_package, parse_client_selects,
    resolve_selects_against_directory_or_db, execute_selects_export
)
from src.proofing.presets import get_all_presets, save_preset, delete_preset

logger = get_logger("api")

app = FastAPI(title="Focusloop Labs Backend", version="2.2.0")

app.add_middleware(
    TrustedHostMiddleware,
    allowed_hosts=["127.0.0.1", "localhost", "testserver"]
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "http://127.0.0.1:8765",
        "http://localhost:8765",
        "http://127.0.0.1",
        "http://localhost",
        "app://focusloop",
    ],
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "DELETE", "OPTIONS"],
    allow_headers=["*"],
)

def is_allowed_path(p: Path) -> bool:
    """Verifies that a target path resolves inside registered library sources, DATA_DIR, UI assets, or is an indexed file."""
    try:
        resolved = p.resolve()
        conn = get_db()
        cursor = conn.cursor()
        cursor.execute("SELECT path, alternate_paths FROM sources")
        allowed_roots = [DATA_DIR.resolve(), BASE_DIR.resolve() / "ui", BASE_DIR.resolve() / "tests"]
        for row in cursor.fetchall():
            if row["path"]:
                allowed_roots.append(Path(row["path"]).resolve())
            if row["alternate_paths"]:
                try:
                    import json
                    for alt in json.loads(row["alternate_paths"] or "[]"):
                        if alt:
                            allowed_roots.append(Path(alt).resolve())
                except Exception:
                    pass
        for root in allowed_roots:
            if resolved == root or root in resolved.parents:
                return True
        cursor.execute("SELECT id FROM files WHERE abs_path = ?", (str(resolved),))
        if cursor.fetchone():
            return True
        return False
    except Exception:
        return False

@app.middleware("http")
async def log_requests(request: Request, call_next):
    is_poll = request.url.path in ("/api/health", "/api/proofing/batch_status", "/api/transcodes/queue")
    if not is_poll:
        logger.info(f"{request.method} {request.url.path}")
    try:
        response = await call_next(request)
        if response.status_code >= 400 and not is_poll:
            logger.warning(f"{request.method} {request.url.path} -> status {response.status_code}")
        return response
    except Exception as e:
        logger.exception(f"Unhandled error handling {request.method} {request.url.path}: {e}")
        raise

# In-memory scan states
scan_progress = {}
active_indexers: Dict[int, Any] = {}

@app.on_event("startup")
def on_startup():
    init_db()

@app.get("/api/health")
def health():
    return {
        "status": "online",
        "performance_mode": transcode_queue.perf_mode,
        "handbrake": HandBrakeBridge.get_info()
    }

# ----------------- SOURCES & STORAGE -----------------

@app.get("/api/sources")
def list_sources():
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM sources ORDER BY id ASC")
    sources = [dict(r) for r in cursor.fetchall()]

    for s in sources:
        try:
            s["excluded_paths"] = json.loads(s.get("excluded_paths") or "[]")
        except Exception:
            s["excluded_paths"] = []

        try:
            s["alternate_paths"] = json.loads(s.get("alternate_paths") or "[]")
        except Exception:
            s["alternate_paths"] = []

        current_p = Path(s["path"])
        vol_uuid = s.get("volume_uuid")
        alternate_paths = s["alternate_paths"]

        # If current primary path is offline, probe alternate paths
        if not current_p.exists():
            for alt_p_str in alternate_paths:
                alt_p = Path(alt_p_str)
                if alt_p.exists():
                    if not vol_uuid or verify_volume_match(alt_p, vol_uuid):
                        logger.info(f"Source {s['id']} offline at '{s['path']}'; switching to active alias '{alt_p_str}'")
                        update_source_mount_path(s["id"], alt_p_str)
                        s["path"] = alt_p_str
                        current_p = alt_p
                        break
        else:
            # If current active path is a network/UNC path, but a direct local path in alternates is online, switch to local for speed
            if s["path"].startswith("\\\\"):
                for alt_p_str in alternate_paths:
                    if not alt_p_str.startswith("\\\\"):
                        alt_p = Path(alt_p_str)
                        if alt_p.exists() and (not vol_uuid or verify_volume_match(alt_p, vol_uuid)):
                            logger.info(f"Source {s['id']} local mount '{alt_p_str}' is online; upgrading from UNC '{s['path']}'")
                            update_source_mount_path(s["id"], alt_p_str)
                            s["path"] = alt_p_str
                            current_p = alt_p
                            break

        # Get live capacity if possible
        try:
            if current_p.exists():
                usage = psutil.disk_usage(str(current_p))
                s["total_bytes"] = usage.total
                s["free_bytes"] = usage.free
                s["is_online"] = True
            else:
                s["is_online"] = False
        except Exception:
            s["is_online"] = False

        # File stats
        cursor.execute("""
            SELECT COUNT(*) as count, COALESCE(SUM(size_bytes), 0) as total_size
            FROM files WHERE source_id = ? AND status = 'active'
        """, (s["id"],))
        stats = cursor.fetchone()
        s["file_count"] = stats["count"]
        s["total_media_size"] = stats["total_size"]

        # Active scan status & live count
        indexer = active_indexers.get(s["id"])
        prog = scan_progress.get(s["id"], {})
        if indexer and indexer.is_running:
            if indexer.is_paused:
                s["scan_status"] = "paused"
            else:
                s["scan_status"] = "scanning"
            s["live_scanned_count"] = prog.get("scanned_count") or prog.get("scanned") or getattr(indexer, "scanned_count", 0)
        else:
            s["scan_status"] = "idle"
            s["live_scanned_count"] = prog.get("scanned_count") or prog.get("scanned") or 0

    return sources

@app.post("/api/sources")
def add_source(data: SourceCreate):
    p = Path(data.path).resolve()
    if not p.exists():
        raise HTTPException(status_code=400, detail="Path does not exist on this computer")

    conn = get_db()
    cursor = conn.cursor()

    # 1. Check for existing volume fingerprint on disk
    existing_vol_uuid = read_volume_uuid(p)
    if existing_vol_uuid:
        cursor.execute("SELECT * FROM sources WHERE volume_uuid = ?", (existing_vol_uuid,))
        matched_source = cursor.fetchone()
        if matched_source:
            src_id = matched_source["id"]
            logger.info(f"Recognized existing volume {existing_vol_uuid} for source {src_id} at '{p}'")

            curr_active = Path(matched_source["path"])
            is_curr_online = curr_active.exists()
            is_new_local = not str(p).startswith("\\\\")
            is_curr_network = str(curr_active).startswith("\\\\")
            should_switch = (not is_curr_online) or (is_new_local and is_curr_network)

            if should_switch:
                update_source_mount_path(src_id, str(p))
            else:
                try:
                    alts = json.loads(matched_source["alternate_paths"] or "[]")
                except Exception:
                    alts = []
                alt_set = {str(Path(a).resolve()).lower(): str(Path(a).resolve()) for a in alts if a}
                alt_set[str(p).lower()] = str(p)
                with db_transaction() as tx:
                    tx.execute("UPDATE sources SET alternate_paths = ? WHERE id = ?", (json.dumps(list(alt_set.values())), src_id))

            return {
                "id": src_id,
                "status": "alias_linked",
                "message": f"Volume recognized as '{matched_source['label']}'! Linked '{str(p)}' as an alternate mount path."
            }

    # 2. Check if this exact path is already registered under any source
    cursor.execute("SELECT id, label FROM sources WHERE LOWER(path) = LOWER(?)", (str(p),))
    existing_path_row = cursor.fetchone()
    if existing_path_row:
        return {
            "id": existing_path_row["id"],
            "status": "already_registered",
            "message": f"Source '{existing_path_row['label']}' is already registered at this path."
        }

    # 3. New source: stamp or retrieve volume UUID
    vol_uuid = get_or_create_volume_uuid(p, label=data.label)

    try:
        usage = psutil.disk_usage(str(p))
        total_b = usage.total
        free_b = usage.free
    except Exception:
        total_b = 0
        free_b = 0

    try:
        alts = [str(p)]
        with db_transaction() as tx:
            tx_cur = tx.cursor()
            tx_cur.execute("""
                INSERT INTO sources (path, label, drive_type, total_bytes, free_bytes, is_online, excluded_paths, volume_uuid, alternate_paths)
                VALUES (?, ?, ?, ?, ?, 1, ?, ?, ?)
            """, (
                str(p), data.label, data.drive_type or "LOCAL",
                total_b, free_b, json.dumps(data.excluded_paths or []),
                vol_uuid, json.dumps(alts)
            ))
            new_id = tx_cur.lastrowid
        return {"id": new_id, "status": "created", "message": "Source registered successfully"}
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Failed to register source: {str(e)}")

@app.post("/api/sources/{source_id}/add_alias")
def add_source_alias(source_id: int, payload: Dict[str, str]):
    alt_path_str = payload.get("path", "").strip()
    if not alt_path_str:
        raise HTTPException(status_code=400, detail="Missing path")
    p = Path(alt_path_str).resolve()
    if not p.exists():
        raise HTTPException(status_code=400, detail=f"Path '{alt_path_str}' does not exist on this machine")

    res = update_source_mount_path(source_id, str(p))
    if not res.get("success"):
        raise HTTPException(status_code=400, detail=res.get("error", "Failed to update mount path"))
    return res

@app.get("/api/sources/{source_id}/subfolders")
def get_source_subfolders(source_id: int):
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute("SELECT id, path, label, excluded_paths FROM sources WHERE id = ?", (source_id,))
    row = cursor.fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Source not found")

    root = Path(row["path"])
    if not root.exists():
        return {"source_id": source_id, "path": row["path"], "is_online": False, "subfolders": []}

    try:
        excluded_list = json.loads(row["excluded_paths"] or "[]")
    except Exception:
        excluded_list = []

    norm_excluded = {
        str(Path(p).resolve()).lower() if os.path.isabs(p) else str((root / p).resolve()).lower()
        for p in excluded_list if p
    }

    system_skips = {"$recycle.bin", "system volume information", ".git", ".idea", ".vscode", "node_modules", ".gemini"}
    subfolders = []

    try:
        with os.scandir(str(root)) as it:
            for entry in sorted(it, key=lambda e: e.name.lower()):
                if entry.is_dir(follow_symlinks=False):
                    name = entry.name
                    if name.lower() in system_skips:
                        continue
                    full_p = str(Path(entry.path).resolve())
                    is_excluded = (full_p.lower() in norm_excluded or name.lower() in norm_excluded or name in excluded_list)
                    subfolders.append({
                        "name": name,
                        "path": full_p,
                        "rel_path": name,
                        "is_excluded": is_excluded
                    })
    except Exception as e:
        pass

    return {
        "source_id": source_id,
        "path": str(root),
        "label": row["label"],
        "is_online": True,
        "subfolders": subfolders
    }

@app.post("/api/sources/{source_id}/exclusions")
def update_source_exclusions(source_id: int, data: SourceExclusionsUpdate):
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute("SELECT id, path FROM sources WHERE id = ?", (source_id,))
    row = cursor.fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Source not found")

    root = Path(row["path"])
    clean_exclusions = list(set(data.excluded_paths))

    with db_transaction() as tx:
        tx.execute(
            "UPDATE sources SET excluded_paths = ? WHERE id = ?",
            (json.dumps(clean_exclusions), source_id)
        )

        purged_count = 0
        if data.purge_indexed:
            for ep in clean_exclusions:
                abs_prefix = str(Path(ep).resolve()) if os.path.isabs(ep) else str((root / ep).resolve())
                cur = tx.cursor()
                cur.execute(
                    "DELETE FROM files WHERE source_id = ? AND (abs_path = ? OR abs_path LIKE ?)",
                    (source_id, abs_prefix, abs_prefix + "\\%")
                )
                purged_count += cur.rowcount

    return {
        "source_id": source_id,
        "excluded_count": len(clean_exclusions),
        "purged_files_count": purged_count,
        "message": f"Updated exclusions ({len(clean_exclusions)} folders deselected, {purged_count} files removed from catalog)."
    }

@app.post("/api/utils/list_subfolders")
def list_directory_subfolders(payload: Dict[str, Any]):
    target_path = payload.get("path", "").strip()
    include_counts = payload.get("include_counts", True)
    if not target_path:
        return {"subfolders": [], "direct_photo_count": 0, "folder_name": "", "folder_path": ""}

    p = Path(target_path).resolve()
    if not p.exists() or not p.is_dir():
        return {"subfolders": [], "direct_photo_count": 0, "folder_name": "", "folder_path": ""}

    system_skips = {"$recycle.bin", "system volume information", ".git", ".idea", ".vscode", "node_modules", ".gemini", "_proofs", "proofs"}
    valid_exts = set(PHOTO_EXTS) | set(RAW_EXTS)
    subfolders = []
    direct_photo_count = 0

    try:
        with os.scandir(str(p)) as it:
            for entry in sorted(it, key=lambda e: e.name.lower()):
                if entry.is_dir(follow_symlinks=False):
                    nl = entry.name.lower()
                    if nl in system_skips or nl.startswith(("_proof", "_web_proof")) or nl.endswith(("_proofs", "_proof", "proofs")) or "_proofs" in nl:
                        continue
                    sub_p = str(Path(entry.path).resolve())
                    sub_item = {
                        "name": entry.name,
                        "path": sub_p,
                        "rel_path": entry.name,
                        "photo_count": 0
                    }
                    if include_counts:
                        try:
                            c = 0
                            with os.scandir(entry.path) as sub_it:
                                for se in sub_it:
                                    if se.is_file() and Path(se.name).suffix.lower() in valid_exts:
                                        c += 1
                            sub_item["photo_count"] = c
                        except Exception:
                            pass
                    subfolders.append(sub_item)
                elif entry.is_file():
                    if Path(entry.name).suffix.lower() in valid_exts:
                        direct_photo_count += 1
    except Exception:
        pass

    return {
        "subfolders": subfolders,
        "direct_photo_count": direct_photo_count,
        "folder_name": p.name if p.name else str(p),
        "folder_path": str(p)
    }

@app.get("/api/sources/{source_id}/photos")
def get_source_photos(source_id: int):
    """Returns all active photos and RAW files for the given source without artificial limits."""
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute("""
        SELECT id, abs_path, filename, size_bytes, media_type
        FROM files
        WHERE source_id = ? AND status = 'active'
          AND media_type IN ('photo', 'raw')
          AND ext NOT IN ('.xmp', '.thm', '.lrf', '.xml', '.json', '.txt')
        ORDER BY filename ASC
    """, (source_id,))
    rows = [dict(r) for r in cursor.fetchall()]
    return {"photos": rows, "total": len(rows)}

@app.delete("/api/sources/{source_id}")
def delete_source(source_id: int):
    conn = get_db()
    conn.execute("DELETE FROM sources WHERE id = ?", (source_id,))
    conn.commit()
    return {"message": "Source removed"}

@app.patch("/api/sources/{source_id}")
def update_source_details(source_id: int, payload: SourceUpdate):
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute("SELECT id, label, drive_type FROM sources WHERE id = ?", (source_id,))
    row = cursor.fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Source not found")

    new_label = payload.label.strip() if payload.label is not None else row["label"]
    new_type = payload.drive_type.strip() if payload.drive_type is not None else row["drive_type"]

    if not new_label:
        raise HTTPException(status_code=400, detail="Label cannot be empty")

    with db_transaction() as tx:
        tx.execute(
            "UPDATE sources SET label = ?, drive_type = ? WHERE id = ?",
            (new_label, new_type, source_id)
        )
    logger.info(f"Updated source {source_id} label to '{new_label}' (type: {new_type})")
    return {
        "success": True,
        "source_id": source_id,
        "label": new_label,
        "drive_type": new_type,
        "message": f"Updated source to '{new_label}'"
    }


@app.post("/api/sources/{source_id}/scan")
def trigger_scan(source_id: int, background_tasks: BackgroundTasks):
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute("SELECT id, path FROM sources WHERE id = ?", (source_id,))
    row = cursor.fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Source not found")

    if source_id in active_indexers and active_indexers[source_id].is_running:
        if active_indexers[source_id].is_paused:
            active_indexers[source_id].resume()
            return {"message": "Resumed existing paused scan", "status": "scanning"}
        return {"message": "Scan already in progress", "status": "scanning"}

    def run_indexer():
        indexer = None
        job_id = f"scan_{source_id}"
        try:
            scan_progress[source_id] = {"status": "scanning", "scanned": 0, "size": 0}
            job_manager.register(
                job_id=job_id,
                kind="scan",
                message=f"Scanning source {source_id}",
                pause_cb=lambda: active_indexers[source_id].pause() if source_id in active_indexers else None,
                resume_cb=lambda: active_indexers[source_id].resume() if source_id in active_indexers else None,
                cancel_cb=lambda: active_indexers[source_id].stop() if source_id in active_indexers else None,
                meta={"source_id": source_id, "path": row["path"]}
            )

            def on_prog(p):
                scan_progress[source_id] = p
                job_manager.update(
                    job_id=job_id,
                    message=f"Scanning: {p.get('current_file', '')}",
                    current_item=p.get("current_file", ""),
                    processed_items=p.get("scanned_count", 0),
                    status=p.get("status", "scanning"),
                    meta={"total_size": p.get("total_size", 0), "elapsed_sec": p.get("elapsed_sec", 0)}
                )

            indexer = SourceIndexer(source_id, row["path"], progress_cb=on_prog)
            active_indexers[source_id] = indexer
            indexer.scan()
            scan_progress[source_id] = {"status": "idle", "scanned": indexer.scanned_count}
            job_manager.finish(job_id, status="completed", message=f"Indexed {indexer.scanned_count} files")
            logger.info(f"Source {source_id} scan completed: {indexer.scanned_count} files indexed.")

            # Run blur analysis in background without blocking scan completion
            try:
                culler = CullingEngine()
                culler.analyze_source(source_id)
            except Exception as e_cull:
                logger.warning(f"Background culling analysis note for source {source_id}: {e_cull}")

        except Exception as e:
            logger.error(f"Error during scan of source {source_id}: {e}", exc_info=True)
            scan_progress[source_id] = {"status": "error", "error": str(e)}
            job_manager.finish(job_id, status="failed", message="Scan failed", error=str(e))
        finally:
            active_indexers.pop(source_id, None)

    background_tasks.add_task(run_indexer)
    return {"message": "Scan started in background"}

@app.post("/api/sources/{source_id}/pause")
def pause_scan(source_id: int):
    indexer = active_indexers.get(source_id)
    if not indexer or not indexer.is_running:
        raise HTTPException(status_code=400, detail="No active scan running for this source")
    indexer.pause()
    if source_id in scan_progress:
        scan_progress[source_id]["status"] = "paused"
    job_manager.update(f"scan_{source_id}", status="paused", message="Paused")
    logger.info(f"Source {source_id} scan paused.")
    return {"message": "Scan paused", "source_id": source_id, "status": "paused"}

@app.post("/api/sources/{source_id}/resume")
def resume_scan(source_id: int):
    indexer = active_indexers.get(source_id)
    if not indexer or not indexer.is_running:
        raise HTTPException(status_code=400, detail="No paused scan found for this source")
    indexer.resume()
    if source_id in scan_progress:
        scan_progress[source_id]["status"] = "scanning"
    job_manager.update(f"scan_{source_id}", status="running", message="Resumed")
    logger.info(f"Source {source_id} scan resumed.")
    return {"message": "Scan resumed", "source_id": source_id, "status": "scanning"}

@app.post("/api/sources/{source_id}/cancel")
def cancel_scan(source_id: int):
    indexer = active_indexers.get(source_id)
    if not indexer:
        raise HTTPException(status_code=400, detail="No active scan to cancel for this source")
    indexer.stop()
    scan_progress[source_id] = {"status": "idle", "scanned": indexer.scanned_count}
    job_manager.finish(f"scan_{source_id}", status="canceled", message="Scan canceled by user")
    logger.info(f"Source {source_id} scan cancelled.")
    return {"message": "Scan cancelled", "source_id": source_id, "status": "cancelled"}

@app.get("/api/sources/{source_id}/scan_status")
def get_scan_status(source_id: int):
    status_info = dict(scan_progress.get(source_id, {"status": "idle"}))
    indexer = active_indexers.get(source_id)
    if indexer:
        status_info["is_active"] = indexer.is_running
        status_info["is_paused"] = indexer.is_paused
        if indexer.is_paused:
            status_info["status"] = "paused"
    else:
        status_info["is_active"] = False
        status_info["is_paused"] = False
        if status_info.get("status") in ("scanning", "paused"):
            status_info["status"] = "idle"
    return status_info

# ----------------- DASHBOARD STATS -----------------

@app.get("/api/stats")
def get_stats():
    conn = get_db()
    cursor = conn.cursor()

    cursor.execute("""
        SELECT 
            COUNT(*) as total_files,
            COALESCE(SUM(size_bytes), 0) as total_size,
            SUM(CASE WHEN media_type = 'raw' THEN 1 ELSE 0 END) as raw_count,
            SUM(CASE WHEN media_type = 'photo' THEN 1 ELSE 0 END) as photo_count,
            SUM(CASE WHEN media_type = 'video' THEN 1 ELSE 0 END) as video_count,
            SUM(CASE WHEN media_type = 'sidecar' THEN 1 ELSE 0 END) as sidecar_count,
            SUM(CASE WHEN media_type = 'raw' THEN size_bytes ELSE 0 END) as raw_size,
            SUM(CASE WHEN media_type = 'video' THEN size_bytes ELSE 0 END) as video_size
        FROM files WHERE status = 'active'
    """)
    media = dict(cursor.fetchone())

    # Blurry count & potential reclaim
    cursor.execute("""
        SELECT COUNT(*) as blurry_count, COALESCE(SUM(f.size_bytes), 0) as blurry_size
        FROM culling c
        JOIN files f ON c.file_id = f.id
        WHERE c.is_blurry = 1 AND f.status = 'active'
    """)
    blurry = dict(cursor.fetchone())

    # Duplicates potential savings (ultra-fast 40ms SQL query)
    dupe_savings = DuplicateDetector.estimate_potential_savings()

    # Transcode potential savings (est. 65% reduction on videos)
    cursor.execute("SELECT COALESCE(SUM(size_bytes), 0) as vid_bytes FROM files WHERE media_type = 'video' AND status = 'active'")
    vid_bytes = cursor.fetchone()["vid_bytes"]
    transcode_savings_est = int(vid_bytes * 0.65)

    return {
        "media": media,
        "blurry": blurry,
        "duplicate_savings_bytes": dupe_savings,
        "transcode_savings_est_bytes": transcode_savings_est,
        "total_potential_savings_bytes": blurry["blurry_size"] + dupe_savings + transcode_savings_est
    }

# ----------------- CULLING & BLUR -----------------

@app.get("/api/culling")
def get_culling_items(threshold: float = 25.0, source_id: Optional[int] = None, folder: Optional[str] = None, burst_only: bool = False, limit: int = 100, offset: int = 0):
    conn = get_db()
    cursor = conn.cursor()

    query = """
        SELECT f.id, f.abs_path, f.filename, f.size_bytes, f.media_type, f.pair_id,
               c.blur_score, c.is_blurry, c.burst_group, c.is_burst_best, c.disposition,
               m.camera_model, m.capture_date, s.label as source_label
        FROM files f
        JOIN culling c ON f.id = c.file_id
        LEFT JOIN media_meta m ON f.id = m.file_id
        JOIN sources s ON f.source_id = s.id
        WHERE f.status = 'active'
          AND (c.disposition IS NULL OR c.disposition NOT IN ('keep', 'keep_intentional', 'ignored'))
          AND f.filename NOT LIKE '$%' AND f.abs_path NOT LIKE '%$recycle.bin%'
    """
    params = []
    if source_id:
        query += " AND f.source_id = ?"
        params.append(source_id)
    if folder:
        folder_clean = folder.replace('/', '\\')
        query += " AND (f.abs_path LIKE ? OR f.rel_path LIKE ?)"
        params.extend([f"%{folder_clean}%", f"%{folder_clean}%"])
    if burst_only:
        query += " AND c.burst_group IS NOT NULL"

    query += " ORDER BY c.blur_score ASC LIMIT ? OFFSET ?"
    params.extend([limit, offset])

    cursor.execute(query, params)
    items = [dict(r) for r in cursor.fetchall()]
    return items

@app.get("/api/culling/folders")
def get_culling_folders():
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute("""
        SELECT DISTINCT f.abs_path
        FROM files f
        JOIN culling c ON f.id = c.file_id
        WHERE f.status = 'active'
          AND (c.disposition IS NULL OR c.disposition NOT IN ('keep', 'keep_intentional', 'ignored'))
          AND f.filename NOT LIKE '$%' AND f.abs_path NOT LIKE '%$recycle.bin%'
    """)
    rows = cursor.fetchall()
    folder_set = set()
    for r in rows:
        try:
            p = Path(r["abs_path"])
            folder_set.add(str(p.parent))
        except Exception:
            pass
    
    folders = []
    for fp in sorted(folder_set):
        name = Path(fp).name if Path(fp).name else fp
        folders.append({"path": fp, "name": name})
    return folders

@app.post("/api/culling/action")
def execute_culling(data: CullingAction):
    res = CullingEngine.execute_culling_action(data.file_ids, data.action, data.include_sidecars)
    return res

# ----------------- DUPLICATES -----------------

@app.get("/api/duplicates")
def get_duplicates(source_id: Optional[int] = None, cross_source_only: bool = False, same_name_only: bool = True):
    session = get_session_state()
    ignored_pairs = session.get("ignored_duplicate_pairs", [])
    omitted_folders = session.get("omitted_duplicate_folders", [])
    return DuplicateDetector.find_duplicates(
        source_id=source_id,
        cross_source_only=cross_source_only,
        same_name_only=same_name_only,
        ignored_pairs=ignored_pairs,
        omitted_folders=omitted_folders
    )

@app.post("/api/duplicates/omit_pair")
def api_omit_duplicate_pair(data: Dict[str, str]):
    pair_key = data.get("pair_key")
    if not pair_key:
        raise HTTPException(status_code=400, detail="Missing pair_key")
    session = get_session_state()
    ignored = session.get("ignored_duplicate_pairs", [])
    if pair_key not in ignored:
        ignored.append(pair_key)
        session["ignored_duplicate_pairs"] = ignored
        save_session_state(session)
    return {"status": "ok", "ignored_pairs": ignored}

@app.post("/api/duplicates/restore_pair")
def api_restore_duplicate_pair(data: Dict[str, str]):
    pair_key = data.get("pair_key")
    session = get_session_state()
    ignored = session.get("ignored_duplicate_pairs", [])
    if pair_key in ignored:
        ignored.remove(pair_key)
        session["ignored_duplicate_pairs"] = ignored
        save_session_state(session)
    return {"status": "ok", "ignored_pairs": ignored}

@app.get("/api/duplicates/ignored")
def api_get_ignored_pairs():
    session = get_session_state()
    return {"ignored_pairs": session.get("ignored_duplicate_pairs", [])}

@app.post("/api/duplicates/resolve")
def resolve_duplicates(file_ids: List[int], action: str = "trash"):
    res = CullingEngine.execute_culling_action(file_ids, action, include_sidecars=True)
    return res

# ----------------- UTILITIES & FOLDER PICKER -----------------

@app.post("/api/utils/pick_folder")
def pick_folder():
    """Opens native Windows folder picker dialog."""
    import tkinter as tk
    from tkinter import filedialog
    try:
        root = tk.Tk()
        root.withdraw()
        root.attributes("-topmost", True)
        selected_dir = filedialog.askdirectory(title="Select Drive or Folder for SaveSpace", master=root)
        root.destroy()
        if selected_dir:
            p = Path(selected_dir).resolve()
            label = p.name if p.name else str(p)
            return {"path": str(p), "label": label, "selected": True}
        return {"path": "", "label": "", "selected": False}
    except Exception as e:
        return {"path": "", "label": "", "error": str(e), "selected": False}

@app.post("/api/utils/pick_file")
def pick_file(payload: Optional[Dict[str, Any]] = None):
    """Opens native Windows file picker dialog."""
    import tkinter as tk
    from tkinter import filedialog
    payload = payload or {}
    title = payload.get("title", "Select Logo or Watermark Image")
    file_type_mode = payload.get("type", "image")

    if file_type_mode in ("image", "logo"):
        filetypes = [
            ("Image Files (*.png;*.jpg;*.jpeg;*.webp)", "*.png;*.jpg;*.jpeg;*.webp"),
            ("PNG Transparent Logos (*.png)", "*.png"),
            ("All Files (*.*)", "*.*")
        ]
    else:
        filetypes = [("All Files (*.*)", "*.*")]

    try:
        root = tk.Tk()
        root.withdraw()
        root.attributes("-topmost", True)
        selected_file = filedialog.askopenfilename(
            title=title,
            filetypes=filetypes,
            master=root
        )
        root.destroy()
        if selected_file:
            p = Path(selected_file).resolve()
            return {"path": str(p), "filename": p.name, "selected": True}
        return {"path": "", "filename": "", "selected": False}
    except Exception as e:
        return {"path": "", "filename": "", "error": str(e), "selected": False}

# ----------------- TRANSCODING -----------------

@app.get("/api/transcodes/candidates")
def get_transcode_candidates(
    source_id: Optional[int] = None,
    min_size_mb: int = 50,
    codec: Optional[str] = None,
    search: Optional[str] = None,
    suitability: Optional[str] = None
):
    conn = get_db()
    cursor = conn.cursor()
    min_bytes = min_size_mb * 1024 * 1024

    query = """
        SELECT f.id, f.abs_path, f.rel_path, f.filename, f.size_bytes, m.video_codec, m.duration_sec, m.width, m.height, m.bitrate, m.fps,
               s.label as source_label, s.id as source_id, s.path as source_root,
               t.status as transcode_status, t.saved_bytes, t.progress as transcode_progress
        FROM files f
        LEFT JOIN media_meta m ON f.id = m.file_id
        JOIN sources s ON f.source_id = s.id
        LEFT JOIN transcodes t ON f.id = t.source_file_id
        WHERE f.media_type = 'video' AND f.size_bytes >= ? AND f.status = 'active'
    """
    params = [min_bytes]

    if source_id:
        query += " AND f.source_id = ?"
        params.append(source_id)

    if codec:
        query += " AND LOWER(m.video_codec) LIKE ?"
        params.append(f"%{codec.lower()}%")

    if search:
        search_pattern = f"%{search.lower()}%"
        query += " AND (LOWER(f.filename) LIKE ? OR LOWER(f.rel_path) LIKE ? OR LOWER(f.abs_path) LIKE ? OR LOWER(s.label) LIKE ?)"
        params.extend([search_pattern, search_pattern, search_pattern, search_pattern])

    query += " ORDER BY f.size_bytes DESC"
    cursor.execute(query, params)
    candidates = [dict(r) for r in cursor.fetchall()]
    filtered_candidates = []

    for c in candidates:
        abs_p = c.get("abs_path")
        if abs_p:
            p = Path(abs_p)
            parent = p.parent
            parent_name = parent.name
            if not parent_name:
                parent_name = f"{parent.drive}\\ (Root)" if parent.drive else "Root"
            c["folder_name"] = parent_name
            c["folder_path"] = str(parent)
        else:
            c["folder_name"] = ""
            c["folder_path"] = ""

        # Compute intelligent compression suitability & bitrate advice
        advice = analyze_video_suitability(
            codec=c.get("video_codec"),
            width=c.get("width") or 0,
            height=c.get("height") or 0,
            duration_sec=c.get("duration_sec") or 0.0,
            size_bytes=c.get("size_bytes") or 0,
            reported_bitrate=c.get("bitrate") or 0,
            fps=c.get("fps") or 0.0
        )
        c.update(advice)

        # Apply suitability filter if requested
        if suitability == "recommended":
            if not c.get("is_recommended"):
                continue
        elif suitability == "high_savings":
            if c.get("suitability") != "high_savings":
                continue
        elif suitability == "already_compact":
            if c.get("suitability") != "already_compact":
                continue
        elif suitability == "already_hevc":
            if c.get("suitability") != "already_hevc":
                continue

        filtered_candidates.append(c)

    return filtered_candidates

@app.get("/api/transcodes/queue")
def get_transcode_queue():
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute("""
        SELECT t.*, f.filename, f.abs_path as source_path, f.rel_path, s.label as source_label, s.path as source_root
        FROM transcodes t
        JOIN files f ON t.source_file_id = f.id
        JOIN sources s ON f.source_id = s.id
        ORDER BY t.id DESC
    """)
    items = [dict(r) for r in cursor.fetchall()]
    for item in items:
        sp = item.get("source_path")
        if sp:
            p = Path(sp)
            parent = p.parent
            parent_name = parent.name
            if not parent_name:
                parent_name = f"{parent.drive}\\ (Root)" if parent.drive else "Root"
            item["folder_name"] = parent_name
            item["folder_path"] = str(parent)
        else:
            item["folder_name"] = ""
            item["folder_path"] = ""

    # If transcode worker is not running, any leftover 'transcoding' rows from previous runs are paused
    if not transcode_queue.is_running:
        orphaned_found = False
        for item in items:
            if item["status"] == "transcoding":
                item["status"] = "paused"
                orphaned_found = True
        if orphaned_found:
            transcode_queue.recover_orphaned_jobs()

    # Calculate overall queue metrics
    total_jobs = len(items)
    completed_jobs = sum(1 for i in items if i["status"] == "completed")
    pending_jobs = sum(1 for i in items if i["status"] == "pending")
    if transcode_queue.is_running and transcode_queue.current_job:
        active_job = next((i for i in items if i["id"] == transcode_queue.current_job.transcode_id), None)
    else:
        active_job = next((i for i in items if i["status"] in ("transcoding", "paused")), None)
    total_orig_bytes = sum(i["original_size"] for i in items)
    total_saved_bytes = sum(i["saved_bytes"] or 0 for i in items if i["status"] == "completed")

    # Queue progress percentage
    if total_jobs == 0:
        overall_progress = 0.0
    else:
        # Sum completed jobs as 100% plus active job's progress
        weighted_sum = sum(100.0 if i["status"] in ("completed", "already_optimal") else (i["progress"] if i["status"] in ("transcoding", "paused") else 0.0) for i in items)
        overall_progress = round(weighted_sum / total_jobs, 1)

    is_queue_paused = transcode_queue.is_paused or (transcode_queue.current_job.is_paused if transcode_queue.current_job else False)

    return {
        "items": items,
        "summary": {
            "total_jobs": total_jobs,
            "completed_jobs": completed_jobs,
            "pending_jobs": pending_jobs,
            "has_active": active_job is not None,
            "active_job": active_job,
            "overall_progress": overall_progress,
            "total_orig_bytes": total_orig_bytes,
            "total_saved_bytes": total_saved_bytes,
            "is_running": transcode_queue.is_running,
            "is_paused": is_queue_paused
        }
    }

@app.get("/api/transcodes/profiles")
def get_transcode_profiles():
    return {
        "profiles": TRANSCODE_PROFILES,
        "performance_modes": PERFORMANCE_MODES,
        "current_perf_mode": transcode_queue.perf_mode
    }

@app.post("/api/transcodes/queue")
def queue_transcode(req: TranscodeRequest):
    queued_ids = []
    for fid in req.file_ids:
        jid = transcode_queue.add_job(fid, profile_key=req.profile, dest_dir=req.output_dir)
        queued_ids.append(jid)
    return {"queued": queued_ids, "count": len(queued_ids)}

@app.post("/api/transcodes/control")
def control_transcode(action: str, value: Optional[str] = None):
    if action == "start":
        transcode_queue.start_worker_if_needed()
    elif action == "pause":
        transcode_queue.pause()
    elif action == "resume":
        transcode_queue.resume()
    elif action == "set_perf_mode" and value:
        transcode_queue.set_performance_mode(value)
    elif action == "cancel" and value:
        transcode_queue.cancel_job(int(value))
    elif action == "resume_job" and value:
        transcode_queue.resume_job(int(value))
    elif action == "pause_job" and value:
        transcode_queue.pause_job(int(value))
    elif action == "restart_job" and value:
        transcode_queue.restart_job(int(value))
    elif action == "remove_job" and value:
        transcode_queue.remove_job(int(value))
    elif action in ("clear_finished", "clear_completed"):
        with db_transaction() as tx:
            tx.execute("DELETE FROM transcodes WHERE status IN ('completed', 'already_optimal', 'cancelled')")
    return {"status": "ok", "current_mode": transcode_queue.perf_mode, "is_paused": transcode_queue.is_paused}

@app.post("/api/transcodes/{job_id}/resume")
def api_resume_job(job_id: int):
    transcode_queue.resume_job(job_id)
    return {"status": "ok", "job_id": job_id, "action": "resume"}

@app.post("/api/transcodes/{job_id}/pause")
def api_pause_job(job_id: int):
    transcode_queue.pause_job(job_id)
    return {"status": "ok", "job_id": job_id, "action": "pause"}

@app.post("/api/transcodes/{job_id}/restart")
def api_restart_job(job_id: int):
    transcode_queue.restart_job(job_id)
    return {"status": "ok", "job_id": job_id, "action": "restart"}

@app.delete("/api/transcodes/{job_id}")
def api_remove_job(job_id: int):
    transcode_queue.remove_job(job_id)
    return {"status": "ok", "job_id": job_id, "action": "remove"}

# ----------------- SYNC MATRIX -----------------

@app.get("/api/sync/matrix")
def get_sync_matrix(working_source_id: int, backup_source_id: int):
    return SyncTracker.get_sync_matrix(working_source_id, backup_source_id)

@app.post("/api/sync/reclaim")
def reclaim_safe_space(file_ids: List[int], action: str = "trash"):
    return SyncTracker.reclaim_safe_files(file_ids, action)

# ----------------- ORGANIZER -----------------

@app.post("/api/organize/preview")
def preview_organize(rule: OrganizeRule):
    return FileOrganizer.preview_organization(rule.source_id, rule.destination_root, rule.pattern)

@app.post("/api/organize/execute")
def execute_organize(rule: OrganizeRule):
    plan = FileOrganizer.preview_organization(rule.source_id, rule.destination_root, rule.pattern)
    return FileOrganizer.execute_organization(plan, operation="move")

# ----------------- THUMBNAILS & STREAMING -----------------

THUMB_CACHE_HEADERS = {
    "Cache-Control": "public, max-age=31536000, immutable"
}

@app.get("/api/thumbnail/{file_id}")
@app.get("/api/thumbnails/{file_id}")
def get_thumbnail(file_id: int):
    # Ultra-fast path: return cached thumbnail directly from disk without SQLite lock
    cached_thumb = resolve_cache_path(src.config.THUMBNAILS_DIR, file_id, ".jpg")
    if cached_thumb.is_file():
        media_type = "image/webp" if cached_thumb.suffix.lower() == ".webp" else "image/jpeg"
        return FileResponse(str(cached_thumb), media_type=media_type, headers=THUMB_CACHE_HEADERS)

    conn = get_db()
    cursor = conn.cursor()
    cursor.execute("SELECT abs_path FROM files WHERE id = ?", (file_id,))
    row = cursor.fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="File not found")

    thumb = generate_thumbnail(row["abs_path"], file_id)
    if thumb and os.path.isfile(thumb):
        mtype = "image/webp" if Path(thumb).suffix.lower() == ".webp" else "image/jpeg"
        return FileResponse(thumb, media_type=mtype, headers=THUMB_CACHE_HEADERS)
    
    # Fallback to direct file if standard image
    ext = Path(row["abs_path"]).suffix.lower()
    if ext in PHOTO_EXTS and os.path.isfile(row["abs_path"]):
        return FileResponse(row["abs_path"], headers=THUMB_CACHE_HEADERS)

    raise HTTPException(status_code=404, detail="Thumbnail unavailable")

@app.get("/api/thumbnail_by_path")
def get_thumbnail_by_path(path: str):
    """Returns or generates a cached 380x380 thumbnail for an arbitrary file path (supports RAW & standard photos)."""
    if not path:
        raise HTTPException(status_code=400, detail="Path parameter required")

    p = Path(path).resolve()
    if not p.is_file():
        raise HTTPException(status_code=404, detail="File not found on disk")

    if not is_allowed_path(p):
        raise HTTPException(status_code=403, detail="Access denied: path is outside registered sources")

    cache_key = hashlib.md5(str(p).encode("utf-8")).hexdigest()
    thumb_path = THUMBNAILS_DIR / f"thumb_path_{cache_key}.jpg"
    if thumb_path.is_file():
        return FileResponse(str(thumb_path), media_type="image/jpeg", headers=THUMB_CACHE_HEADERS)

    img = open_image_source(str(p))
    if not img:
        # If standard photo, try direct file fallback
        ext = p.suffix.lower()
        if ext in PHOTO_EXTS:
            return FileResponse(str(p), headers=THUMB_CACHE_HEADERS)
        raise HTTPException(status_code=415, detail="Unable to extract thumbnail from media")

    try:
        img.thumbnail((380, 380), Image.Resampling.BILINEAR)
        rgb_img = img.convert("RGB")
        thumb_path.parent.mkdir(parents=True, exist_ok=True)
        rgb_img.save(str(thumb_path), "JPEG", quality=80, optimize=True)
        return FileResponse(str(thumb_path), media_type="image/jpeg", headers=THUMB_CACHE_HEADERS)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to generate thumbnail: {e}")
    finally:
        if hasattr(img, "close"):
            try:
                img.close()
            except Exception:
                pass

@app.get("/api/preview_by_path")
def get_preview_by_path(path: str, max_dim: int = 1600):
    """Returns or generates a crisp high-resolution preview image (up to max_dim) for lightbox viewing."""
    if not path:
        raise HTTPException(status_code=400, detail="Path parameter required")

    p = Path(path).resolve()
    if not p.is_file():
        raise HTTPException(status_code=404, detail="File not found on disk")

    if not is_allowed_path(p):
        raise HTTPException(status_code=403, detail="Access denied: path is outside registered sources")

    cache_key = hashlib.md5(f"{str(p)}_{max_dim}".encode("utf-8")).hexdigest()
    prev_path = THUMBNAILS_DIR / f"prev_path_{cache_key}.jpg"
    if prev_path.is_file():
        return FileResponse(str(prev_path), media_type="image/jpeg", headers=THUMB_CACHE_HEADERS)

    img = open_image_source(str(p))
    if not img:
        ext = p.suffix.lower()
        if ext in PHOTO_EXTS:
            return FileResponse(str(p), headers=THUMB_CACHE_HEADERS)
        raise HTTPException(status_code=415, detail="Unable to extract preview from media")

    try:
        w, h = img.size
        if max(w, h) > max_dim:
            img.thumbnail((max_dim, max_dim), Image.Resampling.BILINEAR)
        rgb_img = img.convert("RGB")
        prev_path.parent.mkdir(parents=True, exist_ok=True)
        rgb_img.save(str(prev_path), "JPEG", quality=85, optimize=True)
        return FileResponse(str(prev_path), media_type="image/jpeg", headers=THUMB_CACHE_HEADERS)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to generate preview: {e}")
    finally:
        if hasattr(img, "close"):
            try:
                img.close()
            except Exception:
                pass

@app.get("/api/cache/stats")
def api_get_cache_stats():
    """Returns size and file count of thumbnail and face crop caches."""
    def get_dir_stats(d: Path):
        total_size = 0
        total_count = 0
        if d.is_dir():
            for root, _, files in os.walk(d):
                for f in files:
                    fp = os.path.join(root, f)
                    try:
                        total_size += os.path.getsize(fp)
                        total_count += 1
                    except OSError:
                        pass
        return total_size, total_count

    thumb_bytes, thumb_count = get_dir_stats(src.config.THUMBNAILS_DIR)
    face_bytes, face_count = get_dir_stats(src.config.FACES_DIR)
    total_bytes = thumb_bytes + face_bytes
    return {
        "thumbnails_bytes": thumb_bytes,
        "thumbnails_count": thumb_count,
        "faces_bytes": face_bytes,
        "faces_count": face_count,
        "total_bytes": total_bytes,
        "total_mb": round(total_bytes / (1024 * 1024), 2),
        "total_gb": round(total_bytes / (1024 * 1024 * 1024), 2)
    }

@app.post("/api/cache/cleanup")
def api_cleanup_cache(older_than_days: int = 60, remove_orphans: bool = True):
    """
    Cleans up orphaned thumbnails (whose file_id has status deleted/reclaimed or no longer exists),
    and temporary preview files older than older_than_days.
    """
    now = time.time()
    cutoff_sec = older_than_days * 86400
    freed_bytes = 0
    removed_count = 0

    active_file_ids = set()
    if remove_orphans:
        conn = get_db()
        cur = conn.cursor()
        cur.execute("SELECT id FROM files WHERE status = 'active'")
        active_file_ids = {r[0] for r in cur.fetchall()}

    for root, _, files in os.walk(src.config.THUMBNAILS_DIR):
        for f in files:
            fp = Path(root) / f
            try:
                st = fp.stat()
                should_remove = False

                if (f.startswith("thumb_path_") or f.startswith("prev_path_")) and (now - st.st_mtime > cutoff_sec):
                    should_remove = True
                elif remove_orphans and f.endswith((".jpg", ".webp")):
                    stem = fp.stem
                    if stem.isdigit():
                        fid = int(stem)
                        if fid not in active_file_ids:
                            should_remove = True

                if should_remove:
                    f_size = st.st_size
                    fp.unlink()
                    freed_bytes += f_size
                    removed_count += 1
            except OSError:
                pass

    return {
        "removed_files": removed_count,
        "freed_bytes": freed_bytes,
        "freed_mb": round(freed_bytes / (1024 * 1024), 2)
    }

# ----------------- UNIFIED JOBS & SSE STREAMING -----------------

@app.get("/api/jobs")
def api_list_jobs(kind: Optional[str] = None, active_only: bool = False):
    """Returns a list of all background jobs tracked by the unified JobManager."""
    return {"jobs": job_manager.list_jobs(kind=kind, active_only=active_only)}

@app.get("/api/jobs/{job_id}")
def api_get_job(job_id: str):
    """Returns detailed status and metadata for a specific job."""
    job = job_manager.get(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    return job.to_dict()

@app.post("/api/jobs/{job_id}/pause")
def api_pause_job_unified(job_id: str):
    """Pauses a running background job."""
    success = job_manager.pause(job_id)
    if not success:
        raise HTTPException(status_code=400, detail="Job could not be paused or is not running")
    return {"success": True, "job_id": job_id, "action": "pause"}

@app.post("/api/jobs/{job_id}/resume")
def api_resume_job_unified(job_id: str):
    """Resumes a paused background job."""
    success = job_manager.resume(job_id)
    if not success:
        raise HTTPException(status_code=400, detail="Job could not be resumed or is not paused")
    return {"success": True, "job_id": job_id, "action": "resume"}

@app.post("/api/jobs/{job_id}/cancel")
def api_cancel_job_unified(job_id: str):
    """Cancels a running or paused background job."""
    success = job_manager.cancel(job_id)
    if not success:
        raise HTTPException(status_code=400, detail="Job could not be canceled or is already terminated")
    return {"success": True, "job_id": job_id, "action": "cancel"}

@app.get("/api/events")
async def api_sse_events(request: Request, once: bool = False):
    """
    Server-Sent Events (SSE) live progress stream.
    Streams JobManager state updates to the frontend to eliminate polling timers.
    If once=True, yields initial snapshot and exits (ideal for automated testing & health inspection).
    """
    async def event_generator():
        last_snap_json = None
        while True:
            if await request.is_disconnected():
                break
            snap = job_manager.snapshot()
            snap_json = json.dumps(snap)
            if snap_json != last_snap_json:
                yield f"data: {snap_json}\n\n"
                last_snap_json = snap_json
            if once:
                break
            await asyncio.sleep(0.5)

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no"
        }
    )

# ----------------- FILE SYSTEM REVEAL / OPEN -----------------

@app.post("/api/files/open-location")
def open_file_location(payload: Dict[str, Any]):
    """
    Reveals a file or folder in native Windows File Explorer (or macOS/Linux equivalent).
    If target is a file, selects/highlights the file in Explorer using explorer.exe /select,"path".
    If open_folder is True, opens the containing directory in Explorer.
    """
    file_id = payload.get("file_id")
    target_path = payload.get("path")
    open_folder = payload.get("open_folder", False)

    conn = get_db()
    cursor = conn.cursor()

    if file_id and not target_path:
        cursor.execute("SELECT abs_path FROM files WHERE id = ?", (file_id,))
        row = cursor.fetchone()
        if row and row["abs_path"]:
            target_path = row["abs_path"]

    if not target_path and not file_id:
        raise HTTPException(status_code=400, detail="No file path or file_id specified")

    # If file_id is provided and target_path is not found on disk, attempt mount resolution
    p = Path(target_path).resolve() if target_path else None
    if (not p or not p.exists()) and file_id:
        cursor.execute("""
            SELECT f.abs_path, f.rel_path, f.source_id, s.path as source_path, s.alternate_paths
            FROM files f
            LEFT JOIN sources s ON f.source_id = s.id
            WHERE f.id = ?
        """, (file_id,))
        row = cursor.fetchone()
        if row:
            db_abs = Path(row["abs_path"]).resolve() if row["abs_path"] else None
            if db_abs and db_abs.exists():
                p = db_abs
            elif row["source_path"] and row["rel_path"]:
                cand = (Path(row["source_path"]) / row["rel_path"]).resolve()
                if cand.exists():
                    p = cand
            if (not p or not p.exists()) and row["alternate_paths"] and row["rel_path"]:
                try:
                    import json
                    alts = json.loads(row["alternate_paths"] or "[]")
                    for alt in alts:
                        cand = (Path(alt) / row["rel_path"]).resolve()
                        if cand.exists():
                            p = cand
                            break
                except Exception:
                    pass

    if not p:
        raise HTTPException(status_code=404, detail="File path could not be resolved")

    try:
        if sys.platform == "win32":
            if open_folder or p.is_dir():
                folder_to_open = p if p.is_dir() else p.parent
                if folder_to_open.exists():
                    subprocess.Popen(["explorer.exe", str(folder_to_open)])
                    return {"status": "ok", "opened": str(folder_to_open), "mode": "folder"}
                else:
                    raise HTTPException(status_code=404, detail=f"Folder not found: {folder_to_open} (Drive may be offline)")
            else:
                if p.exists():
                    # explorer.exe /select,"C:\path\to\file" highlights the file
                    subprocess.Popen(["explorer.exe", f"/select,{str(p)}"])
                    return {"status": "ok", "opened": str(p), "mode": "file_select"}
                elif p.parent.exists():
                    subprocess.Popen(["explorer.exe", str(p.parent)])
                    return {"status": "ok", "opened": str(p.parent), "mode": "parent_folder"}
                else:
                    raise HTTPException(status_code=404, detail=f"File not accessible on disk (Drive may be offline or unmounted): {p.name}")
        elif sys.platform == "darwin":
            if open_folder or p.is_dir():
                folder = p if p.is_dir() else p.parent
                subprocess.Popen(["open", str(folder)])
            else:
                subprocess.Popen(["open", "-R", str(p)])
            return {"status": "ok", "opened": str(p), "mode": "darwin"}
        else:
            folder = p if p.is_dir() else p.parent
            subprocess.Popen(["xdg-open", str(folder)])
            return {"status": "ok", "opened": str(folder), "mode": "linux"}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to open explorer: {str(e)}")

# ----------------- MEDIA TAGS & CATALOG -----------------

@app.get("/api/tags/catalog")
def get_tags_catalog(
    source_id: Optional[int] = None,
    folder: Optional[str] = None,
    media_type: Optional[str] = "all",
    tag: Optional[str] = None,
    category: Optional[str] = None,
    tag_status: Optional[str] = "all",
    search: Optional[str] = None,
    sort_by: str = "mtime_desc",
    limit: int = 100,
    offset: int = 0
):
    return TagManager.query_catalog(
        source_id=source_id,
        folder=folder,
        media_type=media_type,
        tag=tag,
        category=category,
        tag_status=tag_status,
        search=search,
        sort_by=sort_by,
        limit=limit,
        offset=offset
    )

@app.get("/api/tags/all")
def get_all_tags():
    return TagManager.get_all_tags()

@app.get("/api/tags/folders")
def get_tags_folders(source_id: Optional[int] = None):
    return {"folders": TagManager.get_distinct_folders(source_id=source_id)}

@app.get("/api/semantic/folders")
@app.get("/api/proofing/folders")
def get_semantic_and_proofing_folders(source_id: Optional[int] = None):
    return {"folders": TagManager.get_distinct_folders(source_id=source_id)}

@app.post("/api/tags/update")
def update_tags(payload: FileTagsUpdate):
    results = {}
    if payload.set_tags is not None and len(payload.file_ids) == 1:
        res = TagManager.set_file_tags(payload.file_ids[0], payload.set_tags)
        results["set"] = res
    if payload.add_tags:
        res = TagManager.add_tags(payload.file_ids, payload.add_tags)
        results["added"] = res
    if payload.remove_tags:
        res = TagManager.remove_tags(payload.file_ids, payload.remove_tags)
        results["removed"] = res
    return {"status": "ok", "results": results}

@app.post("/api/tags/batch")
def batch_tag_action(payload: BatchTagAction):
    if payload.action == "remove":
        res = TagManager.remove_tags(payload.file_ids, payload.tags)
    else:
        res = TagManager.add_tags(payload.file_ids, payload.tags)
    return {"status": "ok", "action": payload.action, "result": res}

@app.post("/api/tags/notes")
def update_media_notes(payload: FileNotesUpdate):
    res = TagManager.update_notes(payload.file_id, notes=payload.notes, rating=payload.rating)
    return {"status": "ok", "result": res}

@app.get("/api/media/stream/{file_id}")
def stream_media_file(file_id: int):
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute("SELECT abs_path, media_type FROM files WHERE id = ?", (file_id,))
    row = cursor.fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Media file not found")
    p = Path(row["abs_path"])
    if not p.is_file():
        raise HTTPException(status_code=404, detail="File does not exist on disk")

    ext = p.suffix.lower()
    media_type = "application/octet-stream"
    if ext in (".mp4", ".m4v"):
        media_type = "video/mp4"
    elif ext in (".mov", ".qt"):
        media_type = "video/quicktime"
    elif ext in (".webm",):
        media_type = "video/webm"
    elif ext in (".mkv",):
        media_type = "video/x-matroska"
    elif ext in (".jpg", ".jpeg"):
        media_type = "image/jpeg"
    elif ext in (".png",):
        media_type = "image/png"
    elif ext in (".webp",):
        media_type = "image/webp"

    return FileResponse(str(p), media_type=media_type)

@app.post("/api/files/open-system")
def open_file_in_system(payload: Dict[str, Any]):
    file_id = payload.get("file_id")
    target_path = payload.get("path")
    if file_id and not target_path:
        conn = get_db()
        cursor = conn.cursor()
        cursor.execute("SELECT abs_path FROM files WHERE id = ?", (file_id,))
        row = cursor.fetchone()
        if row:
            target_path = row["abs_path"]

    if not target_path:
        raise HTTPException(status_code=400, detail="Target path or file_id required")

    p = Path(target_path).resolve()
    if not p.exists():
        raise HTTPException(status_code=404, detail=f"File not found on disk: {p}")

    # Security check: Ensure file is an allowed media format and inside registered library or DB
    if p.suffix.lower() not in ALL_MEDIA_EXTS:
        raise HTTPException(status_code=403, detail="Launching non-media or executable files is prohibited")

    if not is_allowed_path(p):
        raise HTTPException(status_code=403, detail="Access denied: path is outside registered sources")

    try:
        if sys.platform == "win32":
            os.startfile(str(p))
        elif sys.platform == "darwin":
            subprocess.Popen(["open", str(p)])
        else:
            subprocess.Popen(["xdg-open", str(p)])
        return {"status": "ok", "opened": str(p)}
    except Exception as e:
        logger.error(f"Failed to open file in system player: {e}")
        raise HTTPException(status_code=500, detail=f"Failed to launch player: {e}")

# ----------------- CLIENT PROOFING & WATERMARKING -----------------

@app.get("/api/proofing/presets")
def api_get_presets():
    return {"presets": get_all_presets()}

@app.post("/api/proofing/presets")
def api_save_preset(payload: Dict[str, Any]):
    name = payload.get("name", "").strip()
    config = payload.get("config", {})
    preset_id = payload.get("id")
    if not name:
        raise HTTPException(status_code=400, detail="Preset name is required")
    if not config:
        raise HTTPException(status_code=400, detail="Preset configuration is required")
    saved = save_preset(name, config, preset_id=preset_id)
    return saved

@app.delete("/api/proofing/presets/{preset_id}")
def api_delete_preset(preset_id: str):
    success = delete_preset(preset_id)
    if not success:
        raise HTTPException(status_code=400, detail="Cannot delete preset (built-in or not found)")
    return {"status": "deleted", "id": preset_id}

@app.post("/api/proofing/preview")
def preview_watermark(payload: Dict[str, Any]):
    file_id = payload.get("file_id")
    file_path = payload.get("file_path")
    config = payload.get("config", {})

    if file_id and not file_path:
        conn = get_db()
        cursor = conn.cursor()
        cursor.execute("SELECT abs_path FROM files WHERE id = ?", (file_id,))
        row = cursor.fetchone()
        if row:
            file_path = row["abs_path"]

    if not file_path or not os.path.isfile(file_path):
        raise HTTPException(status_code=400, detail="Valid sample file path or file_id required")

    preview_b64 = generate_watermark_preview(file_path, config)
    if not preview_b64:
        raise HTTPException(status_code=500, detail="Failed to generate watermark preview")

    return {"preview_data_url": preview_b64}

@app.post("/api/proofing/batch_watermark")
def start_watermark_batch(payload: Dict[str, Any]):
    file_ids = payload.get("file_ids", [])
    file_paths = payload.get("file_paths", [])
    source_id = payload.get("source_id")
    source_dir = payload.get("source_dir")
    output_dir = (payload.get("output_dir") or "").strip()
    output_mode = payload.get("output_mode") or "custom_dir"  # "custom_dir", "original_folder", "original_subfolder"
    subfolder_name = (payload.get("subfolder_name") or "_proofs").strip()
    subfolder_type = (payload.get("subfolder_type") or "suffix").strip()
    suffix = (payload.get("suffix") or "_proof").strip()
    config = payload.get("config") or {}

    if output_mode == "custom_dir" and not output_dir:
        raise HTTPException(status_code=400, detail="Output destination folder is required for custom directory mode")

    files_to_process = []
    seen = set()

    if file_paths:
        for fp in file_paths:
            p = Path(fp)
            if p.is_file():
                abs_p = str(p.resolve())
                if abs_p not in seen:
                    seen.add(abs_p)
                    files_to_process.append({"abs_path": abs_p, "filename": p.name})
    elif file_ids:
        conn = get_db()
        cursor = conn.cursor()
        placeholders = ",".join("?" * len(file_ids))
        cursor.execute(f"SELECT id, abs_path, filename FROM files WHERE id IN ({placeholders})", file_ids)
        for r in cursor.fetchall():
            abs_p = r["abs_path"]
            if abs_p not in seen:
                seen.add(abs_p)
                files_to_process.append(dict(r))
    elif source_dirs:
        for sdir in source_dirs:
            if sdir and os.path.isdir(sdir):
                p = Path(sdir)
                for entry in p.rglob("*"):
                    if entry.is_file():
                        ext = entry.suffix.lower()
                        if ext in PHOTO_EXTS or ext in RAW_EXTS:
                            abs_p = str(entry.resolve())
                            if abs_p not in seen:
                                seen.add(abs_p)
                                files_to_process.append({"abs_path": abs_p, "filename": entry.name})
    elif source_id:
        conn = get_db()
        cursor = conn.cursor()
        cursor.execute("SELECT id, abs_path, filename FROM files WHERE source_id = ? AND media_type IN ('photo', 'raw') AND status = 'active'", (source_id,))
        files_to_process = [dict(r) for r in cursor.fetchall()]
    elif source_dir and os.path.isdir(source_dir):
        p = Path(source_dir)
        for entry in p.rglob("*"):
            if entry.is_file():
                ext = entry.suffix.lower()
                if ext in PHOTO_EXTS or ext in RAW_EXTS:
                    abs_p = str(entry.resolve())
                    if abs_p not in seen:
                        seen.add(abs_p)
                        files_to_process.append({"abs_path": abs_p, "filename": entry.name})

    if not files_to_process:
        raise HTTPException(status_code=400, detail="No photos found or selected to watermark")

    started = watermark_manager.start_batch(
        files_to_process,
        output_dir if output_mode == "custom_dir" else None,
        config,
        suffix=suffix,
        output_mode=output_mode,
        subfolder_name=subfolder_name,
        subfolder_type=subfolder_type
    )
    if not started:
        raise HTTPException(status_code=409, detail="A watermarking batch is already running")

    return {
        "status": "started",
        "total_files": len(files_to_process),
        "output_mode": output_mode,
        "output_dir": output_dir if output_mode == "custom_dir" else f"Respective Original Folders ({output_mode})"
    }

@app.get("/api/proofing/batch_status")
def get_watermark_batch_status():
    return watermark_manager.get_status()

@app.post("/api/proofing/cancel_batch")
def cancel_watermark_batch():
    watermark_manager.cancel()
    return {"status": "cancelling"}

@app.post("/api/proofing/generate_contact_sheet")
def generate_contact_sheet(payload: Dict[str, Any]):
    file_ids = payload.get("file_ids", [])
    file_paths = payload.get("file_paths", [])
    source_id = payload.get("source_id")
    source_dir = payload.get("source_dir")
    source_dirs = payload.get("source_dirs", [])
    output_dir = (payload.get("output_dir") or "").strip()
    project_title = (payload.get("project_title") or "Client Proofing Gallery").strip()
    client_name = (payload.get("client_name") or "Valued Client").strip()
    instructions = (payload.get("instructions") or "Click the heart icon on your favorite photos, then click 'Copy Selected Filenames' below to send us your picks.").strip()
    watermark_text = (payload.get("watermark_text") or "PROOF ONLY").strip()

    if not output_dir:
        raise HTTPException(status_code=400, detail="Output directory is required")

    files_to_process = []
    seen = set()

    if file_paths:
        for fp in file_paths:
            p = Path(fp)
            if p.is_file():
                abs_p = str(p.resolve())
                if abs_p not in seen:
                    seen.add(abs_p)
                    files_to_process.append({"abs_path": abs_p, "filename": p.name})
    elif file_ids:
        conn = get_db()
        cursor = conn.cursor()
        placeholders = ",".join("?" * len(file_ids))
        cursor.execute(f"SELECT id, abs_path, filename FROM files WHERE id IN ({placeholders})", file_ids)
        for r in cursor.fetchall():
            abs_p = r["abs_path"]
            if abs_p not in seen:
                seen.add(abs_p)
                files_to_process.append(dict(r))
    elif source_dirs:
        for sdir in source_dirs:
            if sdir and os.path.isdir(sdir):
                p = Path(sdir)
                for entry in p.rglob("*"):
                    if entry.is_file():
                        ext = entry.suffix.lower()
                        if ext in PHOTO_EXTS or ext in RAW_EXTS:
                            abs_p = str(entry.resolve())
                            if abs_p not in seen:
                                seen.add(abs_p)
                                files_to_process.append({"abs_path": abs_p, "filename": entry.name})
    elif source_id:
        conn = get_db()
        cursor = conn.cursor()
        cursor.execute("SELECT id, abs_path, filename FROM files WHERE source_id = ? AND media_type IN ('photo', 'raw') AND status = 'active'", (source_id,))
        files_to_process = [dict(r) for r in cursor.fetchall()]
    elif source_dir and os.path.isdir(source_dir):
        p = Path(source_dir)
        for entry in p.rglob("*"):
            if entry.is_file():
                ext = entry.suffix.lower()
                if ext in PHOTO_EXTS or ext in RAW_EXTS:
                    abs_p = str(entry.resolve())
                    if abs_p not in seen:
                        seen.add(abs_p)
                        files_to_process.append({"abs_path": abs_p, "filename": entry.name})

    if not files_to_process:
        raise HTTPException(status_code=400, detail="No photos found to include in contact sheet")

    res = generate_contact_sheet_package(
        files=files_to_process,
        output_dir=output_dir,
        project_title=project_title,
        client_name=client_name,
        instructions=instructions,
        watermark_text=watermark_text
    )
    record_last_task(
        task_type="contact_sheet",
        summary=f"Created Contact Sheet '{project_title}' ({len(files_to_process)} photos)",
        details={"output_dir": output_dir, "total_photos": len(files_to_process), "html_path": res.get("html_path")}
    )
    return res

@app.post("/api/proofing/resolve_selects")
def resolve_client_selections(payload: Dict[str, Any]):
    raw_input = payload.get("client_input", "").strip()
    source_dir = payload.get("source_dir")
    source_id = payload.get("source_id")

    queries = parse_client_selects(raw_input)
    if not queries:
        return {
            "matched": [],
            "unmatched": [],
            "total_queries": 0,
            "matched_count": 0,
            "unmatched_count": 0,
            "match_rate_pct": 0.0
        }

    return resolve_selects_against_directory_or_db(queries, source_dir=source_dir, source_id=source_id)

@app.post("/api/proofing/export_selects")
def export_client_selections(payload: Dict[str, Any]):
    items = payload.get("matched_items", [])
    destination_dir = payload.get("destination_dir", "").strip()
    action = payload.get("action", "copy")

    if not destination_dir:
        raise HTTPException(status_code=400, detail="Destination directory is required")
    if not items:
        raise HTTPException(status_code=400, detail="No matched items to export")

    res = execute_selects_export(items, destination_dir, action=action)
    dest_name = Path(destination_dir).name
    record_last_task(
        task_type="selects_export",
        summary=f"Exported {res.get('processed_count', 0)} selects ({action}) to {dest_name}",
        details=res
    )
    return res

@app.post("/api/utils/list_photos")
def list_photos_in_dir(payload: Dict[str, Any]):
    paths = payload.get("paths", [])
    dir_path = payload.get("path", "").strip()
    folder_items = payload.get("folder_items", [])
    if dir_path:
        paths.append(dir_path)

    # Build targets: List[Tuple[Path, bool]]
    scan_targets = []
    if folder_items:
        for item in folder_items:
            p_str = item.get("path", "").strip()
            if p_str and os.path.isdir(p_str):
                scan_targets.append((Path(p_str), item.get("recursive", True)))
    else:
        for dp in paths:
            dp_clean = dp.strip()
            if dp_clean and os.path.isdir(dp_clean):
                scan_targets.append((Path(dp_clean), True))

    if not scan_targets:
        return {"photos": [], "total": 0}

    photos = []
    seen = set()
    valid_exts = set(PHOTO_EXTS) | set(RAW_EXTS)

    try:
        for root_p, is_rec in scan_targets:
            if is_rec:
                entries_iter = root_p.rglob("*")
            else:
                entries_iter = root_p.glob("*")

            for entry in entries_iter:
                if entry.is_file():
                    # Skip previously exported proof subfolders
                    if any(part.lower() in ("proofs", "_proofs") or part.lower().startswith(("_proof", "_web_proof")) or part.lower().endswith(("_proofs", "_proof", "proofs")) or "_proofs" in part.lower() for part in entry.parts[:-1]):
                        continue
                    ext = entry.suffix.lower()
                    if ext in valid_exts:
                        abs_p = str(entry.resolve())
                        if abs_p not in seen:
                            seen.add(abs_p)
                            photos.append({
                                "abs_path": abs_p,
                                "filename": entry.name,
                                "size_bytes": entry.stat().st_size,
                                "folder_name": entry.parent.name,
                                "folder_path": str(entry.parent)
                            })
    except Exception:
        pass

    limit = payload.get("limit")
    if limit and isinstance(limit, int) and limit > 0:
        return {"photos": photos[:limit], "total": len(photos)}
    return {"photos": photos, "total": len(photos)}

# ----------------- SSD & NAS SYNC TRACKER -----------------

@app.get("/api/sync/matrix")
def get_sync_matrix(working_source_id: int, backup_source_id: int):
    return SyncTracker.get_sync_matrix(working_source_id, backup_source_id)

@app.post("/api/sync/reclaim")
def reclaim_sync_files(file_ids: List[int]):
    res = SyncTracker.reclaim_safe_files(file_ids, action="trash")
    record_last_task(
        task_type="sync_reclaim",
        summary=f"Reclaimed {res.get('reclaimed_count', 0)} files safely from working SSD",
        details=res
    )
    return res

# ----------------- BACKUP DOCTOR & MIRROR REPAIR -----------------

@app.post("/api/sync/doctor/audit")
def doctor_audit_folders(payload: Dict[str, Any]):
    source_path = payload.get("source_path", "").strip()
    target_path = payload.get("target_path", "").strip()
    if not source_path or not target_path:
        raise HTTPException(status_code=400, detail="source_path and target_path are required.")
    try:
        return backup_doctor.audit_folders(source_path, target_path)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        logger.error(f"BackupDoctor audit error: {e}")
        raise HTTPException(status_code=500, detail=str(e))

@app.post("/api/sync/doctor/repair")
def doctor_start_repair(payload: Dict[str, Any]):
    source_path = payload.get("source_path", "").strip()
    target_path = payload.get("target_path", "").strip()
    mode = payload.get("mode", "corrupted_only")
    selected_files = payload.get("selected_files")
    if not source_path or not target_path:
        raise HTTPException(status_code=400, detail="source_path and target_path are required.")
    try:
        res = backup_doctor.start_repair(
            source_dir=source_path,
            target_dir=target_path,
            mode=mode,
            selected_rel_paths=selected_files
        )
        record_last_task(
            task_type="backup_doctor_repair",
            summary=f"Started {mode} repair from {Path(source_path).name} to {Path(target_path).name}",
            details=res
        )
        return res
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        logger.error(f"BackupDoctor repair error: {e}")
        raise HTTPException(status_code=500, detail=str(e))

@app.get("/api/sync/doctor/status")
def doctor_get_status():
    return backup_doctor.get_status()

@app.post("/api/sync/doctor/cancel")
def doctor_cancel_repair():
    success = backup_doctor.cancel_repair()
    return {"cancelled": success}

# ----------------- SMART ORGANIZER -----------------

@app.post("/api/organize/preview")
def preview_organize(payload: Dict[str, Any]):
    source_id = payload.get("source_id")
    target_root = payload.get("destination_root")
    pattern = payload.get("pattern", "{year}/{year}-{month}/{camera}/{filename}")
    if not source_id or not target_root:
        raise HTTPException(status_code=400, detail="Missing source_id or destination_root")
    return FileOrganizer.preview_organization(source_id, target_root, pattern)

@app.post("/api/organize/execute")
def execute_organize(payload: Dict[str, Any]):
    source_id = payload.get("source_id")
    target_root = payload.get("destination_root")
    pattern = payload.get("pattern", "{year}/{year}-{month}/{camera}/{filename}")
    action = payload.get("action", "move")
    if not source_id or not target_root:
        raise HTTPException(status_code=400, detail="Missing source_id or destination_root")
    plan = FileOrganizer.preview_organization(source_id, target_root, pattern)
    res = FileOrganizer.execute_organization(plan, operation=action)
    record_last_task(
        task_type="organize",
        summary=f"Organized {res.get('success_count', 0)} files to {Path(target_root).name}",
        details=res
    )
    return res

# ----------------- SESSION STATE & TASK MEMORY -----------------

@app.get("/api/session/state")
def api_get_session_state():
    return get_session_state()

@app.post("/api/session/state")
def api_save_session_state(payload: Dict[str, Any]):
    return save_session_state(payload)

# ----------------- APPLICATION LOGGING & MONITORING -----------------

@app.get("/api/logs/recent")
def api_get_recent_logs(lines: int = 150):
    if not LOG_FILE.exists():
        return {
            "path": str(LOG_FILE),
            "size_bytes": 0,
            "lines": ["No log entries recorded yet."]
        }
    try:
        size = LOG_FILE.stat().st_size
        with open(LOG_FILE, "r", encoding="utf-8", errors="replace") as f:
            all_lines = f.readlines()
            recent = all_lines[-lines:] if len(all_lines) > lines else all_lines
        lines_out = [line.rstrip("\r\n") for line in recent]
        if not lines_out:
            lines_out = ["Log file initialized. No entries recorded yet."]
        return {
            "path": str(LOG_FILE),
            "size_bytes": size,
            "lines": lines_out
        }
    except Exception as e:
        logger.error(f"Failed to read log file: {e}")
        return {
            "path": str(LOG_FILE),
            "size_bytes": 0,
            "lines": [f"Error reading log file: {e}"]
        }

@app.post("/api/logs/open")
def api_open_logs_folder():
    try:
        if os.name == "nt":
            os.startfile(str(LOGS_DIR))
        else:
            subprocess.Popen(["xdg-open", str(LOGS_DIR)])
        logger.info(f"Opened logs directory: {LOGS_DIR}")
        return {"status": "opened", "path": str(LOGS_DIR)}
    except Exception as e:
        logger.error(f"Failed to open logs directory: {e}")
        raise HTTPException(status_code=500, detail=f"Failed to open logs folder: {e}")

# ----------------- FACE FINDING & PEOPLE CATALOG -----------------

@app.post("/api/faces/scan")
def api_start_face_scan(req: FaceScanRequest):
    return face_engine.start_scan_job(
        source_id=req.source_id,
        folder_filter=req.folder,
        media_type_filter=req.media_type,
        step_sec=req.step_sec,
        force_rescan=req.force_rescan
    )

@app.get("/api/faces/scan/status")
def api_get_face_scan_status():
    return face_engine.scan_state

@app.post("/api/faces/scan/cancel")
def api_cancel_face_scan():
    return face_engine.cancel_scan()

@app.get("/api/faces/people")
def api_list_people(
    source_id: Optional[int] = None,
    folder: Optional[str] = None,
    filter: str = "all",
    sort: str = "count",
    media_type: str = "all"
):
    return face_engine.list_people(
        source_id=source_id,
        folder_filter=folder,
        filter_type=filter,
        sort_by=sort,
        media_type=media_type
    )

@app.post("/api/faces/people/{person_id}/find-everywhere")
def api_find_person_everywhere(person_id: int, payload: Optional[Dict[str, Any]] = None):
    step_sec = 1.5
    force_rescan = False
    source_id = None
    folder_filter = None
    media_type = "all"
    if payload:
        step_sec = float(payload.get("step_sec", 1.5))
        force_rescan = bool(payload.get("force_rescan", False))
        if payload.get("source_id") is not None and str(payload.get("source_id")).strip() != "":
            try:
                source_id = int(payload.get("source_id"))
            except ValueError:
                source_id = None
        folder_filter = payload.get("folder_filter") or None
        media_type = payload.get("media_type") or "all"
    try:
        return face_engine.start_target_scan(
            person_id=person_id,
            source_id=source_id,
            folder_filter=folder_filter,
            media_type_filter=media_type,
            step_sec=step_sec,
            force_rescan=force_rescan
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

@app.post("/api/faces/detect-preview")
async def api_detect_faces_preview(
    request: Request,
    file: Optional[UploadFile] = File(None),
    path: Optional[str] = Form(None)
):
    try:
        content_type = request.headers.get("content-type", "")
        img_bytes = None
        if content_type.startswith("application/json"):
            body = await request.json()
            if "path" in body and os.path.isfile(body["path"]):
                img_bytes = Path(body["path"]).read_bytes()
            elif "image_base64" in body:
                raw_b64 = body["image_base64"]
                if "," in raw_b64:
                    raw_b64 = raw_b64.split(",", 1)[1]
                import base64
                img_bytes = base64.b64decode(raw_b64)
        elif file:
            img_bytes = await file.read()
        elif path and os.path.isfile(path):
            img_bytes = Path(path).read_bytes()

        if not img_bytes:
            raise HTTPException(status_code=400, detail="Photo file or valid path required")

        preview_faces = face_engine.detect_faces_preview(img_bytes)
        return {"faces": preview_faces, "count": len(preview_faces)}
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        logger.error(f"Error previewing faces in uploaded file: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e))

@app.post("/api/faces/upload-and-find")
async def api_upload_and_find_face(
    request: Request,
    file: Optional[UploadFile] = File(None),
    path: Optional[str] = Form(None),
    name: Optional[str] = Form(None),
    face_index: int = Form(0),
    source_id: Optional[int] = Form(None),
    folder_filter: Optional[str] = Form(None),
    media_type: str = Form("all"),
    step_sec: float = Form(1.5),
    force_rescan: bool = Form(False)
):
    try:
        content_type = request.headers.get("content-type", "")
        filename = "upload.jpg"
        img_bytes = None
        person_name = name
        f_idx = face_index
        s_id = source_id
        f_filter = folder_filter
        m_type = media_type
        s_sec = step_sec
        f_rescan = force_rescan

        if content_type.startswith("application/json"):
            body = await request.json()
            person_name = body.get("name")
            f_idx = int(body.get("face_index", 0))
            if body.get("source_id") is not None and str(body.get("source_id")).strip() != "":
                try:
                    s_id = int(body.get("source_id"))
                except ValueError:
                    s_id = None
            f_filter = body.get("folder_filter") or None
            m_type = body.get("media_type") or "all"
            s_sec = float(body.get("step_sec", 1.5))
            f_rescan = bool(body.get("force_rescan", False))

            if "path" in body and os.path.isfile(body["path"]):
                filename = Path(body["path"]).name
                img_bytes = Path(body["path"]).read_bytes()
            elif "image_base64" in body:
                raw_b64 = body["image_base64"]
                if "," in raw_b64:
                    raw_b64 = raw_b64.split(",", 1)[1]
                import base64
                img_bytes = base64.b64decode(raw_b64)
        elif file:
            filename = file.filename or "upload.jpg"
            img_bytes = await file.read()
        elif path and os.path.isfile(path):
            filename = Path(path).name
            img_bytes = Path(path).read_bytes()

        if not img_bytes:
            raise HTTPException(status_code=400, detail="Photo file or valid path required")

        # 1. Register Person and face detection
        reg_info = face_engine.create_person_from_image(
            image_bytes=img_bytes,
            filename=filename,
            person_name=person_name,
            face_index=f_idx
        )

        person_id = reg_info["person_id"]

        # 2. Launch targeted scan across selected scope
        scan_info = face_engine.start_target_scan(
            person_id=person_id,
            source_id=s_id,
            folder_filter=f_filter,
            media_type_filter=m_type,
            step_sec=s_sec,
            force_rescan=f_rescan
        )

        return {
            "status": "started",
            "person": reg_info,
            "scan": scan_info
        }
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        logger.error(f"Error in upload-and-find: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e))

@app.get("/api/faces/by-file")
def api_get_faces_by_file(
    query: str = Query(..., description="Filename or partial path to inspect"),
    source_id: Optional[int] = Query(None),
    folder: Optional[str] = Query(None),
    media_type: str = Query("all"),
    limit: int = Query(10, ge=1, le=50)
):
    try:
        return face_engine.get_faces_by_filename(
            query=query,
            limit=limit,
            source_id=source_id,
            folder_filter=folder,
            media_type=media_type
        )
    except Exception as e:
        logger.error(f"Error searching faces by file '{query}': {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e))

@app.get("/api/faces/people/{person_id}")
def api_get_person(
    person_id: int,
    source_id: Optional[int] = Query(None),
    folder: Optional[str] = Query(None)
):
    try:
        return face_engine.get_person_details(person_id, source_id=source_id, folder_filter=folder)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))

@app.post("/api/faces/people/{person_id}/rename")
def api_rename_person(person_id: int, req: PersonRenameRequest):
    try:
        return face_engine.rename_person(person_id, req.name, sync_to_tags=req.sync_to_tags)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

@app.post("/api/faces/people/merge")
def api_merge_people(req: PersonMergeRequest):
    try:
        return face_engine.merge_people(req.target_person_id, req.source_person_ids)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

@app.delete("/api/faces/people/{person_id}")
def api_delete_person(person_id: int):
    success = face_engine.delete_person(person_id)
    return {"status": "deleted" if success else "failed"}

@app.post("/api/faces/faces/{face_id}/unlink")
def api_unlink_face(face_id: int):
    success = face_engine.unlink_face(face_id)
    return {"status": "unlinked" if success else "failed"}

@app.post("/api/faces/faces/{face_id}/assign")
def api_assign_face(face_id: int, req: FaceAssignRequest):
    try:
        success = face_engine.assign_face(face_id, req.target_person_id)
        return {"status": "assigned" if success else "failed"}
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

@app.post("/api/faces/people/{person_id}/avatar")
def api_set_person_avatar(person_id: int, payload: Dict[str, int]):
    face_id = payload.get("face_id")
    if not face_id:
        raise HTTPException(status_code=400, detail="Missing face_id")
    success = face_engine.set_person_avatar(person_id, face_id)
    return {"status": "updated" if success else "failed"}

@app.post("/api/faces/recluster")
def api_recluster_faces(payload: Optional[Dict[str, float]] = None):
    threshold = 0.40
    if payload and "threshold" in payload:
        threshold = float(payload["threshold"])
    return face_engine.cluster_unassigned_faces(threshold=threshold)

@app.get("/api/faces/thumbnail/{face_id}")
def api_get_face_thumbnail(face_id: int):
    thumb_path = resolve_cache_path(src.config.FACES_DIR, face_id, ".webp")
    if not thumb_path.is_file():
        thumb_path = resolve_cache_path(src.config.FACES_DIR, face_id, ".jpg")
    if not thumb_path.is_file():
        raise HTTPException(status_code=404, detail="Face thumbnail not found")
    media_type = "image/webp" if thumb_path.suffix.lower() == ".webp" else "image/jpeg"
    return FileResponse(str(thumb_path), media_type=media_type, headers=THUMB_CACHE_HEADERS)

# ----------------- SEMANTIC AI ENGINE (EMBEDDING GEMMA 2) -----------------

def check_semantic_available():
    if semantic_engine is None:
        raise HTTPException(status_code=503, detail="Semantic AI engine is unavailable on this system")

@app.get("/api/semantic/search")
def api_semantic_search(
    q: str = Query(..., description="Natural language search query"),
    source_id: Optional[int] = Query(None),
    folder: Optional[str] = Query(None),
    media_type: str = Query("all"),
    modality: str = Query("all"),
    limit: int = Query(50),
    min_score: float = Query(0.20)
):
    """Zero-shot cross-modal semantic search using EmbeddingGemma 2."""
    check_semantic_available()
    try:
        results = semantic_engine.search(
            query=q,
            source_id=source_id,
            folder_filter=folder,
            media_type=media_type,
            modality=modality,
            limit=limit,
            min_score=min_score
        )
        return {"query": q, "count": len(results), "results": results}
    except Exception as e:
        logger.error(f"Semantic search failed: {e}")
        raise HTTPException(status_code=500, detail=str(e))

@app.post("/api/semantic/similar")
def api_semantic_similar(req: SemanticSimilarRequest):
    """Reverse visual search ('Find More Like This') based on visual embeddings."""
    check_semantic_available()
    try:
        results = semantic_engine.find_similar(
            file_id=req.file_id,
            source_id=req.source_id,
            folder_filter=req.folder,
            limit=req.limit,
            min_score=req.min_score
        )
        return {"file_id": req.file_id, "count": len(results), "results": results}
    except Exception as e:
        logger.error(f"Similar search failed: {e}")
        raise HTTPException(status_code=500, detail=str(e))

@app.post("/api/semantic/script_match")
def api_semantic_script_match(req: ScriptMatchRequest):
    """Script-to-B-Roll Storyboard Matcher: splits script into beats and suggests clips."""
    check_semantic_available()
    try:
        beats = semantic_engine.match_script_to_broll(
            script_text=req.script_text,
            source_id=req.source_id,
            folder_filter=req.folder,
            limit_per_beat=req.limit_per_beat,
            min_score=req.min_score
        )
        return {"beats_count": len(beats), "beats": beats}
    except Exception as e:
        logger.error(f"Script match failed: {e}")
        raise HTTPException(status_code=500, detail=str(e))

@app.post("/api/semantic/index_scan")
def api_semantic_index_scan(req: SemanticIndexRequest):
    """Trigger background indexing of unscanned media files into EmbeddingGemma 2 vectors."""
    check_semantic_available()
    started = semantic_engine.start_background_scan(
        source_id=req.source_id,
        folder_filter=req.folder,
        media_type=req.media_type,
        force_rescan=req.force_rescan,
        step_sec=req.keyframe_step_sec
    )
    if not started:
        return {"status": "already_running", "message": "A scan is already in progress"}
    return {"status": "started", "message": "Semantic indexing started in background"}

@app.get("/api/semantic/status")
def api_semantic_status():
    """Get current background semantic indexing status and progress."""
    check_semantic_available()
    return semantic_engine.current_scan_progress

@app.post("/api/semantic/scan/pause")
def api_semantic_pause():
    check_semantic_available()
    semantic_engine.pause_scan()
    return {"status": "paused"}

@app.post("/api/semantic/scan/resume")
def api_semantic_resume():
    check_semantic_available()
    semantic_engine.resume_scan()
    return {"status": "resumed"}

@app.post("/api/semantic/scan/stop")
def api_semantic_stop():
    check_semantic_available()
    semantic_engine.stop_scan()
    return {"status": "stopping"}

@app.get("/api/semantic/duplicates")
def api_semantic_duplicates(
    source_id: Optional[int] = Query(None),
    folder: Optional[str] = Query(None),
    threshold: float = Query(0.88)
):
    """Semantic clustering to detect visual duplicates and redundant setups."""
    check_semantic_available()
    clusters = semantic_engine.find_semantic_duplicates(
        source_id=source_id,
        folder_filter=folder,
        similarity_threshold=threshold
    )
    return {"clusters_count": len(clusters), "clusters": clusters}

# Serve Frontend static assets
UI_DIR = BASE_DIR / "ui"
if UI_DIR.exists():
    app.mount("/", StaticFiles(directory=str(UI_DIR), html=True), name="ui")
