# PROJECT_MAP: Focusloop Labs

## Stack
- **Backend**: Python 3.11, FastAPI, SQLite (WAL mode, memory temp_store, mmap).
- **Imaging & AI**: Google EmbeddingGemma 2 (CUDA RTX 3060, 256-d MRL), OpenCV YuNet/SFace, FFmpeg NVENC, Pillow, rawpy / exifread.
- **UI**: Native Desktop App (PyWebView + WebView2), Focusloop Studio dark dashboard.

## Architecture Map
- `src/core/`: `db.py` (WAL SQLite, indexes, high-perf PRAGMAs), `models.py`, `tag_manager.py`, `logger.py`, `session.py`.
- `src/scanner/`: `indexer.py` (incremental rescan, $O(1)$ known files preload, deletion sync, folder_norm), `volume.py`, `meta_extractor.py`.
- `src/analyzer/`: `face_engine.py` (vectorized centroid matching, unassigned pool, chunked k-NN clustering), `semantic_engine.py`, `culler.py`, `deduper.py`.
- `src/sync/`: `doctor.py` (Backup Doctor), `tracker.py` (safe file reclaim).
- `src/transcoder/`: `engine.py` (NVENC H.265 transcoding).
- `src/organizer/`: `manager.py` (trash, moves, sidecars).
- `src/proofing/`: `watermarker.py`, `contact_sheet.py`, `presets.py`.
- `src/api/server.py`: REST API (security middleware, face/scan/sync/semantic endpoints).
- `ui/`: Dark dashboard (`index.html`, `js/app.js`, `css/app.css`).

## Recent Changes
- Phases 1 & 2: Fixed D1 reclaim data-loss bug; closed S1-S4 security vulnerabilities; added composite DB indexes; scoped write locks.
- Phases 3 & 4: Implemented incremental rescan (bypassing unchanged files), `folder_norm` index queries, vectorized centroid matching (`people.centroid`, `people.face_count`), unassigned face pool, and chunked k-NN clustering (80/80 tests passing).

## Active Objective
- Execute Phase 5 & 6: Shard thumbnail/face crop cache directories, optimize face crops to WebP, and modularize server into APIRouter structure with unified SSE job management.
