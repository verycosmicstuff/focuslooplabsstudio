"""
Migration script to shard flat cache directories (THUMBNAILS_DIR and FACES_DIR)
into 2-level directory trees to avoid filesystem overhead on large catalogs.
"""

import os
import sys
import shutil
import time
from pathlib import Path

# Add project root to path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.config import THUMBNAILS_DIR, FACES_DIR, shard_path

def shard_directory(base_dir: Path, label: str):
    if not base_dir.exists():
        print(f"[{label}] Directory {base_dir} does not exist, skipping.")
        return

    print(f"[{label}] Scanning {base_dir} for flat cache files...")
    # Only pick files directly in the base directory (not already in subdirectories)
    entries = [f for f in base_dir.iterdir() if f.is_file()]
    total = len(entries)
    if total == 0:
        print(f"[{label}] No flat files found in {base_dir}. Already sharded or empty.")
        return

    print(f"[{label}] Found {total:,} flat files to migrate...")
    migrated = 0
    errors = 0
    start_time = time.time()

    for idx, f in enumerate(entries):
        stem = f.stem
        ext = f.suffix.lower()
        # Shard target
        dest = shard_path(base_dir, stem, ext)
        try:
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(f), str(dest))
            migrated += 1
        except Exception as e:
            errors += 1
            if errors <= 5:
                print(f"[{label}] Error moving {f.name}: {e}")

        if (idx + 1) % 5000 == 0 or (idx + 1) == total:
            elapsed = time.time() - start_time
            print(f"[{label}] Processed {idx + 1:,}/{total:,} files ({migrated:,} migrated, {errors} errors, {elapsed:.1f}s)")

    print(f"[{label}] Completed: {migrated:,} files migrated into sharded folders.")

def main():
    print("=== Focusloop Labs: Sharding Cache Directories ===")
    shard_directory(THUMBNAILS_DIR, "THUMBNAILS")
    shard_directory(FACES_DIR, "FACES")
    print("=== Migration Completed ===")

if __name__ == "__main__":
    main()
