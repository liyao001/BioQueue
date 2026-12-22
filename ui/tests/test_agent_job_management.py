import json
import tempfile
from pathlib import Path
from unittest.mock import patch

from django.urls import reverse

from QueueDB.models import (
    Audition,
    CrossAccess,
    Job,
    JobStatus,
    Profile,
    ProtocolList,
    Slave,
    Workspace,
)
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


def edits(job):
    return Audition.objects.filter(related_job=job).exclude(operation="Created a new job")


class AgentJobEditTests(Ui3TestCase):
    def setUp(self):
        super().setUp()
        token = Profile.objects.get(user=self.user).api_key
        self.client.defaults["HTTP_AUTHORIZATION"] = "Bearer " + token

    def post(self, job, data, key=None):
        headers = {"HTTP_IDEMPOTENCY_KEY": key} if key else {}
        url = reverse("agent_api:job_edit", args=[job.pk])
        return self.client.post(url, data=data, content_type="application/json", **headers)

    def template_protocol(self):
        return ProtocolList.objects.create(
            name="sample-tpl",
            user=self.user,
            ver="tpl",
            template=json.dumps({
                "samples": {"group": 1},
                "pipeline": [{
                    "map": "samples",
                    "steps": [{"software": "echo", "parameter": "{{sample.name}}"}],
                }],
            }),
        )

    def test_edit_changes_only_supplied_fields_and_audits_them(self):
        job = self.make_job(parameter="threads=4;", comments="keep", audit=0)
        self.assertEqual(self.client.get(reverse("agent_api:job_edit", args=[job.pk])).status_code, 405)
        body = {"parameter": "threads=8;", "input_file": "b.fq", "array_setting": " 1-4 "}
        response = self.post(job, body, "edit-1")
        self.assertEqual(response.status_code, 200, response.content)
        data = response.json()
        self.assertEqual(data["changed"], ["parameter", "input_file", "array_setting"])
        self.assertEqual(data["job"]["parameter"], "threads=8;")
        self.assertEqual(data["job"]["comments"], "keep")
        replay = self.post(job, body, "edit-1")
        self.assertEqual(replay["Idempotency-Replayed"], "true")
        job.refresh_from_db()
        self.assertEqual((job.parameter, job.input_file, job.array_setting), ("threads=8;", "b.fq", "1-4"))
        self.assertEqual(job.audit, 1)
        row = Audition.objects.get(related_job=job, operation="Changed parameters")
        self.assertEqual((row.prev_par, row.new_par), ("threads=4;", "threads=8;"))
        self.assertEqual(edits(job).count(), 3)

        unchanged = self.post(job, {"parameter": "threads=8;"})
        self.assertEqual(unchanged.json()["changed"], [])
        self.assertEqual(edits(job).count(), 3)
        cleared = self.post(job, {"comments": None, "array_setting": ""}).json()
        self.assertEqual(cleared["changed"], ["comments", "array_setting"])
        job.refresh_from_db()
        self.assertEqual(job.comments, "")
        self.assertIsNone(job.array_setting)

    def test_edit_validation(self):
        job = self.make_job()
        for invalid in ({}, {"job_name": "x"}, {"parameter": 3}, {"array_setting": "1" * 101}, {"sample_sheet": "[]"}):
            response = self.post(job, invalid)
            self.assertEqual(response.status_code, 400, invalid)
            self.assertIn("error", response.json())
        job.refresh_from_db()
        self.assertEqual(job.parameter, "threads=4")
        self.assertFalse(edits(job).exists())

    def test_edit_revalidates_template_expansion(self):
        job = self.make_job(protocol=self.template_protocol(), sample_sheet='[{"name": "rep1"}]', status=JobStatus.FINISHED, audit=0)
        self.assertEqual(self.post(job, {"sample_sheet": "not json"}).status_code, 400)
        response = self.post(job, {"sample_sheet": '[{"name": "treated"}]'})
        self.assertEqual(response.status_code, 200, response.content)
        job.refresh_from_db()
        self.assertEqual(job.sample_sheet, '[{"name": "treated"}]')
        self.assertEqual(job.audit, 1)

    def test_edit_checks_ownership_lock_and_worker_state(self):
        other = self.make_job(user=self.other)
        CrossAccess.objects.create(user=self.other, grantee=self.user, allow_read=1)
        self.assertEqual(self.post(other, {"parameter": "x"}).status_code, 404)
        self.assertEqual(self.post(self.make_job(locked=1), {"parameter": "x"}).status_code, 409)
        for status in (JobStatus.RUNNING, JobStatus.RESOURCELOCK):
            job = self.make_job(status=status)
            self.assertEqual(self.post(job, {"parameter": "x"}).status_code, 409)
            job.refresh_from_db()
            self.assertEqual(job.parameter, "threads=4")
        # A worker claims the job after the view loaded it.
        job = self.make_job()
        stale = services.get_writable_job(self.user, job.pk)
        Job.objects.filter(pk=job.pk).update(status=JobStatus.RUNNING)
        with self.assertRaises(services.JobEditConflict):
            services.update_job_fields(stale, {"parameter": "x"}, refuse_live=True)
        job.refresh_from_db()
        self.assertEqual((job.parameter, job.status), ("threads=4", JobStatus.RUNNING))
        self.assertFalse(edits(job).exists())

    def test_edit_is_listed_and_requires_a_token(self):
        doc = self.client.get(reverse("agent_api:index")).json()
        self.assertIn(("POST", "/api/v1/jobs/<id>/edit/"), {(e["method"], e["path"]) for e in doc["endpoints"]})
        self.client.defaults.clear()
        self.assertEqual(self.post(self.make_job(), {"parameter": "x"}).status_code, 401)


class AgentJobRerunTests(Ui3TestCase):
    def setUp(self):
        super().setUp()
        token = Profile.objects.get(user=self.user).api_key
        self.client.defaults["HTTP_AUTHORIZATION"] = "Bearer " + token
        for order in range(3):
            services.create_step(self.protocol, "echo", "step{}".format(order), order)

    def post(self, job, data, key=None):
        headers = {"HTTP_IDEMPOTENCY_KEY": key} if key else {}
        url = reverse("agent_api:job_rerun", args=[job.pk])
        return self.client.post(url, data=data, content_type="application/json", **headers)

    def test_clean_rerun_deletes_results_and_insitu_keeps_them(self):
        with tempfile.TemporaryDirectory() as tmp:
            for mode, kept in (("clean", False), ("insitu", True)):
                job = self.make_job(status=JobStatus.FINISHED, resume=2, run_dir=tmp, result=mode)
                folder = Path(tmp) / str(self.user.id) / mode
                folder.mkdir(parents=True)
                (folder / "out.txt").write_text("x")
                response = self.post(job, {"mode": mode}, "rerun-" + mode)
                self.assertEqual(response.status_code, 200, response.content)
                data = response.json()
                self.assertEqual((data["mode"], data["resume"]), (mode, 0))
                self.assertEqual(data["job"]["status"], JobStatus.WAITING)
                self.assertEqual(folder.exists(), kept)
                job.refresh_from_db()
                self.assertEqual(job.insitu, 1 if kept else 0)
                self.assertTrue(Audition.objects.filter(related_job=job, operation="Reran").exists())
                # A replay returns the receipt without queueing or deleting again.
                replay = self.post(job, {"mode": mode}, "rerun-" + mode)
                self.assertEqual(replay["Idempotency-Replayed"], "true")
                self.assertEqual(Audition.objects.filter(related_job=job, operation="Reran").count(), 1)

    def test_resume_from_current_or_earlier_step(self):
        job = self.make_job(status=JobStatus.WRONG, resume=2)
        response = self.post(job, {"mode": "resume"})
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()["resume"], 2)
        Job.objects.filter(pk=job.pk).update(status=JobStatus.INTERRUPTED)
        self.assertEqual(self.post(job, {"mode": "resume", "from_step": 1}).json()["resume"], 1)
        Job.objects.filter(pk=job.pk).update(status=JobStatus.FINISHED, resume=1)
        self.assertEqual(self.post(job, {"mode": "resume"}).status_code, 409)
        # A step past the current one is lowered to the current step.
        self.assertEqual(self.post(job, {"mode": "resume", "from_step": 9}).json()["resume"], 1)
        job.refresh_from_db()
        self.assertEqual(job.status, JobStatus.WAITING)

    def test_rerun_validation(self):
        job = self.make_job(status=JobStatus.FINISHED)
        invalid = (
            {},
            {"mode": "fresh"},
            {"mode": 1},
            {"mode": "resume", "from_step": -1},
            {"mode": "resume", "from_step": True},
            {"mode": "resume", "from_step": "1"},
            {"mode": "clean", "from_step": 0},
            {"mode": "clean", "extra": 1},
        )
        for body in invalid:
            self.assertEqual(self.post(job, body).status_code, 400, body)
        job.refresh_from_db()
        self.assertEqual(job.status, JobStatus.FINISHED)

    def test_rerun_refuses_live_queued_locked_and_shared_jobs(self):
        other = self.make_job(user=self.other, status=JobStatus.FINISHED)
        CrossAccess.objects.create(user=self.other, grantee=self.user, allow_read=1)
        self.assertEqual(self.post(other, {"mode": "insitu"}).status_code, 404)
        locked = self.make_job(status=JobStatus.FINISHED, locked=1)
        self.assertEqual(self.post(locked, {"mode": "insitu"}).status_code, 409)
        for status in (JobStatus.RUNNING, JobStatus.RESOURCELOCK, JobStatus.WAITING):
            job = self.make_job(status=status, resume=1)
            for mode in services.REQUEUE_MODES:
                self.assertEqual(self.post(job, {"mode": mode}).status_code, 409, (status, mode))
            job.refresh_from_db()
            self.assertEqual((job.status, job.resume), (status, 1))
        parent = self.make_job(status=JobStatus.WRONG, is_executable=0)
        self.make_job(parent_job=parent, status=JobStatus.RUNNING)
        response = self.post(parent, {"mode": "insitu"})
        self.assertEqual(response.status_code, 409)
        self.assertIn("array task", response.json()["error"])

    def test_rerun_is_listed_and_requires_a_token(self):
        doc = self.client.get(reverse("agent_api:index")).json()
        self.assertIn(("POST", "/api/v1/jobs/<id>/rerun/"), {(e["method"], e["path"]) for e in doc["endpoints"]})
        self.client.defaults.clear()
        self.assertEqual(self.post(self.make_job(status=JobStatus.FINISHED), {"mode": "insitu"}).status_code, 401)
