import json
import subprocess
import sys
import time
import urllib.request
import uuid
from pathlib import Path

QT_ROOT = Path(__file__).resolve().parent.parent
LAUNCHER = QT_ROOT / "launcher.py"


def test_multi_process_explorer_burst_coalesces_into_single_instance(tmp_path: Path):
    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    mutex_name = f"Local\\QuickTranscodeTest_{uuid.uuid4().hex}"

    clips = []
    for i in range(6):
        clip = tmp_path / f"clip_{i}.mp4"
        clip.write_bytes(b"\x00" * 2048)
        clips.append(clip)

    procs = []
    try:
        for clip in clips:
            p = subprocess.Popen(
                [
                    sys.executable,
                    str(LAUNCHER),
                    "--headless",
                    "--data-dir", str(data_dir),
                    "--mutex-name", mutex_name,
                    "--port", "0",
                    str(clip),
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            procs.append(p)

        # Wait until instance.json exists and /api/state shows all 6 files
        instance_file = data_dir / "instance.json"
        deadline = time.time() + 15.0
        port = None
        state_items = []
        while time.time() < deadline:
            if instance_file.is_file():
                try:
                    info = json.loads(instance_file.read_text(encoding="utf-8"))
                    port = int(info["port"])
                    with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/state", timeout=1.0) as resp:
                        data = json.loads(resp.read().decode("utf-8"))
                        state_items = data.get("items", [])
                        if len(state_items) == 6:
                            break
                except Exception:
                    pass
            time.sleep(0.15)

        assert port is not None, "Primary server never wrote instance.json"
        assert len(state_items) == 6, f"Expected 6 coalesced items, got {len(state_items)}"
        returned_names = {it["filename"] for it in state_items}
        assert returned_names == {f"clip_{i}.mp4" for i in range(6)}

        # Wait briefly and verify 5 follower processes exited with 0 while exactly 1 primary remains alive
        time.sleep(0.5)
        alive = [p for p in procs if p.poll() is None]
        exited = [p for p in procs if p.poll() is not None]
        assert len(alive) == 1, f"Expected exactly 1 primary process alive, got {len(alive)}"
        assert all(p.returncode == 0 for p in exited), f"Follower process failed: {[p.returncode for p in exited]}"
    finally:
        for p in procs:
            if p.poll() is None:
                p.terminate()
                try:
                    p.wait(timeout=3)
                except Exception:
                    p.kill()


def test_pythonw_windowless_launch_starts_cleanly(tmp_path: Path):
    """Ensure launching under pythonw.exe (where stdout/stderr are None) boots server cleanly."""
    pythonw = Path(sys.executable).with_name("pythonw.exe")
    if not pythonw.is_file():
        return

    data_dir = tmp_path / "data_pw"
    data_dir.mkdir(parents=True, exist_ok=True)
    mutex_name = f"Local\\QuickTranscodePythonW_{uuid.uuid4().hex}"
    clip = tmp_path / "sample.mp4"
    clip.write_bytes(b"\x00" * 2048)

    proc = subprocess.Popen(
        [
            str(pythonw),
            str(LAUNCHER),
            "--headless",
            "--data-dir", str(data_dir),
            "--mutex-name", mutex_name,
            "--port", "0",
            str(clip),
        ],
    )
    try:
        instance_file = data_dir / "instance.json"
        deadline = time.time() + 10.0
        health_ok = False
        while time.time() < deadline:
            if instance_file.is_file():
                try:
                    info = json.loads(instance_file.read_text(encoding="utf-8"))
                    with urllib.request.urlopen(
                        f"http://127.0.0.1:{info['port']}/api/health", timeout=1.0
                    ) as resp:
                        if resp.status == 200:
                            health_ok = True
                            break
                except Exception:
                    pass
            time.sleep(0.1)
        assert health_ok, "pythonw.exe headless launch did not become healthy"
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=3)
            except Exception:
                proc.kill()


def test_25_process_burst_and_stale_instance_recovery(tmp_path: Path):
    """Verify >15 simultaneous Explorer spawns recover from stale instance.json and drop zero files."""
    data_dir = tmp_path / "data_burst25"
    data_dir.mkdir(parents=True, exist_ok=True)
    mutex_name = f"Local\\QuickTranscodeBurst25_{uuid.uuid4().hex}"

    # Plant a stale instance.json pointing to an unused port
    instance_file = data_dir / "instance.json"
    instance_file.write_text(json.dumps({"pid": 999999, "port": 59999, "token": "stale"}), encoding="utf-8")

    count = 25
    clips = []
    for i in range(count):
        clip = tmp_path / f"burst_clip_{i:02d}.mp4"
        clip.write_bytes(b"\x00" * 2048)
        clips.append(clip)

    procs = []
    try:
        for clip in clips:
            p = subprocess.Popen(
                [
                    sys.executable,
                    str(LAUNCHER),
                    "--headless",
                    "--data-dir", str(data_dir),
                    "--mutex-name", mutex_name,
                    "--port", "0",
                    str(clip),
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            procs.append(p)

        deadline = time.time() + 30.0
        state_items = []
        while time.time() < deadline:
            if instance_file.is_file():
                try:
                    info = json.loads(instance_file.read_text(encoding="utf-8"))
                    if info.get("token") != "stale":
                        port = int(info["port"])
                        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/state", timeout=1.5) as resp:
                            data = json.loads(resp.read().decode("utf-8"))
                            state_items = data.get("items", [])
                            if len(state_items) == count:
                                break
                except Exception:
                    pass
            time.sleep(0.2)

        assert len(state_items) == count, f"Expected {count} coalesced items, got {len(state_items)}"
        returned_names = {it["filename"] for it in state_items}
        assert returned_names == {f"burst_clip_{i:02d}.mp4" for i in range(count)}

        time.sleep(0.8)
        alive = [p for p in procs if p.poll() is None]
        exited = [p for p in procs if p.poll() is not None]
        assert len(alive) == 1, f"Expected 1 primary alive, got {len(alive)}"
        assert all(p.returncode == 0 for p in exited), f"Follower error codes: {[p.returncode for p in exited]}"
    finally:
        for p in procs:
            if p.poll() is None:
                p.terminate()
                try:
                    p.wait(timeout=3)
                except Exception:
                    p.kill()
