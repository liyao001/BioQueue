import http.client
import io
import json
import os
import pathlib
import sys
import tempfile
import types
import unittest
import warnings
from unittest import mock
from urllib import error as urlerror

from BioQueue import client as client_module
from BioQueue.client import (
    KEEP,
    BioQueueClient,
    BioQueueError,
    Transport,
    UsageError,
    WaitTimeout,
    connect,
    edit_body,
    input_text,
    parameter_text,
    ref,
    status_filter,
    status_value,
)
from BioQueue.tests.test_api_client import FakeOpener, _Reply


def make(*outcomes):
    opener = FakeOpener(*outcomes)
    transport = Transport("http://bioq.test", "secret-token", opener=opener, sleep=lambda _s: None)
    return BioQueueClient(transport=transport), opener


def body_of(req):
    return json.loads(req.data)


class FakePandas(types.ModuleType):
    def __init__(self):
        super().__init__("pandas")
        self.DataFrame = lambda rows: ("frame", rows)
        self.read_csv = lambda handle, **kwargs: ("csv", handle.read(), kwargs)


class ValueTests(unittest.TestCase):
    def test_status_names_numbers_and_strings(self):
        self.assertEqual(status_value("failed"), -3)
        self.assertEqual(status_value("Waiting for resources"), -2)
        self.assertEqual(status_value("waiting_for_resources"), -2)
        self.assertEqual(status_value("-1"), -1)
        self.assertEqual(status_value(2), 2)
        self.assertIsNone(status_value(None))
        with self.assertRaises(UsageError):
            status_value("done")
        with self.assertRaises(UsageError):
            status_value(7)

    def test_parameters_and_inputs(self):
        self.assertEqual(parameter_text({"threads": 8, "genome": "hg38"}), "threads=8;genome=hg38;")
        self.assertEqual(parameter_text("threads=8;"), "threads=8;")
        with self.assertRaises(UsageError):
            parameter_text({"a;b": 1})
        with self.assertRaises(UsageError):
            parameter_text({"a": "x;y"})
        self.assertEqual(input_text(["r1.fq", pathlib.Path("r2.fq")]), "r1.fq;r2.fq")
        with self.assertRaises(UsageError):
            input_text(["a;b"])

    def test_refs_take_ids_names_and_records(self):
        self.assertEqual(ref(4), 4)
        self.assertEqual(ref("4"), 4)
        self.assertEqual(ref("figure-3"), "figure-3")
        self.assertEqual(ref({"id": 9, "name": "x"}), 9)
        self.assertEqual(ref({"job": {"id": 11}}), 11)
        with self.assertRaises(UsageError):
            ref({"name": "no id"})

    def test_edit_body_keeps_unset_fields_and_clears_none(self):
        self.assertEqual(edit_body(parameters={"threads": 2}), {"parameter": "threads=2;"})
        self.assertEqual(edit_body(inputs=None, comments=KEEP), {"input_file": ""})
        with self.assertRaises(UsageError):
            edit_body()


class ClientTests(unittest.TestCase):
    def test_submit_shapes_python_values_and_returns_the_job(self):
        bioq, opener = make((201, {"job": {"id": 5, "job_name": "rep1"}}))
        job = bioq.submit(
            "rep1", "trim-reads", ["r1.fq", "r2.fq"], {"threads": 8}, workspace={"id": 3}, gpu=True, key="rep1"
        )
        self.assertEqual(job["id"], 5)
        self.assertEqual(
            body_of(opener.requests[0]),
            {
                "job_name": "rep1",
                "protocol": "trim-reads",
                "input_file": "r1.fq;r2.fq",
                "parameter": "threads=8;",
                "workspace": 3,
                "is_gpu_job": True,
            },
        )
        self.assertEqual(opener.requests[0].get_header("Idempotency-key"), "rep1")

    def test_jobs_reads_every_page_or_stops_at_limit(self):
        pages = [
            (200, {"jobs": [{"id": 1}, {"id": 2}], "page": 1, "has_next": True}),
            (200, {"jobs": [{"id": 3}], "page": 2, "has_next": False}),
        ]
        bioq, opener = make(*pages)
        self.assertEqual([job["id"] for job in bioq.jobs(status="failed", workspace="7")], [1, 2, 3])
        self.assertIn("status=-3", opener.requests[0].full_url)
        self.assertIn("workspace=7", opener.requests[0].full_url)
        self.assertIn("page_size=100", opener.requests[0].full_url)

        bioq, opener = make(pages[0])
        self.assertEqual(len(bioq.jobs(limit=1)), 1)
        self.assertEqual(len(opener.requests), 1)

    def test_clean_rerun_needs_confirm_delete(self):
        bioq, opener = make((200, {"job": {"id": 3}, "mode": "clean", "resume": 0}))
        with self.assertRaises(UsageError):
            bioq.rerun(3, "clean")
        self.assertEqual(opener.requests, [])
        self.assertEqual(bioq.rerun({"id": 3}, "clean", confirm_delete=True)["mode"], "clean")
        self.assertEqual(body_of(opener.requests[0]), {"mode": "clean"})

    def test_wait_returns_one_record_for_one_job(self):
        bioq, _opener = make((200, {"job": {"id": 1, "status": 1}}), (200, {"job": {"id": 1, "status": -1}}))
        with mock.patch.object(client_module.time, "sleep"):
            job = bioq.wait({"id": 1}, interval=0, progress=False)
        self.assertEqual(job["status"], -1)

    def test_wait_can_raise_on_failure_and_on_timeout(self):
        bioq, _opener = make((200, {"job": {"id": 1, "status": -3, "status_label": "Failed"}}))
        with self.assertRaises(BioQueueError) as caught:
            bioq.wait([1], progress=False, raise_on_failure=True)
        self.assertIn("1 (Failed)", str(caught.exception))

        bioq, _opener = make((200, {"job": {"id": 1, "status": 0}}))
        with self.assertRaises(WaitTimeout) as caught:
            bioq.wait([1], interval=5, timeout=1, progress=False)
        self.assertEqual(caught.exception.jobs[0]["status"], 0)
        self.assertIsInstance(caught.exception, TimeoutError)

    def test_batch_rows_become_tsv_with_protocol_names_looked_up(self):
        bioq, opener = make(
            (200, {"protocols": [{"id": 7, "name": "trim-reads"}], "total": 1, "has_more": False}),
            (201, {"created": 2, "errors": [], "jobs": [{"id": 1}, {"id": 2}]}),
        )
        result = bioq.submit_batch(
            [
                {"name": "a", "protocol": "trim-reads", "inputs": ["x.fq"]},
                {"name": "b", "protocol": 7, "parameters": {"threads": 2}, "gpu": True},
            ],
            workspace=4,
        )
        self.assertEqual(result["created"], 2)
        body = body_of(opener.requests[1])
        self.assertEqual(body["tsv"], "7\ta\tx.fq\t\n7\tb\t\tthreads=2;\t\t1\n")
        self.assertEqual(body["workspace"], 4)

    def test_batch_rejects_unknown_protocol_names_before_posting(self):
        bioq, opener = make((200, {"protocols": [], "total": 0, "has_more": False}))
        with self.assertRaises(UsageError):
            bioq.submit_batch([{"name": "a", "protocol": "nope"}])
        self.assertEqual(len(opener.requests), 1)

    def test_replayed_posts_warn(self):
        bioq, _opener = make((201, {"job": {"id": 5}}, {"Idempotency-Replayed": "true"}))
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            bioq.submit("rep1", 1, key="rep1")
        self.assertIn("already did this", str(caught[0].message))

    def test_frames_and_tables_use_pandas_only_when_asked(self):
        bioq, _opener = make((200, {"workspaces": [{"id": 1, "name": "ws"}]}), (200, b"a,b\n1,2\n"))
        with mock.patch.dict(sys.modules, {"pandas": FakePandas()}):
            self.assertEqual(bioq.workspaces(as_frame=True), ("frame", [{"id": 1, "name": "ws"}]))
            self.assertEqual(bioq.read_csv(3, "t.csv", sep=","), ("csv", b"a,b\n1,2\n", {"sep": ","}))
        bioq, _opener = make((200, {"runners": []}))
        with mock.patch.dict(sys.modules, {"pandas": None}), self.assertRaises(ImportError):
            bioq.runners(as_frame=True)

    def test_download_into_a_file_object(self):
        bioq, opener = make((200, b"gene\t1\n"))
        sink = io.BytesIO()
        bioq.download(3, "reports/counts.tsv", sink)
        self.assertEqual(sink.getvalue(), b"gene\t1\n")
        self.assertIn("name=reports%2Fcounts.tsv", opener.requests[0].full_url)


class ProgressTests(unittest.TestCase):
    def test_notebook_shows_one_updating_line(self):
        updates = []

        class Handle:
            def update(self, text):
                updates.append(text)

        display_module = types.ModuleType("IPython.display")
        display_module.display = lambda text, display_id=False: Handle()
        ipython = types.ModuleType("IPython")
        ipython.display = display_module
        bioq, _opener = make(
            (200, {"job": {"id": 1, "status": 1}}),
            (200, {"job": {"id": 2, "status": -1}}),
            (200, {"job": {"id": 1, "status": -1}}),
        )
        with mock.patch.dict(sys.modules, {"IPython": ipython, "IPython.display": display_module}), \
                mock.patch.object(client_module, "_in_notebook", return_value=True), \
                mock.patch.object(client_module.time, "sleep"):
            bioq.wait([1, 2], interval=0)
        self.assertTrue(updates[0].startswith("2 jobs: 1 Finished, 1 Running"))
        self.assertTrue(updates[-1].startswith("2 jobs: 2 Finished"))

    def test_terminal_prints_status_changes(self):
        bioq, _opener = make((200, {"job": {"id": 1, "job_name": "rep1", "status": -1}}))
        err = io.StringIO()
        with mock.patch.object(client_module, "_in_notebook", return_value=False), \
                mock.patch.object(sys, "stderr", err):
            bioq.wait(1)
        self.assertEqual(err.getvalue(), "job 1 rep1: Finished\n")


class ReviewFixTests(unittest.TestCase):
    def test_filter_names_are_looked_up_and_sent_as_ids(self):
        bioq, opener = make(
            (200, {"workspaces": [{"id": 4, "name": "ws1"}, {"id": 5, "name": "other"}]}),
            (200, {"protocols": [{"id": 7, "name": "RNA-seq"}], "total": 1, "has_more": False}),
            (200, {"jobs": [], "page": 1, "has_next": False}),
        )
        bioq.jobs(workspace="ws1", protocol="RNA-seq")
        self.assertIn("workspace=4", opener.requests[2].full_url)
        self.assertIn("protocol=7", opener.requests[2].full_url)

    def test_unknown_or_shared_filter_names_fail_before_listing(self):
        bioq, opener = make((200, {"workspaces": [{"id": 4, "name": "ws"}, {"id": 5, "name": "ws"}]}))
        with self.assertRaises(UsageError) as caught:
            bioq.summary(workspace="ws")
        self.assertIn("matches several", str(caught.exception))
        self.assertEqual(len(opener.requests), 1)
        bioq, opener = make((200, {"workspaces": []}))
        with self.assertRaises(UsageError):
            bioq.check_file("a.txt", workspace="missing")
        self.assertEqual(len(opener.requests), 1)

    def test_status_lists(self):
        self.assertEqual(status_filter("-3,2"), "-3,2")
        self.assertEqual(status_filter("-3 2"), "-3,2")
        self.assertEqual(status_filter(["failed", "interrupted", "failed"]), "-3,2")
        self.assertEqual(status_filter("waiting for resources"), "-2")
        self.assertEqual(status_filter("failed, -1"), "-3,-1")
        self.assertIsNone(status_filter(""))
        with self.assertRaises(UsageError):
            status_filter("-3,9")

    def test_a_replay_after_this_calls_own_retry_does_not_warn(self):
        bioq, _opener = make(urlerror.URLError("reset"), (201, {"job": {"id": 5}}, {"Idempotency-Replayed": "true"}))
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            self.assertEqual(bioq.submit("rep1", 1)["id"], 5)
        self.assertEqual(caught, [])

    def test_in_progress_conflicts_wait_beyond_the_retry_count(self):
        busy = (409, {"error": "A request with this Idempotency-Key is already in progress."})
        opener = FakeOpener(busy, busy, busy, (201, {"job": {"id": 9}}))
        slept = []
        transport = Transport("http://bioq.test", "t", retries=0, opener=opener, sleep=slept.append)
        self.assertEqual(transport.post("jobs/", {}, key="k").data["job"]["id"], 9)
        self.assertEqual(slept, [5.0, 5.0, 5.0])

        opener = FakeOpener(busy, busy, busy)
        transport = Transport("http://bioq.test", "t", opener=opener, sleep=lambda _s: None, in_progress_wait=10)
        with self.assertRaises(BioQueueError) as caught:
            transport.post("jobs/", {}, key="k")
        self.assertEqual(caught.exception.status, 409)
        self.assertEqual(caught.exception.key, "k")

    def test_download_into_a_missing_folder_creates_it(self):
        bioq, _opener = make((200, b"data"))
        with tempfile.TemporaryDirectory() as tmp:
            saved = bioq.download(3, "reports/a.bam", os.path.join(tmp, "data") + os.sep)
            self.assertEqual(saved, os.path.join(tmp, "data", "a.bam"))
            with open(saved, "rb") as handle:
                self.assertEqual(handle.read(), b"data")

    def test_a_dropped_download_raises_and_leaves_no_partial_file(self):
        class Broken(_Reply):
            def read(self, size=-1):
                raise http.client.IncompleteRead(b"par", 10)

        opener = FakeOpener()
        opener.open = lambda req, timeout=None: Broken(200, b"")
        bioq = BioQueueClient(transport=Transport("http://bioq.test", "t", opener=opener))
        with tempfile.TemporaryDirectory() as tmp:
            target = os.path.join(tmp, "a.bam")
            with self.assertRaises(BioQueueError) as caught:
                bioq.download(3, "a.bam", target)
            self.assertIn("Lost the connection", str(caught.exception))
            self.assertEqual(os.listdir(tmp), [])
        with self.assertRaises(BioQueueError):
            bioq.read_bytes(3, "a.bam")


class ConnectTests(unittest.TestCase):
    def test_no_token_and_no_terminal_fails(self):
        with mock.patch.dict("os.environ", {"BIOQUEUE_TOKEN": "", "BIOQUEUE_TOKEN_FILE": ""}), \
                mock.patch.object(client_module, "_in_notebook", return_value=False), \
                mock.patch.object(sys.stdin, "isatty", return_value=False):
            with self.assertRaises(BioQueueError) as caught:
                connect("http://bioq.test")
        self.assertIn("BIOQUEUE_TOKEN", str(caught.exception))

    def test_prompts_for_the_key_and_checks_it(self):
        with mock.patch.dict("os.environ", {"BIOQUEUE_TOKEN": "", "BIOQUEUE_TOKEN_FILE": ""}), \
                mock.patch.object(client_module, "_in_notebook", return_value=True), \
                mock.patch.object(client_module.getpass, "getpass", return_value="typed-key"), \
                mock.patch.object(BioQueueClient, "info", return_value={"version": 1}) as info:
            bioq = connect("http://bioq.test/")
        info.assert_called_once()
        self.assertEqual(bioq.transport.token, "typed-key")
        self.assertEqual(repr(bioq), "<BioQueueClient http://bioq.test>")
        self.assertNotIn("typed-key", repr(bioq))


if __name__ == "__main__":
    unittest.main()
