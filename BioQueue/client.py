"""Python client for a running BioQueue, for notebooks and scripts.

    from BioQueue.client import connect

    bioq = connect()     # BIOQUEUE_URL and BIOQUEUE_TOKEN, or asks for the key
    failed = bioq.jobs(workspace="figure-3", status="failed")
    job = bioq.submit("liver_rep1", protocol="trim-reads",
                      inputs=["r1.fq.gz", "r2.fq.gz"], parameters={"threads": 8},
                      key="liver-rep1")
    bioq.wait(job)
    print(bioq.logs(job, stderr=True))
    counts = bioq.read_csv(job, "counts.tsv", sep="\\t")

Jobs, workspaces, runners, and protocols can be given as an id, a unique
name (except jobs), or a record this client returned. Lists come back as
lists of dicts; ``as_frame=True`` returns a pandas DataFrame instead, and is
the only feature that needs pandas.

A failed request raises ``BioQueueError`` with ``status`` (0 when no response
arrived), the server's message, and ``key``: the idempotency key a POST used.
Every POST carries one. Without ``key=`` the client makes one for that call
and reuses it when it retries a dropped connection, so a retry never creates a
second job. Pass a stable ``key`` (such as ``"liver-rep1"``) to make a repeated
call return the first result instead of acting twice.

This module uses only the standard library and does not load Django. The
``bioqueue api`` command is built on it.
"""

import getpass
import http.client
import io
import json
import os
import sys
import time
import uuid
import warnings
from urllib import error as urlerror
from urllib import parse, request

DEFAULT_URL = "http://127.0.0.1:8000"
API_PREFIX = "/api/v1/"
TOKEN_HELP = (
    "Set BIOQUEUE_TOKEN (or BIOQUEUE_TOKEN_FILE) to the API key shown on the "
    "Account page (/ui/account/)."
)

STATUS_LABELS = {
    -3: "Failed",
    -2: "Waiting for resources",
    -1: "Finished",
    0: "Waiting",
    1: "Running",
    2: "Interrupted",
}
STATUS_NAMES = {
    "failed": -3,
    "waiting for resources": -2,
    "resources": -2,
    "finished": -1,
    "waiting": 0,
    "running": 1,
    "interrupted": 2,
}
FINISHED = -1
TERMINAL = {-1, -3, 2}
RERUN_MODES = ("resume", "insitu", "clean")

RETRY_STATUSES = {502, 503, 504}
IN_PROGRESS = "already in progress"
IN_PROGRESS_POLL = 5.0
IN_PROGRESS_WAIT = 130.0
PAGE_SIZE = 100
FILE_PAGE = 1000
CHUNK = 1 << 20


class BioQueueError(Exception):
    """A request that failed. ``status`` is 0 when no response arrived."""

    def __init__(self, message, status=0, body=None, key=""):
        super().__init__(message)
        self.status = status
        self.body = body
        self.key = key


class WaitTimeout(BioQueueError, TimeoutError):
    """``wait`` gave up. ``jobs`` holds the latest records; the jobs keep running."""

    def __init__(self, message, jobs):
        super().__init__(message)
        self.jobs = jobs


class TargetExists(FileExistsError):
    """``download`` found a file at ``path`` and ``overwrite`` was false."""

    def __init__(self, path):
        super().__init__("%s already exists. Pass overwrite=True or another path." % path)
        self.path = path


class UsageError(ValueError):
    """An argument the client cannot turn into a request."""


class _Keep:
    def __repr__(self):
        return "KEEP"


KEEP = _Keep()
"""Default for ``edit`` fields: leave the field as it is. ``None`` clears it."""


# Transport ---------------------------------------------------------------


class _NoRedirect(request.HTTPRedirectHandler):
    """Refuse redirects so the bearer token never follows one to another host."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class Response:
    def __init__(self, status, headers, data):
        self.status = status
        self.headers = headers
        self.data = data
        self.key = ""
        self.retried = False

    @property
    def replayed(self):
        return (self.headers.get("Idempotency-Replayed") or "") == "true"

    @property
    def replayed_earlier_call(self):
        """True when the stored response came from an earlier call with this key.

        A replay after this call's own retry is that call's first attempt
        landing, so the work was done now and is not reported as a replay.
        """
        return self.replayed and not self.retried


class Transport:
    """HTTP for ``/api/v1/``: auth, idempotency keys, retries, decoding."""

    def __init__(self, base_url, token, timeout=60.0, retries=3, opener=None, sleep=time.sleep,
                 in_progress_wait=IN_PROGRESS_WAIT):
        self.base_url = (base_url or DEFAULT_URL).rstrip("/")
        self.token = token
        self.timeout = timeout
        self.retries = max(0, retries)
        self.in_progress_wait = in_progress_wait
        self.opener = opener or request.build_opener(_NoRedirect)
        self.sleep = sleep

    def __repr__(self):
        return "<Transport %s>" % self.base_url

    def url(self, path, query=None):
        path = (path or "").strip()
        if path.startswith(("http://", "https://")):
            raise UsageError("Give an API path such as jobs/ rather than a full URL.")
        path = path.lstrip("/")
        if path.startswith(API_PREFIX.lstrip("/")):
            path = path[len(API_PREFIX) - 1:]
        path, _, inline = path.partition("?")
        if path and not path.endswith("/"):
            path += "/"
        pairs = parse.parse_qsl(inline, keep_blank_values=True)
        for name, value in (query or {}).items():
            if value is None:
                continue
            if isinstance(value, bool):
                value = "1" if value else "0"
            pairs.append((name, str(value)))
        url = self.base_url + API_PREFIX + path
        if pairs:
            url += "?" + parse.urlencode(pairs)
        return url

    def call(self, method, path, query=None, body=None, key=None, raw_body=None, stream=False):
        """Send one request and return a ``Response``.

        Dropped connections and 502/503/504 are retried ``retries`` times. A
        POST is retried with the same idempotency key. A 409 for a key still in
        progress is asked again every few seconds for up to
        ``in_progress_wait`` seconds, which covers the server's two-minute
        limit on an abandoned claim.
        """
        if not self.token:
            raise BioQueueError("No API token. " + TOKEN_HELP)
        headers = {"Authorization": "Bearer " + self.token, "Accept": "application/json"}
        data = None
        if raw_body is not None:
            data = raw_body if isinstance(raw_body, bytes) else raw_body.encode("utf-8")
            headers["Content-Type"] = "text/tab-separated-values; charset=utf-8"
        elif body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        if method == "POST":
            key = key or "auto-" + uuid.uuid4().hex
            headers["Idempotency-Key"] = key
        url = self.url(path, query)
        attempt = 0
        waited = 0.0
        while True:
            try:
                response = self._send(method, url, data, headers, stream)
            except BioQueueError as exc:
                exc.key = key or ""
                if exc.status == 409 and IN_PROGRESS in str(exc) and waited < self.in_progress_wait:
                    self.sleep(IN_PROGRESS_POLL)
                    waited += IN_PROGRESS_POLL
                    continue
                if not (attempt < self.retries and (exc.status == 0 or exc.status in RETRY_STATUSES)):
                    raise
            else:
                response.key = key or ""
                response.retried = attempt > 0
                return response
            attempt += 1
            self.sleep(min(2 ** (attempt - 1), 30))

    def _send(self, method, url, data, headers, stream):
        req = request.Request(url, data=data, headers=headers, method=method)
        try:
            handle = self.opener.open(req, timeout=self.timeout)
        except urlerror.HTTPError as exc:
            raise _http_error(exc) from None
        except (urlerror.URLError, OSError) as exc:
            reason = getattr(exc, "reason", exc)
            raise BioQueueError("Cannot reach %s: %s" % (self.base_url, reason)) from None
        if stream:
            return Response(handle.status, handle.headers, handle)
        try:
            with handle:
                content = handle.read()
        except OSError as exc:
            raise BioQueueError(
                "Lost the connection to %s while reading the response: %s" % (self.base_url, exc)
            ) from None
        return Response(handle.status, handle.headers, _decode(handle.headers, content))

    def get(self, path, query=None):
        return self.call("GET", path, query=query).data

    def post(self, path, body=None, key=None):
        return self.call("POST", path, body=body if body is not None else {}, key=key)


def _decode(headers, content):
    kind = (headers.get("Content-Type") or "").split(";")[0].strip().lower()
    if kind == "application/json":
        try:
            return json.loads(content.decode("utf-8"))
        except ValueError:
            pass
    return content.decode("utf-8", errors="replace")


def _http_error(exc):
    status = exc.code
    try:
        content = exc.read()
    except Exception:
        content = b""
    body = _decode(exc.headers or {}, content) if content else None
    if 300 <= status < 400:
        target = (exc.headers or {}).get("Location", "")
        message = "The server redirected to %s. Check BIOQUEUE_URL (http or https, host, and port)." % (
            target or "another address"
        )
    elif isinstance(body, dict) and body.get("error"):
        message = str(body["error"])
    else:
        message = "HTTP %s" % status
    if status == 401:
        message += " " + TOKEN_HELP
    return BioQueueError(message, status=status, body=body)


def read_token():
    """The key from BIOQUEUE_TOKEN or the file BIOQUEUE_TOKEN_FILE names, or ``""``."""
    token = os.environ.get("BIOQUEUE_TOKEN", "").strip()
    if token:
        return token
    path = os.environ.get("BIOQUEUE_TOKEN_FILE", "").strip()
    if path:
        try:
            with open(os.path.expanduser(path), encoding="utf-8") as handle:
                return handle.read().strip()
        except OSError as exc:
            raise BioQueueError("Cannot read BIOQUEUE_TOKEN_FILE: %s" % (exc.strerror or exc)) from None
    return ""


def collect_pages(transport, path, query, list_key=None, limit=None):
    """Follow ``page``/``has_next`` or ``offset``/``next_offset`` to the end.

    ``list_key`` names the list to merge. Without it, ``jobs`` or ``items``
    is used, whichever the first page has. ``limit`` stops after that many rows.
    """
    query = dict(query or {})
    rows = []
    while True:
        payload = transport.get(path, query)
        if not isinstance(payload, dict):
            return payload
        if list_key is None:
            list_key = next((name for name in ("jobs", "items") if isinstance(payload.get(name), list)), None)
            if list_key is None:
                return payload
        rows.extend(payload.get(list_key) or [])
        if limit is not None and len(rows) >= limit:
            rows = rows[:limit]
            break
        if payload.get("has_next"):
            query["page"] = int(payload.get("page") or query.get("page") or 1) + 1
            continue
        if payload.get("has_more") and "next_offset" in payload:
            next_offset = int(payload.get("next_offset") or 0)
            if next_offset <= int(query.get("offset") or 0):
                break
            query["offset"] = next_offset
            continue
        break
    merged = {key: value for key, value in payload.items() if key not in (
        list_key, "page", "page_size", "has_next", "has_more", "offset", "limit", "next_offset",
    )}
    merged[list_key] = rows
    merged.setdefault("total", len(rows))
    return merged


def wait_for_jobs(transport, ids, interval=5.0, timeout=None, notify=None, clock=time.monotonic, sleep=time.sleep):
    """Poll until every job reaches Finished, Failed, or Interrupted.

    Returns ``(jobs, timed_out)``. ``jobs`` holds the latest record per id in
    the order given. ``notify(job, jobs)`` is called after each poll round
    with the job whose status changed (or ``None``) and the latest records.
    """
    order = list(dict.fromkeys(ids))
    started = clock()
    latest = {}
    pending = list(order)
    while True:
        changed = []
        for job_id in list(pending):
            job = transport.get("jobs/%s/" % job_id)["job"]
            previous = latest.get(job_id)
            latest[job_id] = job
            if previous is None or previous.get("status") != job.get("status"):
                changed.append(job)
            if job.get("status") in TERMINAL:
                pending.remove(job_id)
        current = [latest[i] for i in order if i in latest]
        if notify:
            for job in changed:
                notify(job, current)
            if not changed:
                notify(None, current)
        if not pending:
            return current, False
        if timeout is not None and clock() - started + interval > timeout:
            return current, True
        sleep(interval)


# Turning Python values into request fields -------------------------------


def ref(value):
    """An id or a unique name. Digits, records, and Django model objects become the numeric id."""
    if value is None:
        return None
    if isinstance(value, dict):
        record = value.get("job") if isinstance(value.get("job"), dict) else value
        if "id" not in record:
            raise UsageError("This record has no id.")
        return record["id"]
    if isinstance(value, bool):
        raise UsageError("Expected an id or a name, not %r." % value)
    if isinstance(value, int):
        return value
    if isinstance(getattr(value, "pk", None), int):
        return value.pk
    text = str(value).strip()
    return int(text) if text.isdigit() else text


def job_id(job, what="job"):
    """The numeric id of a job (or another record): an int, digits, or a record."""
    value = ref(job)
    if not isinstance(value, int):
        raise UsageError("A %s is given by id or by a record this client returned, not %r." % (what, job))
    return value


def status_filter(status):
    """One status or several (a list, or ``"-3,2"``) as the server's comma list."""
    if status is None:
        return None
    if isinstance(status, (list, tuple, set)):
        parts = list(status)
    elif isinstance(status, str):
        parts = []
        for piece in status.split(","):
            piece = piece.strip()
            if not piece:
                continue
            tokens = piece.split()
            if all(token.lstrip("-").isdigit() for token in tokens):
                parts.extend(tokens)
            else:
                parts.append(piece)
    else:
        parts = [status]
    values = list(dict.fromkeys(status_value(part) for part in parts))
    return ",".join(str(value) for value in values) if values else None


def status_value(status):
    """-3, "-3", "failed", "Waiting for resources", ... as the numeric status."""
    if status is None:
        return None
    if isinstance(status, int) and not isinstance(status, bool):
        if status not in STATUS_LABELS:
            raise UsageError("Unknown status %r." % status)
        return status
    text = str(status).strip()
    if text.lstrip("-").isdigit():
        return status_value(int(text))
    text = text.lower().replace("_", " ").replace("-", " ")
    if text in STATUS_NAMES:
        return STATUS_NAMES[text]
    raise UsageError(
        "Unknown status %r. Use one of: %s." % (status, ", ".join(sorted(STATUS_NAMES)))
    )


def parameter_text(parameters):
    """``{"threads": 8}`` becomes ``threads=8;``. A string is sent as it is."""
    if parameters is None or isinstance(parameters, str):
        return parameters
    if not isinstance(parameters, dict):
        raise UsageError("parameters is a dict or a name=value; string.")
    parts = []
    for name, value in parameters.items():
        name, value = str(name), "" if value is None else str(value)
        if not name or any(mark in name for mark in "=;") or ";" in value:
            raise UsageError("Parameter names cannot contain = or ;, and values cannot contain ;: %r." % name)
        parts.append("%s=%s;" % (name, value))
    return "".join(parts)


def input_text(inputs):
    """A list of inputs becomes ``a;b``. A string is sent as it is."""
    if inputs is None or isinstance(inputs, str):
        return inputs
    if isinstance(inputs, os.PathLike):
        return os.fspath(inputs)
    items = [os.fspath(item) if isinstance(item, os.PathLike) else str(item) for item in inputs]
    if any(";" in item for item in items):
        raise UsageError("An input in a list cannot contain ;.")
    return ";".join(items)


def sheet_text(sample_sheet):
    """A list of sample rows becomes JSON text."""
    if sample_sheet is None or isinstance(sample_sheet, str):
        return sample_sheet
    return json.dumps(sample_sheet)


def submit_body(name, protocol, inputs=None, parameters=None, workspace=None, runner=None,
                comments=None, array=None, sample_sheet=None, gpu=False):
    body = {"job_name": name, "protocol": ref(protocol)}
    optional = {
        "input_file": input_text(inputs),
        "parameter": parameter_text(parameters),
        "workspace": ref(workspace),
        "runner": ref(runner),
        "comments": comments,
        "array_setting": array,
        "sample_sheet": sheet_text(sample_sheet),
    }
    body.update({field: value for field, value in optional.items() if value is not None})
    if gpu:
        body["is_gpu_job"] = True
    return body


def edit_body(parameters=KEEP, inputs=KEEP, comments=KEEP, array=KEEP, sample_sheet=KEEP):
    """Fields left at ``KEEP`` are not sent. ``None`` or ``""`` clears a field."""
    convert = {
        "parameter": (parameters, parameter_text),
        "input_file": (inputs, input_text),
        "comments": (comments, None),
        "array_setting": (array, None),
        "sample_sheet": (sample_sheet, sheet_text),
    }
    body = {}
    for field, (value, change) in convert.items():
        if value is KEEP:
            continue
        if value is None:
            body[field] = ""
            continue
        body[field] = change(value) if change else value
    if not body:
        raise UsageError("Change at least one of parameters, inputs, comments, array, sample_sheet.")
    return body


def rerun_body(mode, from_step=None):
    if mode not in RERUN_MODES:
        raise UsageError("mode is one of %s." % ", ".join(RERUN_MODES))
    body = {"mode": mode}
    if from_step is not None:
        body["from_step"] = int(from_step)
    return body


def copy_stream(handle, write, base_url=""):
    """Copy a response body in chunks. A dropped connection is a ``BioQueueError``."""
    total = 0
    while True:
        try:
            chunk = handle.read(CHUNK)
        except (http.client.HTTPException, OSError) as exc:
            raise BioQueueError(
                "Lost the connection to %s during the download: %s" % (base_url or "the server", exc or type(exc).__name__)
            ) from None
        if not chunk:
            return total
        write(chunk)
        total += len(chunk)


def _tsv_field(value):
    text = "" if value is None else str(value)
    if any(mark in text for mark in "\t\r\n"):
        raise UsageError("A batch value cannot contain a tab or a line break: %r." % text)
    return text


# Notebook output ---------------------------------------------------------


def _frame(rows):
    try:
        import pandas
    except ImportError:
        raise ImportError("as_frame=True needs pandas. Install it with: pip install pandas") from None
    return pandas.DataFrame(rows)


def _in_notebook():
    try:
        from IPython import get_ipython
    except ImportError:
        return False
    shell = get_ipython()
    return bool(shell) and "IPKernelApp" in getattr(shell, "config", {})


def _summary_line(jobs, elapsed):
    counts = {}
    for job in jobs:
        label = STATUS_LABELS.get(job.get("status"), str(job.get("status")))
        counts[label] = counts.get(label, 0) + 1
    minutes, seconds = divmod(int(elapsed), 60)
    parts = ", ".join("%d %s" % (count, label) for label, count in sorted(counts.items()))
    return "%d job%s: %s (%dm%02ds)" % (len(jobs), "" if len(jobs) == 1 else "s", parts, minutes, seconds)


class _Progress:
    """One live line in a notebook, or a line per status change elsewhere."""

    def __init__(self, enabled, clock=time.monotonic):
        self.enabled = enabled
        self.clock = clock
        self.started = clock()
        self.handle = None
        if enabled and _in_notebook():
            from IPython.display import display

            self.handle = display("Checking jobs...", display_id=True)

    def __call__(self, job, jobs):
        if not self.enabled:
            return
        if self.handle is not None:
            self.handle.update(_summary_line(jobs, self.clock() - self.started))
        elif job is not None:
            label = STATUS_LABELS.get(job.get("status"), job.get("status"))
            sys.stderr.write("job %s %s: %s\n" % (job.get("id"), job.get("job_name") or "", label))


# The client --------------------------------------------------------------


class BioQueueClient:
    """Methods for the BioQueue agent API. See the module docstring."""

    def __init__(self, url=None, token=None, *, timeout=60.0, retries=3, transport=None):
        if transport is None:
            transport = Transport(
                url or os.environ.get("BIOQUEUE_URL") or DEFAULT_URL,
                token if token is not None else read_token(),
                timeout=timeout,
                retries=retries,
            )
        self.transport = transport
        self.last_response = None

    def __repr__(self):
        return "<BioQueueClient %s>" % self.transport.base_url

    @property
    def url(self):
        return self.transport.base_url

    # Raw access

    def request(self, method, path, query=None, body=None, key=None):
        """Any API call. ``path`` is relative to /api/v1/, such as ``"jobs/12/"``."""
        response = self.transport.call(method.upper(), path, query=query, body=body, key=key)
        self.last_response = response
        return response.data

    def _get(self, path, query=None):
        return self.request("GET", path, query)

    def _post(self, path, body, key):
        data = self.request("POST", path, body=body, key=key)
        if self.last_response.replayed_earlier_call:
            warnings.warn(
                "An earlier call with key %r already did this; returned its stored response."
                % self.last_response.key,
                stacklevel=3,
            )
        return data

    def _list(self, path, query, list_key, limit=None):
        merged = collect_pages(self, path, query, list_key, limit=limit)
        return merged[list_key]

    def get(self, path, query=None):
        """GET ``path`` under /api/v1/. Used by the paging helpers."""
        return self._get(path, query)

    # Reading

    def info(self):
        """The server's endpoint list. Also checks the key."""
        return self._get("")

    def jobs(self, *, status=None, workspace=None, protocol=None, search=None, job_name=None,
             scope=None, limit=None, as_frame=False):
        """Jobs matching the filters, every page unless ``limit`` stops earlier.

        ``scope`` is ``"own"`` (default), ``"shared"``, or ``"all"``.
        """
        query = self._filters(status, workspace, protocol, search, job_name, scope)
        query["page_size"] = PAGE_SIZE if limit is None else max(1, min(PAGE_SIZE, limit))
        rows = self._list("jobs/", query, "jobs", limit)
        return _frame(rows) if as_frame else rows

    def job(self, job):
        return self._get("jobs/%d/" % job_id(job))["job"]

    def summary(self, *, status=None, workspace=None, protocol=None, search=None, job_name=None,
                scope=None, as_frame=False):
        """``{"total": n, "groups": [...]}`` by status and runner, or the groups as a frame."""
        payload = self._get("jobs/summary/", self._filters(status, workspace, protocol, search, job_name, scope))
        return _frame(payload.get("groups") or []) if as_frame else payload

    def check_file(self, name, *, status=None, workspace=None, protocol=None, search=None,
                   job_name=None, scope=None, as_frame=False):
        """For each matching job: ``exists`` and ``size`` of one relative result path."""
        query = self._filters(status, workspace, protocol, search, job_name, scope)
        query.update(name=name, page_size=PAGE_SIZE)
        rows = self._list("jobs/files/", query, "jobs")
        return _frame(rows) if as_frame else rows

    def logs(self, job, stderr=False):
        """The job's stdout (or stderr) as text. A long log is its last part."""
        payload = self._get("jobs/%d/logs/" % job_id(job), {"kind": "stderr" if stderr else "stdout"})
        if payload.get("unavailable"):
            warnings.warn(payload["unavailable"], stacklevel=2)
        if payload.get("truncated"):
            warnings.warn("The log is long; this is its last part.", stacklevel=2)
        return payload.get("text") or ""

    def files(self, job, *, search=None, sort=None, order=None, as_frame=False):
        """Every file in the job's result folder: ``name``, ``size``, ``created``, ..."""
        query = {"q": search, "sort": sort, "order": order, "limit": FILE_PAGE}
        rows = self._list("jobs/%d/files/" % job_id(job), query, "items")
        return _frame(rows) if as_frame else rows

    def open(self, job, name):
        """A binary stream of one result file. Close it, or use it in ``with``."""
        response = self.transport.call(
            "GET", "jobs/%d/files/download/" % job_id(job), query={"name": name}, stream=True
        )
        return response.data

    def read_bytes(self, job, name):
        buffer = io.BytesIO()
        with self.open(job, name) as handle:
            copy_stream(handle, buffer.write, self.url)
        return buffer.getvalue()

    def read_text(self, job, name, encoding="utf-8"):
        return self.read_bytes(job, name).decode(encoding)

    def read_csv(self, job, name, **kwargs):
        """A result table as a DataFrame. Keyword arguments go to ``pandas.read_csv``."""
        try:
            import pandas
        except ImportError:
            raise ImportError("read_csv needs pandas. Install it with: pip install pandas") from None
        return pandas.read_csv(io.BytesIO(self.read_bytes(job, name)), **kwargs)

    def download(self, job, name, path=None, overwrite=False):
        """Save one result file and return its path.

        ``path`` defaults to the file's own name in the current folder. A
        folder, or a path ending in ``/``, keeps the file's name inside it and
        is created when missing. ``path`` can also be a binary file object to
        write into. An existing file is kept unless ``overwrite`` is true.
        """
        if path is not None and hasattr(path, "write"):
            with self.open(job, name) as handle:
                copy_stream(handle, path.write, self.url)
            return path
        own_name = os.path.basename(name.rstrip("/")) or "download"
        target = own_name if path is None else os.fspath(path)
        if target.endswith(("/", os.sep)) or os.path.isdir(target):
            os.makedirs(target, exist_ok=True)
            target = os.path.join(target, own_name)
        if os.path.isdir(target):
            raise IsADirectoryError("%s is a folder. Give a file path." % target)
        if os.path.exists(target) and not overwrite:
            raise TargetExists(target)
        partial = target + ".part"
        with self.open(job, name) as handle:
            try:
                with open(partial, "wb") as sink:
                    copy_stream(handle, sink.write, self.url)
                os.replace(partial, target)
            except BaseException:
                if os.path.exists(partial):
                    os.remove(partial)
                raise
        return os.path.abspath(target)

    def dag(self, job, up=1, down=1, max_nodes=None):
        """``root``, ``nodes`` and ``edges`` around a job, ``up``/``down`` levels deep."""
        query = {"up": up, "down": down, "max_nodes": max_nodes}
        return self._get("jobs/%d/dag/" % job_id(job), query)

    def protocols(self, as_frame=False):
        payload = self._get("protocols/")
        if payload.get("has_more"):
            warnings.warn("The protocol list is capped; ask for one by id with protocol(id).", stacklevel=2)
        rows = payload.get("protocols") or []
        return _frame(rows) if as_frame else rows

    def protocol(self, protocol_id):
        """A protocol's JSON document, ready to edit and import under a new name."""
        return self._get("protocols/%d/" % job_id(protocol_id, "protocol"))

    def workspaces(self, as_frame=False):
        rows = self._get("workspaces/").get("workspaces") or []
        return _frame(rows) if as_frame else rows

    def runners(self, as_frame=False):
        rows = self._get("runners/").get("runners") or []
        return _frame(rows) if as_frame else rows

    def environments(self, search=None, as_frame=False):
        """Environments a step's ``env`` can name. ``used_by_name`` marks the row a name uses."""
        rows = self._get("environments/", {"q": search}).get("environments") or []
        return _frame(rows) if as_frame else rows

    # Changing

    def submit(self, name, protocol, inputs=None, parameters=None, *, workspace=None, runner=None,
               comments=None, array=None, sample_sheet=None, gpu=False, key=None):
        """Create a job and return its record. It waits for a worker to claim it.

        ``inputs`` is a list (or a ``;``-separated string). ``parameters`` is a
        dict (or a ``name=value;`` string). ``sample_sheet`` is a list of row
        dicts for a template protocol.
        """
        body = submit_body(name, protocol, inputs, parameters, workspace, runner, comments, array, sample_sheet, gpu)
        return self._post("jobs/", body, key)["job"]

    def submit_batch(self, rows, *, workspace=None, runner=None, compact=False, key=None):
        """Create many jobs in one request. Returns ``created``, ``errors``, and ``jobs``.

        ``rows`` is TSV text, or a list of dicts with ``name``, ``protocol``,
        and optional ``inputs``, ``parameters``, ``array``, ``gpu``. A protocol
        name is looked up once. Rows that failed are in ``errors`` and the
        others are already queued, so do not send them again.
        """
        tsv = rows if isinstance(rows, str) else self._batch_tsv(rows)
        body = {"tsv": tsv, "compact": bool(compact)}
        if workspace is not None:
            body["workspace"] = ref(workspace)
        if runner is not None:
            body["runner"] = ref(runner)
        result = self._post("jobs/batch/", body, key)
        if result.get("errors") and result.get("jobs"):
            warnings.warn(
                "%d row(s) failed; the other rows are already queued. See errors." % len(result["errors"]),
                stacklevel=2,
            )
        return result

    def edit(self, job, *, parameters=KEEP, inputs=KEEP, comments=KEEP, array=KEEP, sample_sheet=KEEP, key=None):
        """Replace fields of a job no worker holds. Returns ``job`` and ``changed``.

        Each given value replaces the whole field; ``None`` clears it. An edit
        does not run the job again.
        """
        body = edit_body(parameters, inputs, comments, array, sample_sheet)
        return self._post("jobs/%d/edit/" % job_id(job), body, key)

    def rerun(self, job, mode="resume", from_step=None, *, confirm_delete=False, key=None):
        """Queue a finished, failed, or interrupted job again. Returns ``job``, ``mode``, ``resume``.

        ``"resume"`` continues from the step that stopped (or ``from_step``,
        0-based). ``"insitu"`` starts over and keeps the result folder.
        ``"clean"`` deletes the result folder first and needs
        ``confirm_delete=True``.
        """
        if mode == "clean" and not confirm_delete:
            raise UsageError(
                "mode='clean' deletes the job's result folder for good, and later jobs that read it "
                "through {{History:...}} lose their inputs. Pass confirm_delete=True to go ahead."
            )
        return self._post("jobs/%d/rerun/" % job_id(job), rerun_body(mode, from_step), key)

    def rename(self, job, new_name, dry_run=False, *, key=None):
        """Rename a job and its matching result files. Compare ``rename_count`` with ``planned_count``."""
        body = {"new_name": new_name, "dry_run": bool(dry_run)}
        result = self._post("jobs/%d/rename/" % job_id(job), body, key)
        if not dry_run and result.get("rename_count") != result.get("planned_count"):
            warnings.warn(
                "Renamed %s of %s planned files." % (result.get("rename_count"), result.get("planned_count")),
                stacklevel=2,
            )
        return result

    def set_runner(self, job, runner, *, key=None):
        """Assign a runner by id, name, or record. ``None`` removes it."""
        return self._post("jobs/%d/runner/" % job_id(job), {"runner": ref(runner)}, key)["job"]

    def set_workspace(self, job, workspace, *, key=None):
        """Move a job to a workspace by id, name, or record. ``None`` removes it."""
        return self._post("jobs/%d/workspace/" % job_id(job), {"workspace": ref(workspace)}, key)["job"]

    def import_protocol(self, document, *, key=None):
        """Create a protocol from a dict or a JSON file path.

        Returns ``protocol``, ``missing_references``, and ``unchanged_environments``.
        """
        if not isinstance(document, dict):
            with open(os.fspath(document), encoding="utf-8") as handle:
                document = json.load(handle)
        return self._post("protocols/import/", document, key)

    def create_workspace(self, name, description=None, *, key=None):
        body = {"name": name}
        if description is not None:
            body["description"] = description
        return self._post("workspaces/", body, key)["workspace"]

    # Waiting

    def wait(self, jobs, *, interval=5.0, timeout=None, progress=True, raise_on_failure=False):
        """Poll until each job finishes, fails, or is interrupted; return the final records.

        ``jobs`` is one job or a list; one job returns one record. In a
        notebook a single line shows the counts. Interrupting the kernel stops
        waiting, not the jobs. ``timeout`` (seconds) raises ``WaitTimeout``.
        ``raise_on_failure`` raises ``BioQueueError`` when a job did not finish.
        """
        single = isinstance(jobs, (int, str, dict))
        ids = [job_id(jobs)] if single else [job_id(job) for job in jobs]
        if not ids:
            return []
        report = _Progress(progress)
        latest, timed_out = wait_for_jobs(self, ids, interval=interval, timeout=timeout, notify=report)
        if timed_out:
            raise WaitTimeout("Gave up waiting after %s seconds; the jobs keep running." % timeout, latest)
        if raise_on_failure:
            failed = [job for job in latest if job.get("status") != FINISHED]
            if failed:
                names = ", ".join("%s (%s)" % (job.get("id"), job.get("status_label")) for job in failed)
                raise BioQueueError("Not finished: %s." % names, body={"jobs": failed})
        return latest[0] if single else latest

    # Helpers

    def _filters(self, status, workspace, protocol, search, job_name, scope):
        """List filters. The server filters by numeric ids, so names are looked up first."""
        return {
            "status": status_filter(status),
            "workspace": self._id_for("workspace", workspace),
            "protocol": self._id_for("protocol", protocol),
            "q": search,
            "job_name": job_name,
            "scope": scope,
        }

    def _id_for(self, kind, value, cache=None):
        """The id of a workspace or protocol given by id, record, or exact unique name."""
        value = ref(value)
        if value is None or isinstance(value, int):
            return value
        cache = {} if cache is None else cache
        if kind not in cache:
            rows = self.workspaces() if kind == "workspace" else self.protocols()
            names = {}
            for row in rows:
                names.setdefault(row.get("name"), []).append(row["id"])
            cache[kind] = names
        matches = cache[kind].get(value) or []
        if len(matches) == 1:
            return matches[0]
        raise UsageError(
            "%s %r %s. Use its id." % (
                kind.capitalize(), value, "matches several" if matches else "was not found",
            )
        )

    def _batch_tsv(self, rows):
        cache = {}
        lines = []
        for number, row in enumerate(rows, 1):
            if not isinstance(row, dict):
                raise UsageError("Batch row %d is not a dict." % number)
            unknown = set(row) - {"name", "protocol", "inputs", "parameters", "array", "gpu"}
            if unknown:
                raise UsageError("Batch row %d has unknown keys: %s." % (number, ", ".join(sorted(unknown))))
            if not row.get("name") or row.get("protocol") in (None, ""):
                raise UsageError("Batch row %d needs name and protocol." % number)
            try:
                protocol = self._id_for("protocol", row["protocol"], cache)
            except UsageError as exc:
                raise UsageError("Batch row %d: %s" % (number, exc)) from None
            fields = [
                protocol,
                row["name"],
                input_text(row.get("inputs")) or "",
                parameter_text(row.get("parameters")) or "",
                row.get("array") or "",
                "1" if row.get("gpu") else "",
            ]
            while len(fields) > 4 and fields[-1] == "":
                fields.pop()
            lines.append("\t".join(_tsv_field(value) for value in fields))
        if not lines:
            raise UsageError("The batch has no rows.")
        return "\n".join(lines) + "\n"


def connect(url=None, token=None, *, check=True, timeout=60.0, retries=3):
    """A client for the BioQueue at ``url`` (default: $BIOQUEUE_URL, else localhost).

    The key comes from ``token``, BIOQUEUE_TOKEN, or BIOQUEUE_TOKEN_FILE. In a
    notebook or terminal without one, it asks with a hidden prompt; the key is
    not stored in the notebook. ``check`` makes one request so a wrong
    address or key fails here.
    """
    if token is None:
        token = read_token()
    if not token and (_in_notebook() or sys.stdin.isatty()):
        token = getpass.getpass("BioQueue API key (from the Account page): ").strip()
    if not token:
        raise BioQueueError("No API token. " + TOKEN_HELP)
    client = BioQueueClient(url, token, timeout=timeout, retries=retries)
    if check:
        client.info()
    return client
