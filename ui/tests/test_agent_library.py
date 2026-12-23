"""``BioQueue.client`` against the real agent API views, through Django's test client."""

import os
import sys
import tempfile
import types
import warnings
from unittest import mock

from BioQueue.client import BioQueueClient, Transport, UsageError
from QueueDB.models import Job, JobStatus, Profile, VirtualEnvironment

from . import Ui3TestCase
from .test_agent_cli import DjangoOpener


class BioQueueLibraryTests(Ui3TestCase):
    def setUp(self):
        super().setUp()
        token = Profile.objects.get(user=self.user).api_key
        transport = Transport("http://testserver", token, opener=DjangoOpener(self.client), sleep=lambda _s: None)
        self.bioq = BioQueueClient(transport=transport)

    def test_submit_with_python_values_then_list_and_edit(self):
        job = self.bioq.submit(
            "liver_rep1", "RNA-seq", ["r1.fq", "r2.fq"], {"threads": 8, "genome": "hg38"},
            workspace="ws1", key="liver-rep1",
        )
        stored = Job.objects.get(pk=job["id"])
        self.assertEqual(stored.input_file, "r1.fq;r2.fq")
        self.assertEqual(stored.parameter, "threads=8;genome=hg38;")
        self.assertEqual(stored.workspace_id, self.workspace.id)

        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            again = self.bioq.submit(
                "liver_rep1", "RNA-seq", ["r1.fq", "r2.fq"], {"threads": 8, "genome": "hg38"},
                workspace="ws1", key="liver-rep1",
            )
        self.assertEqual(again["id"], job["id"])
        self.assertTrue(any("already did this" in str(item.message) for item in caught))

        listed = self.bioq.jobs(status="waiting", workspace=self.workspace)
        self.assertEqual([row["id"] for row in listed], [job["id"]])

        result = self.bioq.edit(job, parameters={"threads": 2}, comments=None)
        self.assertIn("parameter", result["changed"])
        stored.refresh_from_db()
        self.assertEqual(stored.parameter, "threads=2;")
        self.assertEqual(stored.comments, "")

        moved = self.bioq.set_workspace(job, None)
        self.assertIsNone(moved["workspace"])

    def test_rerun_wait_and_summary(self):
        failed = self.make_job(job_name="broken", status=JobStatus.WRONG)
        done = self.make_job(job_name="done", status=JobStatus.FINISHED)
        records = self.bioq.wait([failed.id, done], progress=False)
        self.assertEqual([job["status_label"] for job in records], ["Failed", "Finished"])
        self.assertEqual(self.bioq.summary()["total"], 2)

        with self.assertRaises(UsageError):
            self.bioq.rerun(failed.id, "clean")
        result = self.bioq.rerun(failed.id)
        self.assertEqual(result["mode"], "resume")
        failed.refresh_from_db()
        self.assertEqual(failed.status, JobStatus.WAITING)

    def test_batch_by_protocol_name(self):
        result = self.bioq.submit_batch(
            [
                {"name": "run-01", "protocol": "RNA-seq", "inputs": ["a.fq"]},
                {"name": "run-02", "protocol": self.protocol.id, "parameters": {"threads": 4}},
            ],
            workspace=self.workspace.id,
            compact=True,
        )
        self.assertEqual(result["created"], 2, result)
        self.assertEqual(
            sorted(Job.objects.filter(workspace=self.workspace).values_list("job_name", flat=True)),
            ["run-01", "run-02"],
        )
        self.assertEqual(Job.objects.get(job_name="run-02").parameter, "threads=4;")

    def test_files_read_and_download(self):
        job = self.make_job(job_name="files")
        with tempfile.TemporaryDirectory() as tmp:
            folder = os.path.join(tmp, str(self.user.id), "results")
            os.makedirs(folder)
            with open(os.path.join(folder, "counts.tsv"), "w", encoding="utf-8") as handle:
                handle.write("gene\tcount\nTP53\t4\n")
            job.run_dir = tmp
            job.result = "results"
            job.save(update_fields=["run_dir", "result"])

            self.assertEqual([item["name"] for item in self.bioq.files(job.id)], ["counts.tsv"])
            self.assertEqual(self.bioq.read_text(job.id, "counts.tsv"), "gene\tcount\nTP53\t4\n")

            pandas = types.ModuleType("pandas")
            pandas.read_csv = lambda handle, **kwargs: (handle.read(), kwargs)
            with mock.patch.dict(sys.modules, {"pandas": pandas}):
                content, kwargs = self.bioq.read_csv(job.id, "counts.tsv", sep="\t")
            self.assertEqual(content, b"gene\tcount\nTP53\t4\n")
            self.assertEqual(kwargs, {"sep": "\t"})

            saved = self.bioq.download(job.id, "counts.tsv", os.path.join(tmp, "copy.tsv"))
            with open(saved, encoding="utf-8") as handle:
                self.assertEqual(handle.read(), "gene\tcount\nTP53\t4\n")
            with self.assertRaises(FileExistsError):
                self.bioq.download(job.id, "counts.tsv", saved)
            self.assertEqual(self.bioq.download(job.id, "counts.tsv", tmp, overwrite=True),
                             os.path.join(tmp, "counts.tsv"))

    def test_workspaces_runners_environments_and_protocols(self):
        created = self.bioq.create_workspace("benchmark", "Comparison runs")
        self.assertIn("benchmark", [row["name"] for row in self.bioq.workspaces()])
        self.assertEqual(created["description"], "Comparison runs")
        self.assertEqual(self.bioq.runners(), [])

        VirtualEnvironment.objects.create(name="analysis", value="analysis", user=self.user)
        self.assertEqual([row["name"] for row in self.bioq.environments("analysis")], ["analysis"])

        imported = self.bioq.import_protocol(
            {"name": "trim-reads", "step": [{"software": "fastp", "parameter": "-i {{InputFile:1}}"}]}
        )
        protocol_id = imported["protocol"]["id"]
        self.assertIn("trim-reads", [row["name"] for row in self.bioq.protocols()])
        self.assertEqual(self.bioq.protocol(protocol_id)["name"], "trim-reads")

    def test_name_filters_only_return_that_workspace(self):
        other = self.workspace.__class__.objects.create(name="other", user=self.user)
        here = self.make_job(job_name="here", status=JobStatus.WRONG, workspace=self.workspace)
        self.make_job(job_name="elsewhere", status=JobStatus.WRONG, workspace=other)
        rows = self.bioq.jobs(workspace="ws1", status="failed")
        self.assertEqual([row["id"] for row in rows], [here.id])
        self.assertEqual(self.bioq.summary(workspace="ws1", protocol="RNA-seq")["total"], 1)
        with self.assertRaises(UsageError):
            self.bioq.jobs(workspace="nope")
