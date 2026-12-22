from pathlib import Path
from tempfile import TemporaryDirectory

from django.urls import reverse

from QueueDB.models import Audition, CrossAccess, Profile, Workspace

from . import Ui3TestCase


class AgentWorkspaceRenameTests(Ui3TestCase):
    def setUp(self):
        super().setUp()
        self.token = Profile.objects.get(user=self.user).api_key
        self.auth = {"HTTP_AUTHORIZATION": f"Bearer {self.token}"}
        self.workspaces = reverse("agent_api:workspaces")

    def post(self, url, payload, key=""):
        return self.client.post(
            url,
            data=payload,
            content_type="application/json",
            HTTP_IDEMPOTENCY_KEY=key,
            **self.auth,
        )

    def test_discovery_and_auth(self):
        doc = self.client.get(reverse("agent_api:index"), **self.auth).json()
        endpoints = {(item["method"], item["path"]) for item in doc["endpoints"]}
        self.assertIn(("POST", "/api/v1/workspaces/"), endpoints)
        self.assertIn(("POST", "/api/v1/jobs/<id>/rename/"), endpoints)
        url = reverse("agent_api:job_rename", args=[self.make_job().pk])
        self.assertEqual(self.client.get(url, **self.auth).status_code, 405)
        self.login()
        for target in (self.workspaces, url):
            self.assertEqual(self.client.post(target).status_code, 401)

    def test_create_workspace_and_replay(self):
        Workspace.objects.create(user=self.other, name="group")
        payload = {"name": " group ", "description": "Context"}
        first = self.post(self.workspaces, payload, "ws-once")
        self.assertEqual(first.status_code, 201, first.content)
        row = Workspace.objects.get(user=self.user, name="group")
        self.assertEqual(row.description, "Context")
        self.assertEqual(
            first.json()["workspace"], {"id": row.pk, "name": "group", "description": "Context"}
        )
        replay = self.post(self.workspaces, payload, "ws-once")
        self.assertEqual(replay["Idempotency-Replayed"], "true")
        self.assertEqual(replay.json(), first.json())
        self.assertEqual(self.post(self.workspaces, payload).status_code, 409)
        self.assertEqual(Workspace.objects.filter(user=self.user, name="group").count(), 1)

    def test_create_workspace_as_delegate(self):
        Profile.objects.filter(user=self.user).update(delegate=self.other)
        created = self.post(self.workspaces, {"name": "delegated"})
        self.assertEqual(created.status_code, 201, created.content)
        self.assertEqual(Workspace.objects.get(name="delegated").user, self.other)

    def test_create_workspace_invalid_request(self):
        for payload in (
            {},
            {"name": " "},
            {"name": 123},
            {"name": "x" * 256},
            {"name": "x", "description": []},
            {"name": "x", "user": self.other.id},
        ):
            with self.subTest(payload=payload):
                self.assertEqual(self.post(self.workspaces, payload).status_code, 400)
        self.assertEqual(Workspace.objects.count(), 1)

    def test_rename_preview_apply_and_replay(self):
        with TemporaryDirectory() as tmp:
            job = self.make_job(job_name="before", run_dir=tmp, result="results")
            root = Path(tmp) / str(self.user.id) / "results"
            root.mkdir(parents=True)
            (root / "before.txt").write_text("contents")
            (root / "before_data").mkdir()
            (root / "unrelated").touch()
            url = reverse("agent_api:job_rename", args=[job.pk])
            preview = self.post(url, {"new_name": "after", "dry_run": True})
            self.assertEqual(preview.status_code, 200, preview.content)
            self.assertEqual(preview.json()["rename_count"], 2)
            self.assertTrue(preview.json()["dry_run"])
            self.assertNotIn(tmp, preview.content.decode())
            job.refresh_from_db()
            self.assertEqual(job.job_name, "before")
            self.assertTrue((root / "before.txt").exists())
            payload = {"new_name": "after"}
            applied = self.post(url, payload, "rename-once")
            self.assertEqual(applied.status_code, 200, applied.content)
            self.assertEqual(applied.json()["job"]["job_name"], "after")
            self.assertEqual(applied.json()["rename_count"], 2)
            self.assertFalse(applied.json()["dry_run"])
            self.assertEqual((root / "after.txt").read_text(), "contents")
            self.assertTrue((root / "after_data").is_dir())
            self.assertTrue((root / "unrelated").exists())
            replay = self.post(url, payload, "rename-once")
            self.assertEqual(replay["Idempotency-Replayed"], "true")
            self.assertEqual(replay.json(), applied.json())
            self.assertEqual(Audition.objects.filter(related_job=job, operation="Renamed job").count(), 1)

    def test_rename_waiting_job_without_output(self):
        job = self.make_job()
        url = reverse("agent_api:job_rename", args=[job.pk])
        response = self.post(url, {"new_name": "fresh"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["rename_count"], 0)
        job.refresh_from_db()
        self.assertEqual(job.job_name, "fresh")

    def test_rename_rejects_conflicts_before_mutation(self):
        with TemporaryDirectory() as tmp:
            job = self.make_job(job_name="before", run_dir=tmp, result="results")
            root = Path(tmp) / str(self.user.id) / "results"
            root.mkdir(parents=True)
            (root / "before.txt").touch()
            (root / "after.txt").write_text("keep")
            url = reverse("agent_api:job_rename", args=[job.pk])
            for dry_run in (True, False):
                response = self.post(url, {"new_name": "after", "dry_run": dry_run})
                self.assertEqual(response.status_code, 409)
                self.assertNotIn(tmp, response.content.decode())
            job.refresh_from_db()
            self.assertEqual(job.job_name, "before")
            self.assertTrue((root / "before.txt").exists())
            self.assertEqual((root / "after.txt").read_text(), "keep")

    def test_rename_permissions_and_lock(self):
        CrossAccess.objects.create(user=self.other, grantee=self.user, allow_read=1)
        shared = self.make_job(user=self.other)
        locked = self.make_job(locked=1)
        for job, expected in ((shared, 404), (locked, 409)):
            url = reverse("agent_api:job_rename", args=[job.pk])
            response = self.post(url, {"new_name": "other"})
            self.assertEqual(response.status_code, expected)
            job.refresh_from_db()
            self.assertEqual(job.job_name, "job-a")

    def test_rename_rejects_unsafe_names_and_invalid_dry_run(self):
        job = self.make_job()
        url = reverse("agent_api:job_rename", args=[job.pk])
        for name in (" ", None, 1, "x" * 101, "..", "../escape", r"bad\name", "bad\x00name"):
            with self.subTest(name=name):
                self.assertEqual(self.post(url, {"new_name": name}).status_code, 400)
        for field in ("dry_run", "dry_runn"):
            self.assertEqual(self.post(url, {"new_name": "other", field: "true"}).status_code, 400)
        job.refresh_from_db()
        self.assertEqual(job.job_name, "job-a")

    def test_rename_rejects_unsafe_result_root(self):
        with TemporaryDirectory() as tmp:
            job = self.make_job(run_dir=tmp, result="../outside")
            url = reverse("agent_api:job_rename", args=[job.pk])
            self.assertEqual(self.post(url, {"new_name": "fresh"}).status_code, 409)
            job.refresh_from_db()
            self.assertEqual(job.job_name, "job-a")
