import tempfile
import shutil
import unittest
from pathlib import Path

from src.core.db import get_db, init_db, db_transaction
from src.sync.tracker import SyncTracker
from src.scanner.indexer import compute_fast_hash, compute_full_hash

import src.config
import src.core.db

class TestReclaimSafety(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.mkdtemp(prefix="test_reclaim_safety_")
        self.drive_a = Path(self.temp_dir) / "drive_a"
        self.drive_b = Path(self.temp_dir) / "drive_b"
        self.drive_a.mkdir()
        self.drive_b.mkdir()

        self.orig_db_path = src.config.DB_PATH
        self.test_db_path = Path(self.temp_dir) / "test_reclaim.db"
        src.config.DB_PATH = self.test_db_path
        src.core.db._thread_local.conn = None

        init_db()
        with db_transaction() as conn:
            cur = conn.cursor()
            cur.execute("DELETE FROM files")
            cur.execute("DELETE FROM sources")

            # Source 1: Local working drive A
            cur.execute("INSERT INTO sources (path, label, is_online) VALUES (?, 'Drive A', 1)", (str(self.drive_a),))
            self.source_a_id = cur.lastrowid

            # Source 2: External backup drive B
            cur.execute("INSERT INTO sources (path, label, is_online) VALUES (?, 'Drive B', 1)", (str(self.drive_b),))
            self.source_b_id = cur.lastrowid

    def tearDown(self):
        src.core.db.close_db()
        src.config.DB_PATH = self.orig_db_path
        src.core.db._thread_local.conn = None
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def test_reclaim_skips_same_source_duplicate(self):
        """Verifies that an identical duplicate on the SAME source is NOT treated as a backup."""
        file1 = self.drive_a / "clip1.mp4"
        file2 = self.drive_a / "clip1_copy.mp4"
        content = b"VIDEO_CONTENT_12345" * 100
        file1.write_bytes(content)
        file2.write_bytes(content)

        fast_h = compute_fast_hash(str(file1), len(content))
        full_h = compute_full_hash(str(file1))

        with db_transaction() as conn:
            cur = conn.cursor()
            cur.execute("""
                INSERT INTO files (source_id, rel_path, abs_path, filename, ext, size_bytes, mtime, ctime, media_type, fast_hash, full_hash, status)
                VALUES (?, 'clip1.mp4', ?, 'clip1.mp4', '.mp4', ?, 1.0, 1.0, 'video', ?, ?, 'active')
            """, (self.source_a_id, str(file1), len(content), fast_h, full_h))
            fid1 = cur.lastrowid

            cur.execute("""
                INSERT INTO files (source_id, rel_path, abs_path, filename, ext, size_bytes, mtime, ctime, media_type, fast_hash, full_hash, status)
                VALUES (?, 'clip1_copy.mp4', ?, 'clip1_copy.mp4', '.mp4', ?, 1.0, 1.0, 'video', ?, ?, 'active')
            """, (self.source_a_id, str(file2), len(content), fast_h, full_h))
            fid2 = cur.lastrowid

        res = SyncTracker.reclaim_safe_files([fid1], action="trash")
        self.assertEqual(res["reclaimed_count"], 0)
        self.assertTrue(file1.exists(), "File 1 should not be deleted because copy is on the same drive")

    def test_reclaim_skips_when_backup_missing_on_disk(self):
        """Verifies that if a backup row exists in SQLite but file is missing on disk, reclaim is blocked."""
        file_a = self.drive_a / "clip_a.mp4"
        content = b"ORIGINAL_VIDEO_DATA" * 50
        file_a.write_bytes(content)

        # File B does NOT exist on disk!
        missing_b = self.drive_b / "clip_b.mp4"

        fast_h = compute_fast_hash(str(file_a), len(content))
        full_h = compute_full_hash(str(file_a))

        with db_transaction() as conn:
            cur = conn.cursor()
            cur.execute("""
                INSERT INTO files (source_id, rel_path, abs_path, filename, ext, size_bytes, mtime, ctime, media_type, fast_hash, full_hash, status)
                VALUES (?, 'clip_a.mp4', ?, 'clip_a.mp4', '.mp4', ?, 1.0, 1.0, 'video', ?, ?, 'active')
            """, (self.source_a_id, str(file_a), len(content), fast_h, full_h))
            fid_a = cur.lastrowid

            cur.execute("""
                INSERT INTO files (source_id, rel_path, abs_path, filename, ext, size_bytes, mtime, ctime, media_type, fast_hash, full_hash, status)
                VALUES (?, 'clip_b.mp4', ?, 'clip_b.mp4', '.mp4', ?, 1.0, 1.0, 'video', ?, ?, 'active')
            """, (self.source_b_id, str(missing_b), len(content), fast_h, full_h))

        res = SyncTracker.reclaim_safe_files([fid_a], action="trash")
        self.assertEqual(res["reclaimed_count"], 0)
        self.assertTrue(file_a.exists(), "File A must not be purged when physical backup is missing on disk")

    def test_reclaim_skips_when_backup_source_is_offline(self):
        """Verifies that if the backup drive is marked offline, reclaim is blocked."""
        file_a = self.drive_a / "photo.jpg"
        file_b = self.drive_b / "photo.jpg"
        content = b"JPEG_DATA_ABC" * 40
        file_a.write_bytes(content)
        file_b.write_bytes(content)

        fast_h = compute_fast_hash(str(file_a), len(content))
        full_h = compute_full_hash(str(file_a))

        with db_transaction() as conn:
            cur = conn.cursor()
            # Mark source B as offline
            cur.execute("UPDATE sources SET is_online = 0 WHERE id = ?", (self.source_b_id,))
            cur.execute("""
                INSERT INTO files (source_id, rel_path, abs_path, filename, ext, size_bytes, mtime, ctime, media_type, fast_hash, full_hash, status)
                VALUES (?, 'photo.jpg', ?, 'photo.jpg', '.jpg', ?, 1.0, 1.0, 'photo', ?, ?, 'active')
            """, (self.source_a_id, str(file_a), len(content), fast_h, full_h))
            fid_a = cur.lastrowid

            cur.execute("""
                INSERT INTO files (source_id, rel_path, abs_path, filename, ext, size_bytes, mtime, ctime, media_type, fast_hash, full_hash, status)
                VALUES (?, 'photo.jpg', ?, 'photo.jpg', '.jpg', ?, 1.0, 1.0, 'photo', ?, ?, 'active')
            """, (self.source_b_id, str(file_b), len(content), fast_h, full_h))

        res = SyncTracker.reclaim_safe_files([fid_a], action="trash")
        self.assertEqual(res["reclaimed_count"], 0)
        self.assertTrue(file_a.exists(), "File A must not be purged when backup drive is offline")

    def test_reclaim_skips_when_both_in_same_batch(self):
        """Verifies that selecting both copy A and copy B in the same purge batch does not wipe out both."""
        file_a = self.drive_a / "shared.mp4"
        file_b = self.drive_b / "shared.mp4"
        content = b"SHARED_DATA" * 50
        file_a.write_bytes(content)
        file_b.write_bytes(content)

        fast_h = compute_fast_hash(str(file_a), len(content))
        full_h = compute_full_hash(str(file_a))

        with db_transaction() as conn:
            cur = conn.cursor()
            cur.execute("""
                INSERT INTO files (source_id, rel_path, abs_path, filename, ext, size_bytes, mtime, ctime, media_type, fast_hash, full_hash, status)
                VALUES (?, 'shared.mp4', ?, 'shared.mp4', '.mp4', ?, 1.0, 1.0, 'video', ?, ?, 'active')
            """, (self.source_a_id, str(file_a), len(content), fast_h, full_h))
            fid_a = cur.lastrowid

            cur.execute("""
                INSERT INTO files (source_id, rel_path, abs_path, filename, ext, size_bytes, mtime, ctime, media_type, fast_hash, full_hash, status)
                VALUES (?, 'shared.mp4', ?, 'shared.mp4', '.mp4', ?, 1.0, 1.0, 'video', ?, ?, 'active')
            """, (self.source_b_id, str(file_b), len(content), fast_h, full_h))
            fid_b = cur.lastrowid

        # Trying to purge BOTH files at the same time:
        res = SyncTracker.reclaim_safe_files([fid_a, fid_b], action="trash")
        self.assertEqual(res["reclaimed_count"], 0)
        self.assertTrue(file_a.exists())
        self.assertTrue(file_b.exists())

    def test_reclaim_succeeds_with_verified_external_backup(self):
        """Verifies that when drive B is online, file exists, and hash matches, file A is safely purged."""
        file_a = self.drive_a / "good.mp4"
        file_b = self.drive_b / "good.mp4"
        content = b"REAL_VALID_STREAM" * 60
        file_a.write_bytes(content)
        file_b.write_bytes(content)

        fast_h = compute_fast_hash(str(file_a), len(content))
        full_h = compute_full_hash(str(file_a))

        with db_transaction() as conn:
            cur = conn.cursor()
            cur.execute("""
                INSERT INTO files (source_id, rel_path, abs_path, filename, ext, size_bytes, mtime, ctime, media_type, fast_hash, full_hash, status)
                VALUES (?, 'good.mp4', ?, 'good.mp4', '.mp4', ?, 1.0, 1.0, 'video', ?, ?, 'active')
            """, (self.source_a_id, str(file_a), len(content), fast_h, full_h))
            fid_a = cur.lastrowid

            cur.execute("""
                INSERT INTO files (source_id, rel_path, abs_path, filename, ext, size_bytes, mtime, ctime, media_type, fast_hash, full_hash, status)
                VALUES (?, 'good.mp4', ?, 'good.mp4', '.mp4', ?, 1.0, 1.0, 'video', ?, ?, 'active')
            """, (self.source_b_id, str(file_b), len(content), fast_h, full_h))

        # Reclaim only fid_a
        res = SyncTracker.reclaim_safe_files([fid_a], action="trash")
        self.assertEqual(res["reclaimed_count"], 1)
        self.assertTrue(file_b.exists(), "External backup on drive B must remain untouched")
