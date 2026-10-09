import tempfile
import shutil
import unittest
from pathlib import Path
import numpy as np

import src.config
import src.core.db
from src.core.db import get_db, init_db, db_transaction, close_db
from src.analyzer.face_engine import FaceEngine

class TestFaceCentroidsAndClustering(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.mkdtemp(prefix="test_centroids_")
        self.orig_db_path = src.config.DB_PATH
        self.orig_faces_dir = src.config.FACES_DIR

        self.test_db_path = Path(self.temp_dir) / "test_centroids.db"
        self.test_faces_dir = Path(self.temp_dir) / "faces"
        self.test_faces_dir.mkdir(parents=True, exist_ok=True)

        src.config.DB_PATH = self.test_db_path
        src.config.FACES_DIR = self.test_faces_dir
        src.core.db._thread_local.conn = None

        init_db()
        self.engine = FaceEngine()

        with db_transaction() as conn:
            cur = conn.cursor()
            cur.execute("DELETE FROM face_detections")
            cur.execute("DELETE FROM people")
            cur.execute("DELETE FROM files")
            cur.execute("DELETE FROM sources")

            cur.execute("INSERT INTO sources (id, path, label) VALUES (1, 'mock', 'Mock')")
            cur.execute("""
                INSERT INTO files (id, source_id, rel_path, abs_path, filename, ext, size_bytes, mtime, ctime, media_type, status)
                VALUES (1, 1, 'test.jpg', 'mock/test.jpg', 'test.jpg', '.jpg', 100, 1000, 1000, 'photo', 'active')
            """)

    def tearDown(self):
        close_db()
        src.config.DB_PATH = self.orig_db_path
        src.config.FACES_DIR = self.orig_faces_dir
        src.core.db._thread_local.conn = None
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def _norm_vec(self, seed: int) -> np.ndarray:
        rng = np.random.RandomState(seed)
        v = rng.randn(128).astype(np.float32)
        return v / np.linalg.norm(v)

    def test_recompute_person_centroid(self):
        v1 = self._norm_vec(10)
        v2 = self._norm_vec(11)

        with db_transaction() as conn:
            cur = conn.cursor()
            cur.execute("INSERT INTO people (id, name) VALUES (1, 'Alice')")
            cur.execute("""
                INSERT INTO face_detections (id, file_id, person_id, timestamp_sec, box_x, box_y, box_w, box_h, confidence, embedding, thumbnail_path)
                VALUES (101, 1, 1, 0, 10, 10, 50, 50, 0.95, ?, '')
            """, (v1.tobytes(),))
            cur.execute("""
                INSERT INTO face_detections (id, file_id, person_id, timestamp_sec, box_x, box_y, box_w, box_h, confidence, embedding, thumbnail_path)
                VALUES (102, 1, 1, 0, 10, 10, 50, 50, 0.95, ?, '')
            """, (v2.tobytes(),))

            FaceEngine._recompute_person_centroid(cur, 1)

        conn = get_db()
        cur = conn.cursor()
        cur.execute("SELECT centroid, face_count FROM people WHERE id = 1")
        row = cur.fetchone()
        self.assertEqual(row["face_count"], 2)
        stored_centroid = np.frombuffer(row["centroid"], dtype=np.float32)
        expected = (v1 + v2) / np.linalg.norm(v1 + v2)
        np.testing.assert_allclose(stored_centroid, expected, atol=1e-5)

    def test_merge_people_updates_centroid(self):
        v1 = self._norm_vec(20)
        v2 = self._norm_vec(21)

        with db_transaction() as conn:
            cur = conn.cursor()
            cur.execute("INSERT INTO people (id, name) VALUES (1, 'Target')")
            cur.execute("INSERT INTO people (id, name) VALUES (2, 'Source')")
            cur.execute("""
                INSERT INTO face_detections (id, file_id, person_id, timestamp_sec, box_x, box_y, box_w, box_h, confidence, embedding, thumbnail_path)
                VALUES (201, 1, 1, 0, 10, 10, 50, 50, 0.95, ?, '')
            """, (v1.tobytes(),))
            cur.execute("""
                INSERT INTO face_detections (id, file_id, person_id, timestamp_sec, box_x, box_y, box_w, box_h, confidence, embedding, thumbnail_path)
                VALUES (202, 1, 2, 0, 10, 10, 50, 50, 0.95, ?, '')
            """, (v2.tobytes(),))

        res = self.engine.merge_people(1, [2])
        self.assertEqual(res["faces_merged"], 1)

        conn = get_db()
        cur = conn.cursor()
        cur.execute("SELECT centroid, face_count FROM people WHERE id = 1")
        target_row = cur.fetchone()
        self.assertEqual(target_row["face_count"], 2)
        stored_centroid = np.frombuffer(target_row["centroid"], dtype=np.float32)
        expected = (v1 + v2) / np.linalg.norm(v1 + v2)
        np.testing.assert_allclose(stored_centroid, expected, atol=1e-5)

        # Person 2 should be deleted
        cur.execute("SELECT id FROM people WHERE id = 2")
        self.assertIsNone(cur.fetchone())

    def test_unlink_face_updates_centroid(self):
        v1 = self._norm_vec(30)
        v2 = self._norm_vec(31)

        with db_transaction() as conn:
            cur = conn.cursor()
            cur.execute("INSERT INTO people (id, name) VALUES (1, 'Bob')")
            cur.execute("""
                INSERT INTO face_detections (id, file_id, person_id, timestamp_sec, box_x, box_y, box_w, box_h, confidence, embedding, thumbnail_path)
                VALUES (301, 1, 1, 0, 10, 10, 50, 50, 0.95, ?, '')
            """, (v1.tobytes(),))
            cur.execute("""
                INSERT INTO face_detections (id, file_id, person_id, timestamp_sec, box_x, box_y, box_w, box_h, confidence, embedding, thumbnail_path)
                VALUES (302, 1, 1, 0, 10, 10, 50, 50, 0.95, ?, '')
            """, (v2.tobytes(),))
            FaceEngine._recompute_person_centroid(cur, 1)

        # Unlink face 302
        success = self.engine.unlink_face(302)
        self.assertTrue(success)

        conn = get_db()
        cur = conn.cursor()
        cur.execute("SELECT centroid, face_count FROM people WHERE id = 1")
        row = cur.fetchone()
        self.assertEqual(row["face_count"], 1)
        stored_centroid = np.frombuffer(row["centroid"], dtype=np.float32)
        np.testing.assert_allclose(stored_centroid, v1, atol=1e-5)

        # Face 302 should have person_id = NULL
        cur.execute("SELECT person_id FROM face_detections WHERE id = 302")
        self.assertIsNone(cur.fetchone()["person_id"])

    def test_assign_face_updates_both_centroids(self):
        v1 = self._norm_vec(40)
        v2 = self._norm_vec(41)

        with db_transaction() as conn:
            cur = conn.cursor()
            cur.execute("INSERT INTO people (id, name) VALUES (1, 'Person 1')")
            cur.execute("INSERT INTO people (id, name) VALUES (2, 'Person 2')")
            cur.execute("""
                INSERT INTO face_detections (id, file_id, person_id, timestamp_sec, box_x, box_y, box_w, box_h, confidence, embedding, thumbnail_path)
                VALUES (401, 1, 1, 0, 10, 10, 50, 50, 0.95, ?, '')
            """, (v1.tobytes(),))
            cur.execute("""
                INSERT INTO face_detections (id, file_id, person_id, timestamp_sec, box_x, box_y, box_w, box_h, confidence, embedding, thumbnail_path)
                VALUES (402, 1, 1, 0, 10, 10, 50, 50, 0.95, ?, '')
            """, (v2.tobytes(),))
            FaceEngine._recompute_person_centroid(cur, 1)
            FaceEngine._recompute_person_centroid(cur, 2)

        # Reassign face 402 from Person 1 to Person 2
        self.engine.assign_face(402, 2)

        conn = get_db()
        cur = conn.cursor()
        cur.execute("SELECT face_count, centroid FROM people WHERE id = 1")
        p1 = cur.fetchone()
        self.assertEqual(p1["face_count"], 1)
        np.testing.assert_allclose(np.frombuffer(p1["centroid"], dtype=np.float32), v1, atol=1e-5)

        cur.execute("SELECT face_count, centroid FROM people WHERE id = 2")
        p2 = cur.fetchone()
        self.assertEqual(p2["face_count"], 1)
        np.testing.assert_allclose(np.frombuffer(p2["centroid"], dtype=np.float32), v2, atol=1e-5)

    def test_cluster_unassigned_faces_keeps_singletons_unassigned(self):
        # Create base vector for cluster A (2 similar faces)
        base_a = self._norm_vec(50)
        # Small perturbation so similarity ~ 0.95
        noise = np.random.RandomState(51).randn(128).astype(np.float32) * 0.05
        face_a1 = base_a
        face_a2 = (base_a + noise) / np.linalg.norm(base_a + noise)

        # Singleton face completely orthogonal/different
        face_single = self._norm_vec(99)

        with db_transaction() as conn:
            cur = conn.cursor()
            cur.execute("""
                INSERT INTO face_detections (id, file_id, person_id, timestamp_sec, box_x, box_y, box_w, box_h, confidence, embedding, thumbnail_path)
                VALUES (501, 1, NULL, 0, 10, 10, 50, 50, 0.95, ?, '')
            """, (face_a1.tobytes(),))
            cur.execute("""
                INSERT INTO face_detections (id, file_id, person_id, timestamp_sec, box_x, box_y, box_w, box_h, confidence, embedding, thumbnail_path)
                VALUES (502, 1, NULL, 0, 10, 10, 50, 50, 0.95, ?, '')
            """, (face_a2.tobytes(),))
            cur.execute("""
                INSERT INTO face_detections (id, file_id, person_id, timestamp_sec, box_x, box_y, box_w, box_h, confidence, embedding, thumbnail_path)
                VALUES (503, 1, NULL, 0, 10, 10, 50, 50, 0.95, ?, '')
            """, (face_single.tobytes(),))

        res = self.engine.cluster_unassigned_faces(threshold=0.45, min_cluster_size=2)
        self.assertEqual(res["clusters_formed"], 1)
        self.assertEqual(res["faces_grouped"], 2)

        conn = get_db()
        cur = conn.cursor()
        # Exactly one person should have been created
        cur.execute("SELECT id, face_count, centroid FROM people")
        people = cur.fetchall()
        self.assertEqual(len(people), 1)
        created_p = people[0]
        self.assertEqual(created_p["face_count"], 2)
        self.assertIsNotNone(created_p["centroid"])

        # Face 503 must remain unassigned
        cur.execute("SELECT person_id FROM face_detections WHERE id = 503")
        self.assertIsNone(cur.fetchone()["person_id"])

if __name__ == "__main__":
    unittest.main()
