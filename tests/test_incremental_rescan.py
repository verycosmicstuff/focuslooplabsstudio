import tempfile
import shutil
import time
import unittest
from pathlib import Path

import src.config
import src.core.db
from src.core.db import get_db, init_db, db_transaction, close_db
from src.scanner.indexer import SourceIndexer

class TestIncrementalRescan(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.mkdtemp(prefix="test_rescan_")
        self.drive_path = Path(self.temp_dir) / "media_drive"
        self.drive_path.mkdir(parents=True, exist_ok=True)

        self.orig_db_path = src.config.DB_PATH
        self.test_db_path = Path(self.temp_dir) / "test_indexer.db"
        src.config.DB_PATH = self.test_db_path
        src.core.db._thread_local.conn = None

        init_db()
        with db_transaction() as conn:
            cur = conn.cursor()
            cur.execute("DELETE FROM files")
            cur.execute("DELETE FROM sources")
            cur.execute("INSERT INTO sources (path, label, is_online) VALUES (?, 'Test Media', 1)", (str(self.drive_path),))
            self.source_id = cur.lastrowid

    def tearDown(self):
        close_db()
        src.config.DB_PATH = self.orig_db_path
        src.core.db._thread_local.conn = None
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def test_first_scan_and_incremental_rescan(self):
        # Create test media files
        subfolder = self.drive_path / "Sub" / "Travel"
        subfolder.mkdir(parents=True, exist_ok=True)

        file1 = subfolder / "beach.jpg"
        file2 = subfolder / "sunset.jpg"
        file3 = self.drive_path / "vlog.mp4"

        file1.write_bytes(b"JPEG_MOCK_1" * 100)
        file2.write_bytes(b"JPEG_MOCK_2" * 200)
        file3.write_bytes(b"MP4_MOCK_3" * 300)

        indexer = SourceIndexer(self.source_id, str(self.drive_path))
        indexer.scan()

        self.assertEqual(indexer.scanned_count, 3)

        conn = get_db()
        cur = conn.cursor()
        cur.execute("SELECT filename, folder_norm, status, size_bytes FROM files WHERE source_id = ?", (self.source_id,))
        rows = cur.fetchall()
        self.assertEqual(len(rows), 3)

        # Check folder_norm is normalized (forward slashes, lowercase)
        row_map = {r["filename"]: r for r in rows}
        self.assertIn("beach.jpg", row_map)
        beach_norm = row_map["beach.jpg"]["folder_norm"]
        self.assertTrue(beach_norm.endswith("sub/travel"))
        self.assertNotIn("\\", beach_norm)

        # 2. Rescan without changes (all 3 should be skipped by O(1) size & mtime check)
        rescan_indexer = SourceIndexer(self.source_id, str(self.drive_path))
        rescan_indexer.scan()
        self.assertEqual(rescan_indexer.scanned_count, 3)

        cur.execute("SELECT COUNT(*) FROM files WHERE source_id = ? AND status = 'active'", (self.source_id,))
        self.assertEqual(cur.fetchone()[0], 3)

        # 3. Modify a file (change size/content)
        time.sleep(1.1)  # Ensure mtime changes
        file1.write_bytes(b"JPEG_MOCK_1_MODIFIED" * 200)
        new_size = file1.stat().st_size

        mod_indexer = SourceIndexer(self.source_id, str(self.drive_path))
        mod_indexer.scan()
        self.assertEqual(mod_indexer.scanned_count, 3)

        cur.execute("SELECT size_bytes FROM files WHERE source_id = ? AND filename = 'beach.jpg'", (self.source_id,))
        updated_row = cur.fetchone()
        self.assertEqual(updated_row["size_bytes"], new_size)

        # 4. Delete a file from disk and scan
        file2.unlink()
        del_indexer = SourceIndexer(self.source_id, str(self.drive_path))
        del_indexer.scan()

        # file2 should be marked status = 'deleted'
        cur.execute("SELECT status FROM files WHERE source_id = ? AND filename = 'sunset.jpg'", (self.source_id,))
        del_row = cur.fetchone()
        self.assertEqual(del_row["status"], "deleted")

        cur.execute("SELECT status FROM files WHERE source_id = ? AND filename = 'beach.jpg'", (self.source_id,))
        self.assertEqual(cur.fetchone()["status"], "active")

if __name__ == "__main__":
    unittest.main()
