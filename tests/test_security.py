import tempfile
import shutil
import unittest
from pathlib import Path
from fastapi.testclient import TestClient

from src.api.server import app
from src.core.db import init_db, db_transaction

import src.config
import src.core.db

client = TestClient(app)

class TestSecurityEndpoints(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.mkdtemp(prefix="test_security_")
        self.library_dir = Path(self.temp_dir) / "library"
        self.outside_dir = Path(self.temp_dir) / "outside"
        self.library_dir.mkdir()
        self.outside_dir.mkdir()

        self.orig_db_path = src.config.DB_PATH
        self.test_db_path = Path(self.temp_dir) / "test_sec.db"
        src.config.DB_PATH = self.test_db_path
        src.core.db._thread_local.conn = None

        init_db()
        with db_transaction() as conn:
            cur = conn.cursor()
            cur.execute("DELETE FROM files")
            cur.execute("DELETE FROM sources")
            cur.execute("INSERT INTO sources (path, label, is_online) VALUES (?, 'Test Lib', 1)", (str(self.library_dir),))
            self.source_id = cur.lastrowid

    def tearDown(self):
        src.core.db.close_db()
        src.config.DB_PATH = self.orig_db_path
        src.core.db._thread_local.conn = None
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def test_open_system_blocks_executable(self):
        """Verifies that attempting to launch an executable returns 403 Forbidden."""
        fake_exe = self.library_dir / "malicious.exe"
        fake_exe.write_bytes(b"MZ_FAKE_EXE")

        resp = client.post("/api/files/open-system", json={"path": str(fake_exe)})
        self.assertEqual(resp.status_code, 403)
        self.assertIn("prohibited", resp.json()["detail"].lower())

    def test_open_system_blocks_outside_path(self):
        """Verifies that attempting to launch a file outside registered sources returns 403."""
        outside_media = self.outside_dir / "secret.mp4"
        outside_media.write_bytes(b"VIDEO")

        resp = client.post("/api/files/open-system", json={"path": str(outside_media)})
        self.assertEqual(resp.status_code, 403)
        self.assertIn("outside registered sources", resp.json()["detail"].lower())

    def test_thumbnail_by_path_blocks_outside_path(self):
        """Verifies that requesting a thumbnail for a file outside registered libraries returns 403."""
        private_photo = self.outside_dir / "private.jpg"
        private_photo.write_bytes(b"PRIVATE_JPEG")

        resp = client.get("/api/thumbnail_by_path", params={"path": str(private_photo)})
        self.assertEqual(resp.status_code, 403)
        self.assertIn("outside registered sources", resp.json()["detail"].lower())

    def test_trusted_host_blocks_unauthorized_host(self):
        """Verifies that DNS rebinding with unknown Host headers is rejected by TrustedHostMiddleware."""
        resp = client.get("/api/health", headers={"Host": "attacker.com"})
        self.assertEqual(resp.status_code, 400)
