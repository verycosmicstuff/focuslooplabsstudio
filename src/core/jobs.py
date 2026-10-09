"""
Unified Background Job Manager for Focusloop Labs.
Centralizes job tracking, status reporting, cancellation/pause controls,
and Server-Sent Events (SSE) live streaming across scanning, face recognition,
semantic indexing, transcoding, and backup verification.
"""

import time
import threading
from typing import Optional, Dict, Any, List, Callable
from dataclasses import dataclass, field, asdict

from src.core.logger import get_logger

logger = get_logger("jobs")

@dataclass
class Job:
    id: str
    kind: str  # "scan", "face_scan", "semantic_index", "transcode", "backup_doctor", "proofing"
    status: str = "running"  # "running", "paused", "completed", "failed", "canceled"
    progress_pct: float = 0.0
    message: str = ""
    current_item: str = ""
    total_items: int = 0
    processed_items: int = 0
    started_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)
    error: Optional[str] = None
    meta: Dict[str, Any] = field(default_factory=dict)
    pause_cb: Optional[Callable[[], None]] = field(default=None, repr=False)
    resume_cb: Optional[Callable[[], None]] = field(default=None, repr=False)
    cancel_cb: Optional[Callable[[], None]] = field(default=None, repr=False)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "kind": self.kind,
            "status": self.status,
            "progress_pct": round(self.progress_pct, 1),
            "message": self.message,
            "current_item": self.current_item,
            "total_items": self.total_items,
            "processed_items": self.processed_items,
            "started_at": self.started_at,
            "updated_at": self.updated_at,
            "elapsed_sec": round(time.time() - self.started_at, 1),
            "error": self.error,
            "meta": self.meta
        }

class JobManager:
    def __init__(self):
        self._jobs: Dict[str, Job] = {}
        self._lock = threading.Lock()

    def register(
        self,
        job_id: str,
        kind: str,
        message: str = "Started",
        total_items: int = 0,
        pause_cb: Optional[Callable[[], None]] = None,
        resume_cb: Optional[Callable[[], None]] = None,
        cancel_cb: Optional[Callable[[], None]] = None,
        meta: Optional[Dict[str, Any]] = None
    ) -> Job:
        with self._lock:
            job = Job(
                id=job_id,
                kind=kind,
                status="running",
                message=message,
                total_items=total_items,
                pause_cb=pause_cb,
                resume_cb=resume_cb,
                cancel_cb=cancel_cb,
                meta=meta or {}
            )
            self._jobs[job_id] = job
            return job

    def update(
        self,
        job_id: str,
        progress_pct: Optional[float] = None,
        message: Optional[str] = None,
        current_item: Optional[str] = None,
        processed_items: Optional[int] = None,
        total_items: Optional[int] = None,
        status: Optional[str] = None,
        error: Optional[str] = None,
        meta: Optional[Dict[str, Any]] = None
    ) -> Optional[Job]:
        with self._lock:
            job = self._jobs.get(job_id)
            if not job:
                return None

            if progress_pct is not None:
                job.progress_pct = max(0.0, min(100.0, float(progress_pct)))
            if message is not None:
                job.message = message
            if current_item is not None:
                job.current_item = current_item
            if processed_items is not None:
                job.processed_items = processed_items
            if total_items is not None:
                job.total_items = total_items
            if status is not None:
                job.status = status
            if error is not None:
                job.error = error
            if meta is not None:
                job.meta.update(meta)

            job.updated_at = time.time()
            return job

    def finish(self, job_id: str, status: str = "completed", message: str = "Completed", error: Optional[str] = None):
        with self._lock:
            job = self._jobs.get(job_id)
            if job:
                job.status = status
                job.message = message
                job.error = error
                if status == "completed":
                    job.progress_pct = 100.0
                job.updated_at = time.time()

    def get(self, job_id: str) -> Optional[Job]:
        with self._lock:
            return self._jobs.get(job_id)

    def list_jobs(self, kind: Optional[str] = None, active_only: bool = False) -> List[Dict[str, Any]]:
        with self._lock:
            results = []
            for j in self._jobs.values():
                if kind and j.kind != kind:
                    continue
                if active_only and j.status not in ("running", "paused"):
                    continue
                results.append(j.to_dict())
            return sorted(results, key=lambda x: x["started_at"], reverse=True)

    def pause(self, job_id: str) -> bool:
        with self._lock:
            job = self._jobs.get(job_id)
            if not job or job.status != "running":
                return False
            if job.pause_cb:
                try:
                    job.pause_cb()
                except Exception as e:
                    logger.warning(f"Error pausing job {job_id}: {e}")
            job.status = "paused"
            job.message = "Paused"
            job.updated_at = time.time()
            return True

    def resume(self, job_id: str) -> bool:
        with self._lock:
            job = self._jobs.get(job_id)
            if not job or job.status != "paused":
                return False
            if job.resume_cb:
                try:
                    job.resume_cb()
                except Exception as e:
                    logger.warning(f"Error resuming job {job_id}: {e}")
            job.status = "running"
            job.message = "Resumed"
            job.updated_at = time.time()
            return True

    def cancel(self, job_id: str) -> bool:
        with self._lock:
            job = self._jobs.get(job_id)
            if not job or job.status in ("completed", "failed", "canceled"):
                return False
            if job.cancel_cb:
                try:
                    job.cancel_cb()
                except Exception as e:
                    logger.warning(f"Error canceling job {job_id}: {e}")
            job.status = "canceled"
            job.message = "Canceled by user"
            job.updated_at = time.time()
            return True

    def snapshot(self) -> Dict[str, Any]:
        """Returns a compact snapshot of active and recent jobs for SSE streaming."""
        with self._lock:
            now = time.time()
            active = {}
            for jid, j in self._jobs.items():
                # Keep active jobs, or completed/failed/canceled within last 30 seconds
                if j.status in ("running", "paused") or (now - j.updated_at < 30.0):
                    active[jid] = j.to_dict()
            return {
                "timestamp": now,
                "active_count": sum(1 for j in active.values() if j["status"] in ("running", "paused")),
                "jobs": active
            }

# Global singleton
job_manager = JobManager()
