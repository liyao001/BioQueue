import contextlib
import io
import json
import os
import unittest
from http.client import HTTPMessage
from unittest import mock
from urllib import error as urlerror

from BioQueue import api_client
from BioQueue.api_client import main
from BioQueue.client import (
    BioQueueError,
    Transport,
    UsageError,
    _NoRedirect,
    collect_pages,
    wait_for_jobs,
)


def _headers(values):
    message = HTTPMessage()
    for name, value in values.items():
        message[name] = value
    return message


class _Reply:
    def __init__(self, status, body, headers=None):
        self.status = status
        if isinstance(body, (dict, list)):
            self._content = json.dumps(body).encode("utf-8")
            kind = "application/json"
        else:
            self._content = body if isinstance(body, bytes) else str(body).encode("utf-8")
            kind = "application/octet-stream"
        merged = {"Content-Type": kind}
        merged.update(headers or {})
        self.headers = _headers(merged)

    def read(self, size=-1):
        if size is None or size < 0:
            content, self._content = self._content, b""
            return content
        content, self._content = self._content[:size], self._content[size:]
        return content

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class FakeOpener:
    """Replays scripted outcomes: (status, body[, headers]) or an exception."""

    def __init__(self, *outcomes):
        self.outcomes = list(outcomes)
        self.requests = []

    def open(self, req, timeout=None):
        self.requests.append(req)
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        status, body = outcome[0], outcome[1]
        headers = outcome[2] if len(outcome) > 2 else None
        reply = _Reply(status, body, headers)
        if status >= 300:
            raise urlerror.HTTPError(req.full_url, status, "error", reply.headers, io.BytesIO(reply.read()))
        return reply


def make_client(*outcomes, retries=3):
    opener = FakeOpener(*outcomes)
    client = Transport("http://bioq.test:8000/", "secret-token", retries=retries, opener=opener, sleep=lambda _s: None)
    return client, opener


def run(argv, client):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stderr(err):
        code = main(argv, out=out, client=client)
    return code, out.getvalue(), err.getvalue()


class UrlTests(unittest.TestCase):
    def setUp(self):
        self.client = Transport("http://bioq.test:8000/", "t")

    def test_paths_get_the_api_prefix_and_a_trailing_slash(self):
        self.assertEqual(self.client.url("jobs"), "http://bioq.test:8000/api/v1/jobs/")
        self.assertEqual(self.client.url("/api/v1/jobs/12"), "http://bioq.test:8000/api/v1/jobs/12/")
        self.assertEqual(self.client.url(""), "http://bioq.test:8000/api/v1/")

    def test_query_values_are_encoded_and_none_is_dropped(self):
        url = self.client.url("jobs/files?name=a b", {"workspace": 4, "status": None, "flag": True})
        self.assertEqual(url, "http://bioq.test:8000/api/v1/jobs/files/?name=a+b&workspace=4&flag=1")

    def test_full_urls_are_refused(self):
        with self.assertRaises(UsageError):
            self.client.url("http://elsewhere/api/v1/jobs/")


class RequestTests(unittest.TestCase):
    def test_bearer_token_and_json_body(self):
        client, opener = make_client((201, {"job": {"id": 7}}))
        client.post("jobs/", {"job_name": "a"}, key="run-a")
        req = opener.requests[0]
        self.assertEqual(req.get_method(), "POST")
        self.assertEqual(req.get_header("Authorization"), "Bearer secret-token")
        self.assertEqual(req.get_header("Idempotency-key"), "run-a")
        self.assertEqual(json.loads(req.data), {"job_name": "a"})

    def test_post_retries_a_dropped_connection_with_the_same_key(self):
        client, opener = make_client(urlerror.URLError("reset"), (201, {"job": {"id": 7}}))
        response = client.call("POST", "jobs/", body={"job_name": "a"})
        self.assertEqual(response.data["job"]["id"], 7)
        keys = [req.get_header("Idempotency-key") for req in opener.requests]
        self.assertEqual(len(keys), 2)
        self.assertTrue(keys[0].startswith("auto-"))
        self.assertEqual(keys[0], keys[1])

    def test_in_progress_conflict_waits_and_asks_again(self):
        client, opener = make_client(
            (409, {"error": "A request with this Idempotency-Key is already in progress."}),
            (201, {"job": {"id": 9}}),
        )
        self.assertEqual(client.post("jobs/", {}, key="k").data["job"]["id"], 9)
        self.assertEqual(len(opener.requests), 2)

    def test_gateway_errors_retry_but_client_errors_do_not(self):
        client, opener = make_client((503, "busy"), (200, {"ok": True}))
        self.assertEqual(client.get("jobs/"), {"ok": True})
        client, opener = make_client((400, {"error": "job_name is required."}))
        with self.assertRaises(BioQueueError) as caught:
            client.post("jobs/", {})
        self.assertEqual(caught.exception.status, 400)
        self.assertEqual(str(caught.exception), "job_name is required.")
        self.assertEqual(len(opener.requests), 1)

    def test_retries_stop_at_the_limit(self):
        client, opener = make_client(*[urlerror.URLError("down")] * 3, retries=2)
        with self.assertRaises(BioQueueError) as caught:
            client.get("jobs/")
        self.assertEqual(caught.exception.status, 0)
        self.assertEqual(len(opener.requests), 3)

    def test_redirects_are_not_followed(self):
        handler = _NoRedirect()
        self.assertIsNone(handler.redirect_request(None, None, 302, "Found", {}, "https://elsewhere/"))
        client, _opener = make_client((302, "", {"Location": "https://bioq.test/api/v1/jobs/"}))
        with self.assertRaises(BioQueueError) as caught:
            client.get("jobs/")
        self.assertIn("BIOQUEUE_URL", str(caught.exception))

    def test_unauthorized_explains_where_the_key_is(self):
        client, _opener = make_client((401, {"error": "Missing or invalid Bearer token."}))
        with self.assertRaises(BioQueueError) as caught:
            client.get("jobs/")
        self.assertIn("Account page", str(caught.exception))


class PagingTests(unittest.TestCase):
    def test_page_numbers_are_followed(self):
        client, opener = make_client(
            (200, {"jobs": [{"id": 1}], "page": 1, "page_size": 1, "total": 2, "has_next": True}),
            (200, {"jobs": [{"id": 2}], "page": 2, "page_size": 1, "total": 2, "has_next": False}),
        )
        merged = collect_pages(client, "jobs/", {"page_size": 1})
        self.assertEqual([row["id"] for row in merged["jobs"]], [1, 2])
        self.assertEqual(merged["total"], 2)
        self.assertNotIn("has_next", merged)
        self.assertIn("page=2", opener.requests[1].full_url)

    def test_offsets_are_followed(self):
        client, opener = make_client(
            (200, {"items": [{"name": "a"}], "total": 2, "offset": 0, "has_more": True, "next_offset": 1}),
            (200, {"items": [{"name": "b"}], "total": 2, "offset": 1, "has_more": False, "next_offset": 2}),
        )
        merged = collect_pages(client, "jobs/3/files/", {"limit": 1})
        self.assertEqual([item["name"] for item in merged["items"]], ["a", "b"])
        self.assertIn("offset=1", opener.requests[1].full_url)


class WaitTests(unittest.TestCase):
    def test_returns_when_every_job_is_terminal(self):
        client, _opener = make_client(
            (200, {"job": {"id": 1, "status": 1}}),
            (200, {"job": {"id": 2, "status": -1}}),
            (200, {"job": {"id": 1, "status": -3}}),
        )
        seen = []
        jobs, timed_out = wait_for_jobs(
            client, [1, 2], interval=0, notify=lambda job, _jobs: job and seen.append(job), sleep=lambda _s: None
        )
        self.assertFalse(timed_out)
        self.assertEqual([job["status"] for job in jobs], [-3, -1])
        self.assertEqual(len(seen), 3)

    def test_times_out(self):
        client, _opener = make_client(*[(200, {"job": {"id": 1, "status": 0}})] * 3)
        ticks = iter([0, 4, 8, 12])
        jobs, timed_out = wait_for_jobs(
            client, [1], interval=4, timeout=10, clock=lambda: next(ticks), sleep=lambda _s: None
        )
        self.assertTrue(timed_out)
        self.assertEqual(jobs[0]["status"], 0)

    def test_exit_status_reports_failures_and_timeouts(self):
        client, _opener = make_client((200, {"job": {"id": 1, "status": -1}}))
        self.assertEqual(run(["wait", "1", "--quiet"], client)[0], api_client.EXIT_OK)
        client, _opener = make_client((200, {"job": {"id": 1, "status": 2}}))
        code, out, err = run(["wait", "1"], client)
        self.assertEqual(code, api_client.EXIT_PARTIAL)
        self.assertIn("Interrupted", err)
        self.assertEqual(json.loads(out)["jobs"][0]["status"], 2)


class CommandTests(unittest.TestCase):
    def test_submit_sends_only_given_fields_and_numeric_ids(self):
        client, opener = make_client((201, {"job": {"id": 5}}))
        code, out, _err = run(
            ["submit", "--name", "rep1", "--protocol", "12", "--workspace", "figure-3", "--gpu", "--key", "rep1"],
            client,
        )
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["job"]["id"], 5)
        self.assertEqual(
            json.loads(opener.requests[0].data),
            {"job_name": "rep1", "protocol": 12, "workspace": "figure-3", "is_gpu_job": True},
        )

    def test_clean_rerun_needs_confirmation(self):
        client, opener = make_client()
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as caught:
            main(["rerun", "3", "--mode", "clean"], out=io.StringIO(), client=client)
        self.assertEqual(caught.exception.code, 2)
        self.assertEqual(opener.requests, [])

    def test_batch_partial_success_exits_three(self):
        client, opener = make_client((207, {"created": 1, "errors": [{"line": 2, "error": "bad"}], "jobs": [{"id": 1}]}))
        with mock.patch.object(api_client, "_text", return_value="7\ta\tx\t\n7\tb\ty\t\n"):
            code, _out, err = run(["batch", "rows.tsv", "--compact", "--runner", "3"], client)
        self.assertEqual(code, api_client.EXIT_PARTIAL)
        self.assertIn("Do not resubmit", err)
        self.assertEqual(json.loads(opener.requests[0].data)["runner"], 3)

    def test_errors_go_to_stderr_with_the_key_after_a_lost_post(self):
        client, _opener = make_client(*[urlerror.URLError("down")] * 4)
        code, out, err = run(["post", "jobs/", "-d", "{}", "--key", "k1"], client)
        self.assertEqual(code, api_client.EXIT_FAILED)
        self.assertEqual(out, "")
        self.assertIn('"idempotency_key": "k1"', err)
        self.assertIn("--key k1", err)

    def test_missing_token_fails_before_any_request(self):
        with mock.patch.dict(os.environ, {"BIOQUEUE_TOKEN": "", "BIOQUEUE_TOKEN_FILE": ""}):
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                code = main(["--url", "http://127.0.0.1:9", "jobs"], out=io.StringIO())
        self.assertEqual(code, api_client.EXIT_FAILED)
        self.assertIn("BIOQUEUE_TOKEN", err.getvalue())

    def test_bioqueue_api_dispatches_without_the_setup_parser(self):
        from BioQueue import cli

        with mock.patch.object(api_client, "main", return_value=0) as api_main:
            self.assertEqual(cli.main(["api", "jobs", "--status", "-3"]), 0)
        api_main.assert_called_once_with(["jobs", "--status", "-3"])


if __name__ == "__main__":
    unittest.main()
