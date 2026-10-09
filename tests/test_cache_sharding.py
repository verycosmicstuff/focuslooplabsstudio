import tempfile
import shutil
import unittest
from pathlib import Path
import numpy as np
import cv2
from fastapi.testclient import TestClient

import src.config
import src.core.db
from src.config import shard_path, resolve_cache_path
from src.core.db import get_db, init_db, db_transaction, close_db
from src.analyzer.face_engine import FaceEngine
from src.api.server import app

class TestCacheShardingAndWebP(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.mkdtemp(prefix="test_sharding_")
        self.orig_db_path = src.config.DB_PATH
        self.orig_thumbs = src.config.THUMBNAILS_DIR
        self.orig_faces = src.config.FACES_DIR

        self.test_db_path = Path(self.temp_dir) / "test_sharding.db"
        self.test_thumbs = Path(self.temp_dir) / "thumbnails"
        self.test_faces = Path(self.temp_dir) / "faces"
        self.test_thumbs.mkdir(parents=True, exist_ok=True)
        self.test_faces.mkdir(parents=True, exist_ok=True)

        src.config.DB_PATH = self.test_db_path
        src.config.THUMBNAILS_DIR = self.test_thumbs
        src.config.FACES_DIR = self.test_faces
        src.core.db._thread_local.conn = None

        init_db()
        self.client = TestClient(app)

    def tearDown(self):
        close_db()
        src.config.DB_PATH = self.orig_db_path
        src.config.THUMBNAILS_DIR = self.orig_thumbs
        src.config.FACES_DIR = self.orig_faces
        src.core.db._thread_local.conn = None
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def test_shard_path_structure(self):
        base = Path("C:/cache")
        # 12345 should format as 00012345: last 2 chars = "45", next 2 = "23"
        p = shard_path(base, 12345, ".jpg")
        self.assertEqual(p, base / "45" / "23" / "00012345.jpg")

        # String key
        p_str = shard_path(base, "item9876", ".webp")
        self.assertEqual(p_str, base / "76" / "98" / "item9876.webp")

    def test_resolve_cache_path_lazy_migration(self):
        base = self.test_thumbs
        # Create a legacy flat thumbnail
        flat_thumb = base / "42.jpg"
        flat_thumb.write_bytes(b"MOCK_JPEG_CONTENT")

        # Resolving should detect flat file, migrate it, and return sharded path
        resolved = resolve_cache_path(base, 42, ".jpg")
        expected_sharded = shard_path(base, 42, ".jpg")

        self.assertEqual(resolved, expected_sharded)
        self.assertTrue(resolved.is_file())
        self.assertEqual(resolved.read_bytes(), b"MOCK_JPEG_CONTENT")
        self.assertFalse(flat_thumb.is_file())  # Flat file moved

    def test_resolve_cache_path_webp_fallback(self):
        base = self.test_faces
        sharded_webp = shard_path(base, 100, ".webp")
        sharded_webp.parent.mkdir(parents=True, exist_ok=True)
        sharded_webp.write_bytes(b"MOCK_WEBP_DATA")

        # Asking for .jpg should still find .webp if it exists
        resolved = resolve_cache_path(base, 100, ".jpg")
        self.assertEqual(resolved, sharded_webp)
        self.assertTrue(resolved.is_file())

    def test_face_engine_creates_webp_sharded_crop(self):
        engine = FaceEngine()
        crop_arr = (np.random.rand(150, 150, 3) * 255).astype(np.uint8)

        engine.detect_and_embed_image = lambda path: [{
            "box": (10, 10, 100, 100),
            "confidence": 0.95,
            "embedding": np.random.randn(128).astype(np.float32).tobytes(),
            "crop": crop_arr,
            "timestamp_sec": 0.0
        }]

        with db_transaction() as conn:
            cur = conn.cursor()
            cur.execute("INSERT INTO sources (id, path, label) VALUES (1, 'mock', 'Mock')")
            cur.execute("""
                INSERT INTO files (id, source_id, rel_path, abs_path, filename, ext, size_bytes, mtime, ctime, media_type, status)
                VALUES (1, 1, 'mock.jpg', 'mock/mock.jpg', 'mock.jpg', '.jpg', 100, 1000, 1000, 'photo', 'active')
            """)

        stored = engine.process_file_faces(1, Path("mock/mock.jpg"), "photo")
        self.assertEqual(stored, 1)

        conn = get_db()
        cur = conn.cursor()
        cur.execute("SELECT id, thumbnail_path FROM face_detections LIMIT 1")
        face_row = cur.fetchone()
        face_id = face_row["id"]
        self.assertTrue(face_row["thumbnail_path"].endswith(".webp"))

        # Verify the saved crop file on disk is in the sharded path and is valid WebP
        expected_path = shard_path(self.test_faces, face_id, ".webp")
        self.assertTrue(expected_path.is_file())

        header = expected_path.read_bytes()[:12]
        self.assertTrue(header.startswith(b"RIFF") and header[8:12] == b"WEBP")

        # Test API endpoint returns 200 and image/webp
        resp = self.client.get(f"/api/faces/thumbnail/{face_id}")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.headers["content-type"], "image/webp")

    def test_cache_stats_and_cleanup(self):
        # Insert active file record so file_id=1 is recognized as active
        with db_transaction() as conn:
            cur = conn.cursor()
            cur.execute("INSERT INTO sources (id, path, label) VALUES (1, 'mock', 'Mock')")
            cur.execute("""
                INSERT INTO files (id, source_id, rel_path, abs_path, filename, ext, size_bytes, mtime, ctime, media_type, status)
                VALUES (1, 1, 'mock.jpg', 'mock/mock.jpg', 'mock.jpg', '.jpg', 100, 1000, 1000, 'photo', 'active')
            """)

        # Create active thumbnail
        active_thumb = shard_path(self.test_thumbs, 1, ".jpg")
        active_thumb.parent.mkdir(parents=True, exist_ok=True)
        active_thumb.write_bytes(b"ACTIVE_THUMB_DATA")

        # Create orphan thumbnail (not in files table)
        orphan_thumb = shard_path(self.test_thumbs, 9999, ".jpg")
        orphan_thumb.parent.mkdir(parents=True, exist_ok=True)
        orphan_thumb.write_bytes(b"ORPHAN_THUMB_DATA")

        # Stats endpoint
        resp_stats = self.client.get("/api/cache/stats")
        self.assertEqual(resp_stats.status_code, 200)
        stats = resp_stats.json()
        self.assertGreaterEqual(stats["thumbnails_count"], 2)
        self.assertGreaterEqual(stats["thumbnails_bytes"], len(b"ACTIVE_THUMB_DATA") + len(b"ORPHAN_THUMB_DATA"))

        # Cleanup endpoint
        resp_cleanup = self.client.post("/api/cache/cleanup?older_than_days=0&remove_orphans=true")
        self.assertEqual(resp_cleanup.status_code, 200)
        cleanup_res = resp_cleanup.json()
        self.assertGreaterEqual(cleanup_res["removed_files"], 1)

        # Orphan should be gone, active should remain
        self.assertFalse(orphan_thumb.exists())
        self.assertTrue(active_thumb.exists())

if __name__ == "__main__":
    unittest.main()
