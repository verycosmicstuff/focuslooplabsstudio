# PROJECT_MAP: Focusloop Labs

## Stack
- **Backend**: Python 3.11, FastAPI, SQLite (WAL mode, memory temp_store, mmap).
- **Imaging & AI**: Google EmbeddingGemma 2 (CUDA RTX 3060, 256-d MRL), OpenCV YuNet/SFace, FFmpeg NVENC, Pillow, rawpy / exifread.
- **UI**: Native Desktop App (PyWebView + WebView2), Focusloop Studio dark dashboard.
- **Android Mobile App**: Kotlin, Jetpack Compose (Material 3 Dark Theme), Jetpack Media3 Transformer (hardware Snapdragon 8 Gen 2 HEVC `MediaCodec`), Scoped Storage.

## Architecture Map
- `src/core/`: `db.py` (WAL SQLite, indexes, migrations), `jobs.py` (JobManager, SSE), `models.py`, `tag_manager.py`, `logger.py`, `session.py`.
- `src/scanner/`: `indexer.py` (incremental rescan, $O(1)$ known files preload, folder_norm), `volume.py`, `meta_extractor.py` (sharded thumbnails).
- `src/analyzer/`: `face_engine.py` (vectorized centroid matching, WebP crops, chunked k-NN clustering), `semantic_engine.py`, `culler.py`, `deduper.py`.
- `src/sync/`: `doctor.py` (Backup Doctor), `tracker.py` (safe file reclaim).
- `src/transcoder/`: `engine.py` (NVENC H.265 transcoding).
- `src/organizer/`: `manager.py` (trash, moves, sidecars).
- `src/proofing/`: `watermarker.py`, `contact_sheet.py`, `presets.py`.
- `src/api/server.py`: REST API (security middleware, unified jobs, SSE events, cache stats & eviction).
- `src/gui/app_window.py`: Native WebView2 window with health-check readiness polling.
- `ui/`: Dark dashboard (`index.html`, `js/app.js`, `css/app.css`).
- `android/`: Native Android app (`com.focusloop.savespace`):
  - `data/`, `transcode/`, `delete/`, `service/`, `ui/`: Kotlin/Compose Media3 HEVC transcoder with 5-point verification & batch deletion.
- `quick_transcoder/`: Standalone Windows Explorer right-click H.265 transcoder (zero tie-in to Focusloop DB):
  - `launcher.py`: Single-instance Windows Mutex + HTTP `/api/ingest` multi-file burst coalescer + graceful shutdown + PyWebView dark window (`900x670`).
  - `app/`: `config.py` (direct FFmpeg binary resolution bypassing Chocolatey shims), `proc_guard.py` (Windows Job Object `KILL_ON_JOB_CLOSE` + tree pause/kill), `ledger.py` (`quick_history.db`), `advisor.py` (ffprobe suitability), `engine.py` (NVENC + 5-point verification + Zero-Bloat + Keep/After-Queue/Per-File Recycle Bin), `server.py`, `shell_integration.py` (HKCU cascading context menu with `Player` subcommands + SendTo + Start Menu shortcut).
  - `ui/`: Compact dark dashboard (`index.html`, `app.css`, `app.js`, `quick_transcode.ico`).

## Recent Changes
- Phases 3-7 & Transcoder Enhancements: Incremental rescan, cache sharding, unified `JobManager`, persistent `transcode_history`, Cross-Backup Fast Copy.
- Android Mobile App: Media3 hardware HEVC transcoder deployed to Galaxy S23.
- Quick Transcoder Hardening: Bypassed Chocolatey FFmpeg shims, added Windows Job Object + graceful shutdown/pause cleanup, fixed >15-file Explorer multi-select cap, added Start Menu shortcut, and added after-queue + one-click post-batch Recycle Bin cleanup.

## Active Objective
- Quick Transcoder hardened and installed (Start Menu + 100-file Explorer multi-select); ready for batch testing on `E:\qawwali gali`.
