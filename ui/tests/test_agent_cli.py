"""``bioqueue api`` against the real agent API views.

The client's opener is swapped for one that hands each request to Django's
test client, so the requests, paths, and field names are checked end to end
without a network server.
"""

import contextlib
import io
import json
import os
import tempfile
from http.client import HTTPMessage
from urllib import error as urlerror
from urllib.parse import urlsplit

from BioQueue.api_client import EXIT_FAILED, EXIT_OK, EXIT_PARTIAL, main
from BioQueue.client import Transport
from QueueDB.models import Job, JobStatus, Profile, VirtualEnvironment

from . import Ui3TestCase


class _Reply:
    def __init__(self, response):
        self.status = response.status_code
        self.headers = HTTPMessage()
        for name, value in response.items():
            self.headers[name] = value
        if getattr(response, "streaming", False):
            self._body = io.BytesIO(b"".join(response.streaming_content))
        else:
            self._body = io.BytesIO(response.content)

    def read(self, size=-1):
        return self._body.read(size)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class DjangoOpener:
    def __init__(self, test_client):
        self.test_client = test_client
        self.keys = []

    def open(self, req, timeout=None):
        parts = urlsplit(req.full_url)
        headers = {name: value for name, value in req.header_items() if name.lower() != "content-type"}
        if req.get_header("Idempotency-key"):
            self.keys.append(req.get_header("Idempotency-key"))
        response = self.test_client.generic(
            req.get_method(),
            parts.path + ("?" + parts.query if parts.query else ""),
            data=req.data or b"",
            content_type=req.get_header("Content-type") or "application/octet-stream",
            headers=headers,
        )
        reply = _Reply(response)
        if reply.status >= 300:
            raise urlerror.HTTPError(req.full_url, reply.status, "error", reply.headers, reply._body)
        return reply


class BioqueueApiCliTests(Ui3TestCase):
    def setUp(self):
        super().setUp()
        self.opener = DjangoOpener(self.client)
        token = Profile.objects.get(user=self.user).api_key
        self.api = Transport("http://testserver", token, opener=self.opener, sleep=lambda _s: None)

    def run_cli(self, *argv, client=None):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stderr(err):
            code = main(list(argv), out=out, client=client or self.api)
        text = out.getvalue()
        try:
            payload = json.loads(text) if text.strip() else None
        except ValueError:
            payload = text
        return code, payload, err.getvalue()

    def test_submit_by_names_and_replay_with_the_same_key(self):
        argv = (
            "submit", "--name", "liver_rep1", "--protocol", "RNA-seq", "--workspace", "ws1",
            "--input", "sample.fq", "--parameter", "threads=4;", "--key", "liver-rep1",
        )
        code, first, err = self.run_cli(*argv)
        self.assertEqual(code, EXIT_OK, err)
        self.assertEqual(first["job"]["workspace"], self.workspace.id)
        self.assertEqual(first["job"]["protocol"], self.protocol.id)

        code, second, err = self.run_cli(*argv)
        self.assertEqual(code, EXIT_OK)
        self.assertEqual(second["job"]["id"], first["job"]["id"])
        self.assertIn("already did this", err)
        self.assertEqual(Job.objects.filter(job_name="liver_rep1").count(), 1)

    def test_list_all_pages_summary_and_one_job(self):
        for index in range(3):
            self.make_job(job_name="run-%d" % index, workspace=self.workspace)
        self.make_job(user=self.other, job_name="bobs-job")
        code, listed, _err = self.run_cli("jobs", "--workspace", str(self.workspace.id), "--page-size", "1", "--all")
        self.assertEqual(code, EXIT_OK)
        self.assertEqual(sorted(row["job_name"] for row in listed["jobs"]), ["run-0", "run-1", "run-2"])
        self.assertEqual(listed["total"], 3)

        code, summary, _err = self.run_cli("summary", "--workspace", str(self.workspace.id))
        self.assertEqual(summary["total"], 3)

        job_id = listed["jobs"][0]["id"]
        code, detail, _err = self.run_cli("job", str(job_id))
        self.assertEqual(detail["job"]["id"], job_id)

    def test_edit_rerun_and_assignment(self):
        job = self.make_job(job_name="edit-me", status=JobStatus.WRONG, workspace=self.workspace)
        code, edited, err = self.run_cli("edit", str(job.id), "--parameter", "threads=8;")
        self.assertEqual(code, EXIT_OK, err)
        self.assertIn("parameter", edited["changed"])
        job.refresh_from_db()
        self.assertEqual(job.parameter, "threads=8;")

        code, rerun, err = self.run_cli("rerun", str(job.id), "--mode", "resume")
        self.assertEqual(code, EXIT_OK, err)
        self.assertEqual(rerun["mode"], "resume")
        job.refresh_from_db()
        self.assertEqual(job.status, JobStatus.WAITING)

        code, moved, err = self.run_cli("set-workspace", str(job.id), "--clear")
        self.assertEqual(code, EXIT_OK, err)
        self.assertIsNone(moved["job"]["workspace"])

    def test_wait_reports_a_failed_job(self):
        done = self.make_job(job_name="done", status=JobStatus.FINISHED)
        failed = self.make_job(job_name="broken", status=JobStatus.WRONG)
        code, payload, err = self.run_cli("wait", str(done.id), str(failed.id), "--interval", "0")
        self.assertEqual(code, EXIT_PARTIAL)
        self.assertEqual([job["status_label"] for job in payload["jobs"]], ["Finished", "Failed"])
        self.assertIn("broken: Failed", err)

    def test_download_saves_a_result_and_refuses_to_overwrite(self):
        job = self.make_job(job_name="files")
        with tempfile.TemporaryDirectory() as tmp:
            folder = os.path.join(tmp, str(self.user.id), "results", "reports")
            os.makedirs(folder)
            with open(os.path.join(folder, "counts.txt"), "w", encoding="utf-8") as handle:
                handle.write("gene\t1\n")
            job.run_dir = tmp
            job.result = "results"
            job.save(update_fields=["run_dir", "result"])

            code, files, _err = self.run_cli("files", str(job.id), "--all")
            self.assertEqual([item["name"] for item in files["items"]], ["reports/counts.txt"])

            target = os.path.join(tmp, "copy.txt")
            code, saved, err = self.run_cli("download", str(job.id), "reports/counts.txt", "-o", target)
            self.assertEqual(code, EXIT_OK, err)
            self.assertEqual(saved["size"], 7)
            with open(target, encoding="utf-8") as handle:
                self.assertEqual(handle.read(), "gene\t1\n")

            with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                main(["download", str(job.id), "reports/counts.txt", "-o", target], out=io.StringIO(), client=self.api)

            code, _payload, err = self.run_cli("download", str(job.id), "../../secret.txt", "-o", target, "--force")
            self.assertEqual(code, EXIT_FAILED)
            self.assertIn("File not found", err)

    def test_other_accounts_jobs_and_bad_tokens_fail_cleanly(self):
        foreign = self.make_job(user=self.other, job_name="bobs-job")
        code, payload, err = self.run_cli("job", str(foreign.id))
        self.assertEqual(code, EXIT_FAILED)
        self.assertIsNone(payload)
        self.assertEqual(json.loads(err)["status"], 404)

        wrong = Transport("http://testserver", "not-a-key", opener=self.opener, sleep=lambda _s: None)
        code, _payload, err = self.run_cli("jobs", client=wrong)
        self.assertEqual(code, EXIT_FAILED)
        self.assertIn("Account page", err)

    def test_create_workspace_and_import_protocol(self):
        code, created, err = self.run_cli("create-workspace", "benchmark", "--description", "Comparison runs")
        self.assertEqual(code, EXIT_OK, err)
        self.assertEqual(created["workspace"]["name"], "benchmark")

        document = {"name": "trim-reads", "step": [{"software": "fastp", "parameter": "-i {{InputFile:1}}"}]}
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as handle:
            json.dump(document, handle)
        self.addCleanup(os.remove, handle.name)
        code, imported, err = self.run_cli("import", handle.name)
        self.assertEqual(code, EXIT_OK, err)
        self.assertEqual(imported["protocol"]["name"], "trim-reads")
        self.assertEqual(len(set(self.opener.keys)), 2)

    def test_environments(self):
        VirtualEnvironment.objects.create(name="analysis", value="analysis", user=self.user)
        VirtualEnvironment.objects.create(name="r-env", ve_type="venv", value="/opt/r", user=None)
        code, payload, err = self.run_cli("environments", "-q", "analysis")
        self.assertEqual(code, EXIT_OK, err)
        self.assertEqual([row["name"] for row in payload["environments"]], ["analysis"])
        self.assertTrue(payload["environments"][0]["used_by_name"])

    def test_status_lists_and_workspace_names_filter_on_the_server(self):
        other = self.workspace.__class__.objects.create(name="other", user=self.user)
        self.make_job(job_name="failed-here", status=JobStatus.WRONG, workspace=self.workspace)
        self.make_job(job_name="stopped-here", status=JobStatus.INTERRUPTED, workspace=self.workspace)
        self.make_job(job_name="done-here", status=JobStatus.FINISHED, workspace=self.workspace)
        self.make_job(job_name="failed-elsewhere", status=JobStatus.WRONG, workspace=other)
        code, listed, err = self.run_cli("jobs", "--status=-3,2", "--workspace", "ws1", "--all")
        self.assertEqual(code, EXIT_OK, err)
        self.assertEqual(sorted(row["job_name"] for row in listed["jobs"]), ["failed-here", "stopped-here"])

        err = io.StringIO()
        with contextlib.redirect_stderr(err), self.assertRaises(SystemExit) as caught:
            main(["summary", "--workspace", "missing"], out=io.StringIO(), client=self.api)
        self.assertEqual(caught.exception.code, 2)
        self.assertIn("was not found", err.getvalue())

    def test_download_into_an_existing_folder(self):
        job = self.make_job(job_name="files")
        with tempfile.TemporaryDirectory() as tmp:
            folder = os.path.join(tmp, str(self.user.id), "results")
            os.makedirs(folder)
            with open(os.path.join(folder, "counts.txt"), "w", encoding="utf-8") as handle:
                handle.write("gene\t1\n")
            job.run_dir = tmp
            job.result = "results"
            job.save(update_fields=["run_dir", "result"])
            out_dir = os.path.join(tmp, "out")
            os.makedirs(out_dir)
            code, saved, err = self.run_cli("download", str(job.id), "counts.txt", "-o", out_dir, "--force")
            self.assertEqual(code, EXIT_OK, err)
            self.assertEqual(saved["saved"], os.path.join(out_dir, "counts.txt"))
            self.assertEqual(saved["size"], 7)
