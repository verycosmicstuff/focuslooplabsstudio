# PROJECT_MAP: Focusloop Labs

## Stack
- **Backend**: Python 3.11, FastAPI, SQLite (WAL mode).
- **Imaging & AI**: Google EmbeddingGemma 2 (BF16 RTX 3060 CUDA, 256-d MRL), FFmpeg NVENC, OpenCV (YuNet/SFace), Pillow, rawpy / exifread.
- **UI**: Native Desktop App (PyWebView + WebView2), Focusloop Studio dark dashboard.

## Architecture Map
- `src/core/`: `db.py` (WAL SQLite, media_embeddings, faces, notes), `models.py`, `tag_manager.py`, `logger.py`, `session.py`.
- `src/scanner/`: `indexer.py` (crawler), `volume.py` (UUID & mount aliasing), `meta_extractor.py`.
- `src/analyzer/`: `semantic_engine.py` (EmbeddingGemma 2, MRL, cross-modal search, script matcher), `culler.py`, `deduper.py`, `face_engine.py`.
- `src/sync/`: `doctor.py` (Backup Doctor & Mirror Repair), `tracker.py` (SSD space reclaim).
- `src/transcoder/`: `engine.py` (batch H.265 NVENC, job controls).
- `src/organizer/`: `manager.py` (trash, moves, sidecar bundling).
- `src/proofing/`: `watermarker.py`, `contact_sheet.py`, `presets.py`.
- `src/api/server.py`: REST API (semantic search, script matcher, similar, transcode, faces, sync doctor).
- `ui/`: Dark dashboard (`index.html`, `js/app.js`, `css/app.css`).

## Recent Changes
- Fixed critical D1 reclaim bug in `tracker.py` (enforcing different online source, disk presence, hash check, and batch exclusion).
- Closed S1-S4 security holes in `server.py` (removed wildcard CORS, added TrustedHostMiddleware, restricted open-system/thumbnails, sanitized explorer args).
- Added SQLite composite indexes, properly scoped write locks, and tracked `semantic_engine.py` with 503 fallback (74/74 unit tests passing).

## Active Objective
- Execute Phase 3 & 4: Implement incremental rescan (check size/mtime before hashing/ffprobe) and vectorized face centroid matching with unassigned face pool.
