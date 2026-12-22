import tempfile
from pathlib import Path
from unittest.mock import patch

from django.urls import reverse

from QueueDB.models import Audition, CrossAccess, Job, JobStatus, Profile, Slave, Workspace
from ui import services

from . import Ui3TestCase


class AgentJobManagementTests(Ui3TestCase):
    def setUp(self):
        super().setUp()
        token = Profile.objects.get(user=self.user).api_key
        self.client.defaults["HTTP_AUTHORIZATION"] = "Bearer " + token
        self.runner = Slave.objects.create(name="lab-node", comment="local")
        self.batch = reverse("agent_api:jobs_batch")
        self.tsv = f"{self.protocol.pk}\tone\ta.tsv\tk=1;\n{self.protocol.pk}\ttwo\tb.tsv\tk=2;"

    def post(self, url, data, key=None):
        headers = {"HTTP_IDEMPOTENCY_KEY": key} if key else {}
        return self.client.post(url, data=data, content_type="application/json", **headers)

    def test_batch_pins_runner_and_replays_compact_receipts(self):
        data = {
            "tsv": self.tsv,
            "workspace": self.workspace.pk,
            "runner": self.runner.name,
            "compact": True,
        }
        response = self.post(self.batch, data, "two-jobs")
        self.assertEqual(response.status_code, 201, response.content)
        replay = self.post(self.batch, data, "two-jobs")
        self.assertEqual(replay["Idempotency-Replayed"], "true")
        self.assertEqual(response.json(), replay.json())
        self.assertEqual(Job.objects.count(), 2)
        for row in response.json()["jobs"]:
            self.assertEqual(set(row), {"id", "job_name", "workspace", "runner"})
            self.assertEqual(row["runner"], self.runner.pk)
            self.assertEqual(row["workspace"], self.workspace.pk)
            self.assertEqual(Job.objects.get(pk=row["id"]).slave_id, self.runner.pk)

    def test_job_management_discovery_and_authentication(self):
        doc = self.client.get(reverse("agent_api:index")).json()
        endpoints = {(item["method"], item["path"]) for item in doc["endpoints"]}
        self.client.defaults.clear()
        for name in ("summary", "files"):
            path = f"/api/v1/jobs/{name}/"
            self.assertIn(("GET", path), endpoints)
            self.assertEqual(self.client.get(path).status_code, 401)
        for name in ("runner", "workspace"):
            self.assertIn(("POST", f"/api/v1/jobs/<id>/{name}/"), endpoints)
            self.assertEqual(self.client.post(f"/api/v1/jobs/1/{name}/").status_code, 401)

    def test_batch_with_empty_parameter_column(self):
        response = self.client.post(
            self.batch,
            data=f"{self.protocol.id}\tone\ta.tsv\t",
            content_type="text/tab-separated-values",
        )
        self.assertEqual(response.status_code, 201, response.content)
        self.assertEqual(Job.objects.get().parameter, "")

    def test_batch_validation_and_partial_results(self):
        for extra in ({"runner": "unknown"}, {"runner": False}, {"compact": "yes"}):
            self.assertEqual(self.post(self.batch, {"tsv": self.tsv, **extra}).status_code, 400)
        self.assertFalse(Job.objects.exists())
        response = self.post(self.batch, {"tsv": self.tsv + "\nbad", "runner": self.runner.id})
        self.assertEqual(response.status_code, 207)
        self.assertEqual(response.json()["errors"][0]["line"], 3)
        self.assertEqual([j["runner_name"] for j in response.json()["jobs"]], ["lab-node"] * 2)

    def test_oversized_idempotent_batch_rolls_back(self):
        with patch("ui.views.agent.MAX_IDEMPOTENCY_BODY", 400):
            data = {"tsv": self.tsv}
            response = self.post(self.batch, data, "large")
            self.assertEqual(response.status_code, 413)
            self.assertEqual(self.post(self.batch, data, "large").status_code, 413)
            self.assertFalse(Job.objects.exists())
            response = self.post(self.batch, {**data, "compact": True}, "small")
            self.assertEqual(response.status_code, 201)
            self.assertEqual(Job.objects.count(), 2)

    def test_assign_and_clear(self):
        job = self.make_job()
        for field, target in (("runner", self.runner), ("workspace", self.workspace)):
            url = reverse("agent_api:job_" + field, args=[job.id])
            self.assertEqual(self.client.get(url).status_code, 405)
            for invalid in ({}, {field: ""}, {field: " "}, {"typo": 1}, {field: "unknown"}):
                self.assertEqual(self.post(url, invalid).status_code, 400)
            response = self.post(url, {field: target.name}, "set-" + field)
            self.assertEqual(response.status_code, 200, response.content)
            self.assertEqual(response.json()["job"][field], target.id)
            self.post(url, {field: target.name}, "set-" + field)
            self.assertEqual(
                Audition.objects.filter(related_job=job, operation="Changed " + field).count(), 1
            )
            self.assertIsNone(self.post(url, {field: None}).json()["job"][field])
        job.refresh_from_db()
        self.assertIsNone(job.workspace)
        self.assertIsNone(job.slave)

    def test_assignment_checks_runner_state_and_ownership(self):
        other = self.make_job(user=self.other)
        CrossAccess.objects.create(user=self.other, grantee=self.user, allow_read=1)
        locked = self.make_job(locked=1)
        for field, target in (("runner", self.runner), ("workspace", self.workspace)):
            for job, status in ((other, 404), (locked, 409)):
                url = reverse("agent_api:job_" + field, args=[job.id])
                self.assertEqual(self.post(url, {field: target.id}).status_code, status)
        for status in (JobStatus.RUNNING, JobStatus.RESOURCELOCK):
            job = self.make_job(status=status, slave=self.runner)
            url = reverse("agent_api:job_runner", args=[job.pk])
            self.assertEqual(self.post(url, {"runner": None}).status_code, 409)
            job.refresh_from_db()
            self.assertEqual(job.slave, self.runner)
        stale = self.make_job()
        Job.objects.filter(pk=stale.pk).update(status=JobStatus.RUNNING)
        self.assertFalse(services.assign_job(stale, "runner", self.runner))
        foreign = Workspace.objects.create(user=self.other, name="private")
        url = reverse("agent_api:job_workspace", args=[stale.pk])
        self.assertEqual(self.post(url, {"workspace": foreign.id}).status_code, 400)

    def test_summary_uses_full_filtered_query_and_scope(self):
        self.make_job(user=self.other)
        self.make_job()
        for status in (JobStatus.RUNNING, JobStatus.RUNNING, JobStatus.FINISHED):
            self.make_job(workspace=self.workspace, status=status, slave=self.runner)
        self.make_job(workspace=self.workspace)
        url = reverse("agent_api:jobs_summary")
        summary = self.client.get(url, {"workspace": self.workspace.id, "page_size": 1}).json()
        self.assertEqual(summary["total"], 4)
        self.assertEqual(
            {(g["status_label"], g["runner_name"]): g["count"] for g in summary["groups"]},
            {("Running", "lab-node"): 2, ("Finished", "lab-node"): 1, ("Waiting", ""): 1},
        )
        self.assertEqual(self.client.get(url).json()["total"], 5)
        self.assertEqual(self.client.get(url, {"status": "1"}).json()["total"], 2)
        self.assertEqual(self.client.get(url, {"scope": "shared"}).json()["total"], 0)
        CrossAccess.objects.create(user=self.other, grantee=self.user, allow_read=1)
        self.assertEqual(self.client.get(url, {"scope": "shared"}).json()["total"], 1)

    def test_output_inventory_includes_misses_and_respects_file_boundaries(self):
        url = reverse("agent_api:jobs_files")
        for name in ("", "../data", "/abs", "a/../b", "test\\..\\x"):
            self.assertEqual(self.client.get(url, {"name": name}).status_code, 400)
        with tempfile.TemporaryDirectory() as tmp:
            self.make_job(user=self.other)
            missing = self.make_job()
            job = self.make_job(run_dir=tmp, result="output")
            root = Path(tmp) / str(self.user.id) / "output"
            root.mkdir(parents=True)
            (root / "data").write_bytes(b"")
            outside = Path(tmp) / "secret"
            outside.write_bytes(b"private")
            (root / "link").symlink_to(outside)
            result = self.client.get(url, {"name": "data", "page_size": 1}).json()
            self.assertTrue(result["has_next"])
            self.assertEqual(result["total"], 2)
            self.assertEqual(
                result["jobs"][0],
                {"id": job.id, "job_name": job.job_name, "exists": True, "size": 0},
            )
            second = self.client.get(url, {"name": "data", "page_size": 1, "page": 2}).json()[
                "jobs"
            ][0]
            self.assertEqual(second["id"], missing.id)
            self.assertFalse(second["exists"])
            self.assertIsNone(second["size"])
            link = self.client.get(url, {"name": "link"}).json()["jobs"][0]
            self.assertFalse(link["exists"])
            self.assertIsNone(link["size"])
