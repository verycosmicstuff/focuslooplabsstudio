# PROJECT_MAP: Focusloop Labs

## Stack
- **Backend**: Python 3.11, FastAPI, SQLite (WAL mode, memory temp_store, mmap).
- **Imaging & AI**: Google EmbeddingGemma 2 (CUDA RTX 3060, 256-d MRL), OpenCV YuNet/SFace, FFmpeg NVENC, Pillow, rawpy / exifread.
- **UI**: Native Desktop App (PyWebView + WebView2), Focusloop Studio dark dashboard.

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

## Recent Changes
- Phases 3 & 4: Incremental rescan acceleration, vectorized centroid matching, unassigned pool.
- Phase 5: Cache sharding (`shard_path`, `resolve_cache_path`), 112px WebP quality 80 face crops, cache stats & eviction (`/api/cache/*`).
- Phase 6 & 7: Unified `JobManager` with SSE `/api/events`, fixed DB migration order for `folder_norm`, added health-check readiness polling in `app_window.py` to eliminate `ERR_CONNECTION_REFUSED` (88/88 tests passing).

## Active Objective
- Final verification with user and frontend SSE integration.
