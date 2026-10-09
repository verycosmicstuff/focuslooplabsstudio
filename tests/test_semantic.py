import pytest
import numpy as np
import tempfile
import sqlite3
from pathlib import Path
from PIL import Image
from fastapi.testclient import TestClient

from src.core.db import get_db, db_transaction, init_db
from src.analyzer.semantic_engine import EmbeddingGemma2Engine, semantic_engine
from src.api.server import app


@pytest.fixture
def test_engine():
    """Create an isolated EmbeddingGemma2Engine instance for testing."""
    engine = EmbeddingGemma2Engine(mrl_dim=256)
    return engine


@pytest.fixture
def client():
    return TestClient(app)


def test_mrl_truncation_and_normalization(test_engine):
    """Verify Matryoshka Representation Learning (MRL) truncation and L2 normalization."""
    # Test 768-d raw vector truncated to 256-d
    raw = np.random.randn(768).astype(np.float32)
    truncated = test_engine.normalize_and_truncate(raw, target_dim=256)
    
    assert truncated.shape == (256,)
    assert truncated.dtype == np.float32
    # L2 norm should be exactly 1.0 within numerical precision
    norm = np.linalg.norm(truncated)
    assert pytest.approx(norm, rel=1e-5) == 1.0

    # Truncate to 128-d
    mrl_128 = test_engine.normalize_and_truncate(raw, target_dim=128)
    assert mrl_128.shape == (128,)
    assert pytest.approx(np.linalg.norm(mrl_128), rel=1e-5) == 1.0


def test_text_encoding_consistency(test_engine):
    """Verify query and document text encoding generates normalized non-zero vectors."""
    q_vec = test_engine.encode_text("golden hour sunset on ocean", is_query=True)
    assert q_vec.shape == (256,)
    assert pytest.approx(np.linalg.norm(q_vec), rel=1e-5) == 1.0

    # Same text should produce identical deterministic vector in fallback/eval mode
    q_vec_repeat = test_engine.encode_text("golden hour sunset on ocean", is_query=True)
    assert np.allclose(q_vec, q_vec_repeat)


def test_image_encoding(test_engine, tmp_path):
    """Verify image encoding handles image creation, PIL arrays, and file paths."""
    img_path = tmp_path / "test_shot.jpg"
    test_img = Image.new("RGB", (200, 200), color=(255, 120, 0))
    test_img.save(img_path, format="JPEG")

    vec = test_engine.encode_image(img_path)
    assert vec.shape == (256,)
    assert pytest.approx(np.linalg.norm(vec), rel=1e-5) == 1.0


def test_database_indexing_and_search(tmp_path):
    """Verify full pipeline: indexing files into SQLite and querying via semantic search."""
    # Create temporary mock drive and image files
    src_dir = tmp_path / "drive_a"
    src_dir.mkdir()
    
    img1 = src_dir / "sunset.jpg"
    Image.new("RGB", (100, 100), color=(255, 50, 0)).save(img1)

    img2 = src_dir / "forest.jpg"
    Image.new("RGB", (100, 100), color=(0, 200, 50)).save(img2)

    # Insert mock source and files in DB
    conn = get_db()
    with db_transaction() as tx:
        cur = tx.cursor()
        cur.execute("INSERT OR IGNORE INTO sources (path, label, drive_type) VALUES (?, 'Drive_A', 'LOCAL')", (str(src_dir),))
        cur.execute("SELECT id FROM sources WHERE path = ?", (str(src_dir),))
        source_id = cur.fetchone()[0]

        cur.execute("""
            INSERT OR IGNORE INTO files (source_id, rel_path, abs_path, filename, ext, size_bytes, mtime, ctime, media_type)
            VALUES (?, 'sunset.jpg', ?, 'sunset.jpg', '.jpg', 1024, 1.0, 1.0, 'photo')
        """, (source_id, str(img1)))
        cur.execute("SELECT id FROM files WHERE abs_path = ?", (str(img1),))
        f1_id = cur.fetchone()[0]

        cur.execute("""
            INSERT OR IGNORE INTO files (source_id, rel_path, abs_path, filename, ext, size_bytes, mtime, ctime, media_type)
            VALUES (?, 'forest.jpg', ?, 'forest.jpg', '.jpg', 1024, 1.0, 1.0, 'photo')
        """, (source_id, str(img2)))
        cur.execute("SELECT id FROM files WHERE abs_path = ?", (str(img2),))
        f2_id = cur.fetchone()[0]

    # Index both files
    engine = EmbeddingGemma2Engine(mrl_dim=256)
    c1 = engine.index_file(f1_id, force_rescan=True)
    c2 = engine.index_file(f2_id, force_rescan=True)
    assert c1 >= 1
    assert c2 >= 1

    # Perform semantic search
    results = engine.search("sunset over water", source_id=source_id, min_score=-1.0)
    assert len(results) > 0
    # Best hit should contain file_id, score, and thumbnail_url
    assert "file_id" in results[0]
    assert "score" in results[0]
    assert "thumbnail_url" in results[0]

    # Similar search
    similar = engine.find_similar(f1_id, source_id=source_id, min_score=-1.0)
    assert isinstance(similar, list)


def test_script_to_broll_matcher():
    """Verify script segmentation and multi-beat b-roll candidate suggestions."""
    engine = EmbeddingGemma2Engine(mrl_dim=256)
    script = (
        "Morning light streams through the glass windows.\n"
        "A barista prepares an espresso with rich foam.\n"
        "Outside, commuters hurry across the street."
    )
    beats = engine.match_script_to_broll(script, min_score=-1.0, limit_per_beat=2)
    assert len(beats) == 3
    assert beats[0]["beat_index"] == 1
    assert "Morning light" in beats[0]["text"]
    assert "matches" in beats[0]


def test_api_endpoints(client):
    """Verify FastAPI semantic REST endpoints respond with correct status and schemas."""
    # Search endpoint
    res = client.get("/api/semantic/search?q=drone+coastal+shot&limit=5")
    assert res.status_code == 200
    data = res.json()
    assert "query" in data
    assert "results" in data

    # Status endpoint
    res_status = client.get("/api/semantic/status")
    assert res_status.status_code == 200
    assert "status" in res_status.json()

    # Script match endpoint
    res_script = client.post("/api/semantic/script_match", json={
        "script_text": "An epic aerial view of snow mountains. Close up of mountain climber boots.",
        "limit_per_beat": 2
    })
    assert res_script.status_code == 200
    s_data = res_script.json()
    assert s_data["beats_count"] == 2
    assert len(s_data["beats"]) == 2

    # Duplicates endpoint
    res_dup = client.get("/api/semantic/duplicates")
    assert res_dup.status_code == 200
    assert "clusters" in res_dup.json()
