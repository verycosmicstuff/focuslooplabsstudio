import unittest
import json
from fastapi.testclient import TestClient

from src.core.jobs import JobManager, job_manager
from src.api.server import app

class TestJobsAndSSE(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(app)
        # Clean jobs dictionary for isolated test
        job_manager._jobs.clear()

    def test_job_manager_lifecycle(self):
        paused = []
        resumed = []
        canceled = []

        job = job_manager.register(
            job_id="test_job_1",
            kind="scan",
            message="Initial message",
            total_items=100,
            pause_cb=lambda: paused.append(True),
            resume_cb=lambda: resumed.append(True),
            cancel_cb=lambda: canceled.append(True)
        )
        self.assertEqual(job.id, "test_job_1")
        self.assertEqual(job.status, "running")

        # Update progress
        job_manager.update("test_job_1", progress_pct=50.0, processed_items=50, message="Halfway")
        j = job_manager.get("test_job_1")
        self.assertEqual(j.progress_pct, 50.0)
        self.assertEqual(j.processed_items, 50)
        self.assertEqual(j.message, "Halfway")

        # Pause
        self.assertTrue(job_manager.pause("test_job_1"))
        self.assertEqual(len(paused), 1)
        self.assertEqual(job_manager.get("test_job_1").status, "paused")

        # Resume
        self.assertTrue(job_manager.resume("test_job_1"))
        self.assertEqual(len(resumed), 1)
        self.assertEqual(job_manager.get("test_job_1").status, "running")

        # Cancel
        self.assertTrue(job_manager.cancel("test_job_1"))
        self.assertEqual(len(canceled), 1)
        self.assertEqual(job_manager.get("test_job_1").status, "canceled")

    def test_job_api_endpoints(self):
        job_manager.register(
            job_id="api_job_1",
            kind="transcode",
            message="Transcoding clip",
            total_items=1
        )

        # List jobs
        resp_list = self.client.get("/api/jobs")
        self.assertEqual(resp_list.status_code, 200)
        jobs = resp_list.json()["jobs"]
        self.assertEqual(len(jobs), 1)
        self.assertEqual(jobs[0]["id"], "api_job_1")

        # Get specific job
        resp_get = self.client.get("/api/jobs/api_job_1")
        self.assertEqual(resp_get.status_code, 200)
        self.assertEqual(resp_get.json()["kind"], "transcode")

        # Non-existent job
        resp_404 = self.client.get("/api/jobs/non_existent_id")
        self.assertEqual(resp_404.status_code, 404)

        # Pause via API
        resp_pause = self.client.post("/api/jobs/api_job_1/pause")
        self.assertEqual(resp_pause.status_code, 200)
        self.assertEqual(job_manager.get("api_job_1").status, "paused")

        # Resume via API
        resp_resume = self.client.post("/api/jobs/api_job_1/resume")
        self.assertEqual(resp_resume.status_code, 200)
        self.assertEqual(job_manager.get("api_job_1").status, "running")

        # Cancel via API
        resp_cancel = self.client.post("/api/jobs/api_job_1/cancel")
        self.assertEqual(resp_cancel.status_code, 200)
        self.assertEqual(job_manager.get("api_job_1").status, "canceled")

    def test_sse_events_stream_initial_chunk(self):
        job_manager.register("sse_job", "scan", message="Testing SSE")
        with self.client.stream("GET", "/api/events?once=true") as response:
            self.assertEqual(response.status_code, 200)
            self.assertIn("text/event-stream", response.headers["content-type"])
            # Read first chunk
            for line in response.iter_lines():
                if line.startswith("data: "):
                    data_str = line[6:]
                    snap = json.loads(data_str)
                    self.assertIn("jobs", snap)
                    self.assertIn("sse_job", snap["jobs"])
                    break

if __name__ == "__main__":
    unittest.main()
