"""``bioqueue api``: call a running BioQueue's agent API from a shell.

    export BIOQUEUE_URL=http://127.0.0.1:8000
    export BIOQUEUE_TOKEN=...          # the key on the Account page
    bioqueue api jobs --status -3 --all
    bioqueue api submit --name rep1 --protocol trim-reads --input reads.fq.gz
    bioqueue api wait 41 42 43
    bioqueue api logs 41 --stderr

Results print to stdout as JSON (``logs`` prints the log text). Errors print
to stderr. Exit status: 0 success, 1 request or connection failure, 2 usage
error, 3 partial result (a batch with failed rows, or a waited job that did
not finish), 4 ``wait`` timed out.

Every POST carries an ``Idempotency-Key``. Without ``--key`` the client makes
one for this call and reuses it when it retries a dropped connection, so a
retry never creates a second job. Pass ``--key`` with a stable name (such as
``liver-rep1``) to make a repeated command replay the first response.

The requests are built by ``BioQueue.client``, the Python library for the
same API. Both use only the standard library and do not load Django.
"""

import argparse
import json
import os
import sys

from BioQueue.client import (
    DEFAULT_URL,
    FINISHED,
    STATUS_LABELS,
    BioQueueClient,
    BioQueueError,
    TargetExists,
    Transport,
    UsageError,
    collect_pages,
    edit_body,
    read_token,
    ref,
    rerun_body,
    submit_body,
    wait_for_jobs,
)

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_USAGE = 2
EXIT_PARTIAL = 3
EXIT_TIMEOUT = 4


# Command-line arguments ---------------------------------------------------


def _text(value):
    """``@path`` reads a file, ``-`` reads stdin, anything else is literal."""
    if value is None:
        return None
    if value == "-":
        return sys.stdin.read()
    if value.startswith("@"):
        path = os.path.expanduser(value[1:])
        try:
            with open(path, encoding="utf-8") as handle:
                return handle.read()
        except OSError as exc:
            raise UsageError("Cannot read %s: %s" % (path, exc.strerror or exc)) from None
    return value


def _json_arg(value, label):
    text = _text(value)
    if text is None:
        return None
    try:
        return json.loads(text)
    except ValueError as exc:
        raise UsageError("%s is not valid JSON: %s" % (label, exc)) from None


def _pairs(values):
    query = {}
    for item in values or []:
        name, sep, value = item.partition("=")
        if not sep or not name:
            raise UsageError("Query values look like name=value, not %r." % item)
        query[name] = value
    return query


def _filters(client, args):
    """The server filters by numeric ids, so workspace and protocol names are looked up."""
    return BioQueueClient(transport=client)._filters(
        args.status, args.workspace, args.protocol, args.search, args.job_name, args.scope
    )


def _print_json(payload, out):
    json.dump(payload, out, indent=2, ensure_ascii=False)
    out.write("\n")


def _note(text):
    sys.stderr.write(text + "\n")


def _pages(client, args, path, query, list_key):
    if getattr(args, "all", False):
        return collect_pages(client, path, query, list_key)
    return client.get(path, query)


def cmd_info(client, args, out):
    _print_json(client.get(""), out)


def cmd_get(client, args, out):
    query = _pairs(args.query)
    if args.all:
        _show(collect_pages(client, args.path, query), out)
    else:
        _show(client.get(args.path, query), out)


def cmd_post(client, args, out):
    body = _json_arg(args.data, "--data") if args.data is not None else {}
    return _posted(client.call("POST", args.path, body=body, key=args.key), out)


def cmd_jobs(client, args, out):
    query = _filters(client, args)
    query["page"] = args.page
    query["page_size"] = args.page_size or (100 if args.all else None)
    _print_json(_pages(client, args, "jobs/", query, "jobs"), out)


def cmd_job(client, args, out):
    _print_json(client.get("jobs/%d/" % args.id), out)


def cmd_summary(client, args, out):
    _print_json(client.get("jobs/summary/", _filters(client, args)), out)


def cmd_check_file(client, args, out):
    query = _filters(client, args)
    query.update(name=args.name, page=args.page, page_size=args.page_size or (100 if args.all else None))
    _print_json(_pages(client, args, "jobs/files/", query, "jobs"), out)


def cmd_submit(client, args, out):
    body = submit_body(
        args.name,
        args.protocol,
        inputs=args.input,
        parameters=args.parameter,
        workspace=args.workspace,
        runner=args.runner,
        comments=args.comments,
        array=args.array,
        sample_sheet=_text(args.sample_sheet),
        gpu=args.gpu,
    )
    return _posted(client.call("POST", "jobs/", body=body, key=args.key), out)


def cmd_batch(client, args, out):
    tsv = _text("-" if args.file == "-" else "@" + args.file)
    body = {"tsv": tsv, "compact": bool(args.compact)}
    if args.workspace is not None:
        body["workspace"] = ref(args.workspace)
    if args.runner is not None:
        body["runner"] = ref(args.runner)
    response = client.call("POST", "jobs/batch/", body=body, key=args.key)
    code = _posted(response, out)
    if response.status == 207:
        _note("Some rows failed; the rows in jobs are already queued. Do not resubmit them.")
        return EXIT_PARTIAL
    return code


def cmd_edit(client, args, out):
    given = {
        "parameters": args.parameter,
        "inputs": args.input,
        "comments": args.comments,
        "array": args.array,
        "sample_sheet": _text(args.sample_sheet),
    }
    given = {name: value for name, value in given.items() if value is not None}
    if not given:
        raise UsageError("Give at least one of --parameter, --input, --comments, --array, --sample-sheet.")
    return _posted(client.call("POST", "jobs/%d/edit/" % args.id, body=edit_body(**given), key=args.key), out)


def cmd_rerun(client, args, out):
    if args.mode == "clean" and not args.yes:
        raise UsageError(
            "--mode clean deletes the job's result folder for good, and later jobs that read it "
            "through {{History:...}} lose their inputs. Add --yes to confirm."
        )
    body = rerun_body(args.mode, args.from_step)
    return _posted(client.call("POST", "jobs/%d/rerun/" % args.id, body=body, key=args.key), out)


def cmd_rename(client, args, out):
    body = {"new_name": args.new_name, "dry_run": bool(args.dry_run)}
    response = client.call("POST", "jobs/%d/rename/" % args.id, body=body, key=args.key)
    code = _posted(response, out)
    data = response.data if isinstance(response.data, dict) else {}
    if not args.dry_run and data.get("rename_count") != data.get("planned_count"):
        _note("Renamed %s of %s planned files." % (data.get("rename_count"), data.get("planned_count")))
        return EXIT_PARTIAL
    return code


def _assignment(field):
    def command(client, args, out):
        if args.clear == (args.value is not None):
            raise UsageError("Give a %s id or name, or --clear, but not both." % field)
        value = None if args.clear else ref(args.value)
        response = client.call("POST", "jobs/%d/%s/" % (args.id, field), body={field: value}, key=args.key)
        return _posted(response, out)

    return command


def cmd_logs(client, args, out):
    payload = client.get("jobs/%d/logs/" % args.id, {"kind": "stderr" if args.stderr else "stdout"})
    if args.json:
        _print_json(payload, out)
        return EXIT_OK
    if payload.get("unavailable"):
        _note(payload["unavailable"])
    if payload.get("truncated"):
        _note("Showing the end of a long log.")
    text = payload.get("text") or ""
    out.write(text if text.endswith("\n") or not text else text + "\n")
    return EXIT_OK


def cmd_files(client, args, out):
    query = {"q": args.search, "sort": args.sort, "order": args.order, "limit": 1000 if args.all else args.limit}
    _print_json(_pages(client, args, "jobs/%d/files/" % args.id, query, "items"), out)


def cmd_download(client, args, out):
    bioq = BioQueueClient(transport=client)
    if args.output == "-":
        sink = getattr(sys.stdout, "buffer", sys.stdout)
        bioq.download(args.id, args.name, sink)
        sink.flush()
        return EXIT_OK
    try:
        saved = bioq.download(args.id, args.name, args.output, overwrite=args.force)
    except TargetExists as exc:
        raise UsageError("%s already exists. Pass --force to overwrite or -o to choose a path." % exc.path) from None
    except IsADirectoryError as exc:
        raise UsageError(str(exc)) from None
    _print_json({"saved": saved, "size": os.path.getsize(saved)}, out)
    return EXIT_OK


def cmd_dag(client, args, out):
    query = {"up": args.up, "down": args.down, "max_nodes": args.max_nodes}
    _print_json(client.get("jobs/%d/dag/" % args.id, query), out)


def cmd_protocols(client, args, out):
    payload = client.get("protocols/")
    if isinstance(payload, dict) and payload.get("has_more"):
        _note("The list is capped. Ask for a protocol by id with: bioqueue api protocol <id>")
    _print_json(payload, out)


def cmd_protocol(client, args, out):
    _print_json(client.get("protocols/%d/" % args.id), out)


def cmd_import(client, args, out):
    document = _json_arg("-" if args.file == "-" else "@" + args.file, args.file)
    return _posted(client.call("POST", "protocols/import/", body=document, key=args.key), out)


def cmd_workspaces(client, args, out):
    _print_json(client.get("workspaces/"), out)


def cmd_create_workspace(client, args, out):
    body = {"name": args.name}
    if args.description is not None:
        body["description"] = args.description
    return _posted(client.call("POST", "workspaces/", body=body, key=args.key), out)


def cmd_runners(client, args, out):
    _print_json(client.get("runners/"), out)


def cmd_environments(client, args, out):
    _print_json(client.get("environments/", {"q": args.search}), out)


def cmd_wait(client, args, out):
    def notify(job, _jobs):
        if job is None:
            return
        status = job.get("status")
        _note("job %s %s: %s" % (job.get("id"), job.get("job_name") or "", STATUS_LABELS.get(status, status)))

    jobs, timed_out = wait_for_jobs(
        client,
        args.ids,
        interval=args.interval,
        timeout=args.timeout,
        notify=None if args.quiet else notify,
    )
    _print_json({"jobs": jobs, "timed_out": timed_out}, out)
    if timed_out:
        return EXIT_TIMEOUT
    if any(job.get("status") != FINISHED for job in jobs):
        return EXIT_PARTIAL
    return EXIT_OK


def _show(payload, out):
    if isinstance(payload, (dict, list)):
        _print_json(payload, out)
    else:
        out.write(payload if payload.endswith("\n") else payload + "\n")


def _posted(response, out):
    _show(response.data, out)
    if response.replayed_earlier_call:
        _note("An earlier call with key %s already did this; this is its stored response." % response.key)
    return EXIT_OK


def _add_filters(parser):
    parser.add_argument(
        "--status", help="failed, finished, running, waiting, interrupted, or a number; several with commas"
    )
    parser.add_argument("--workspace", help="Workspace id or exact name")
    parser.add_argument("--protocol", help="Protocol id or exact name")
    parser.add_argument("--search", "-q", help="Text search, as in the job monitor")
    parser.add_argument("--job-name", help="Job name filter")
    parser.add_argument("--scope", choices=("own", "shared", "all"), help="own (default), shared, or all")


def _add_key(parser):
    parser.add_argument(
        "--key",
        help="Idempotency-Key. Reuse one to replay the first response instead of acting twice",
    )


def build_parser():
    parser = argparse.ArgumentParser(
        prog="bioqueue api",
        description="Call a running BioQueue's agent API. Reads BIOQUEUE_URL and BIOQUEUE_TOKEN.",
        epilog=(
            "Exit status: 0 ok, 1 request failed, 2 usage error, 3 partial (batch rows or "
            "waited jobs failed), 4 wait timed out. @file reads a value from a file; - reads stdin."
        ),
    )
    parser.add_argument("--url", help="Server address (default: $BIOQUEUE_URL or %s)" % DEFAULT_URL)
    parser.add_argument("--timeout", type=float, default=60.0, help="Seconds per request (default: 60)")
    parser.add_argument("--retries", type=int, default=3, help="Retries for dropped connections (default: 3)")
    sub = parser.add_subparsers(dest="command", metavar="COMMAND")
    sub.required = True

    def add(name, func, help_text):
        command = sub.add_parser(name, help=help_text, description=help_text)
        command.set_defaults(func=func)
        return command

    add("info", cmd_info, "Show the server's endpoint list")

    command = add("get", cmd_get, "GET any API path, such as jobs/12/")
    command.add_argument("path")
    command.add_argument("-Q", "--query", action="append", metavar="NAME=VALUE", help="Query value; repeat")
    command.add_argument("--all", action="store_true", help="Follow pagination and merge the pages")

    command = add("post", cmd_post, "POST JSON to any API path")
    command.add_argument("path")
    command.add_argument("-d", "--data", help="JSON body, @file, or - for stdin (default: {})")
    _add_key(command)

    command = add("jobs", cmd_jobs, "List jobs")
    _add_filters(command)
    command.add_argument("--page", type=int)
    command.add_argument("--page-size", type=int, help="Rows per page, at most 100")
    command.add_argument("--all", action="store_true", help="Fetch every page")

    command = add("job", cmd_job, "Show one job")
    command.add_argument("id", type=int)

    command = add("summary", cmd_summary, "Count matching jobs by status and runner")
    _add_filters(command)

    command = add("check-file", cmd_check_file, "Check whether each matching job has a result file")
    command.add_argument("name", help="Relative path inside the result folder, such as reports/scores.csv")
    _add_filters(command)
    command.add_argument("--page", type=int)
    command.add_argument("--page-size", type=int)
    command.add_argument("--all", action="store_true", help="Fetch every page")

    command = add("submit", cmd_submit, "Create a job")
    command.add_argument("--name", required=True, help="Job name (at most 100 characters)")
    command.add_argument("--protocol", required=True, help="Protocol id or unique name")
    command.add_argument("--input", help="Input files, separated by ;")
    command.add_argument("--parameter", help="name=value; repeated")
    command.add_argument("--workspace", help="Workspace id or unique name")
    command.add_argument("--runner", help="Runner id or unique name")
    command.add_argument("--comments")
    command.add_argument("--array", help="Array setting")
    command.add_argument("--sample-sheet", help="Sample sheet JSON text, @file, or -")
    command.add_argument("--gpu", action="store_true", help="Mark as a GPU job")
    _add_key(command)

    command = add("batch", cmd_batch, "Create jobs from a TSV file (no header)")
    command.add_argument("file", help="TSV path, or - for stdin")
    command.add_argument("--workspace", help="Workspace id or unique name for every row")
    command.add_argument("--runner", help="Runner id or unique name for every row")
    command.add_argument("--compact", action="store_true", help="Return only id, name, workspace, and runner")
    _add_key(command)

    command = add("edit", cmd_edit, "Change a job's parameters or inputs. Each value replaces the whole field")
    command.add_argument("id", type=int)
    command.add_argument("--parameter", help='name=value; repeated. "" clears')
    command.add_argument("--input", help='Input files, separated by ;. "" clears')
    command.add_argument("--comments")
    command.add_argument("--array", help="Array setting")
    command.add_argument("--sample-sheet", help="Sample sheet JSON text, @file, or -")
    _add_key(command)

    command = add("rerun", cmd_rerun, "Run a finished, failed, or interrupted job again")
    command.add_argument("id", type=int)
    command.add_argument("--mode", required=True, choices=("resume", "insitu", "clean"))
    command.add_argument("--from-step", type=int, help="0-based step to resume from")
    command.add_argument("--yes", action="store_true", help="Confirm --mode clean, which deletes results")
    _add_key(command)

    command = add("rename", cmd_rename, "Rename a job and its matching result files")
    command.add_argument("id", type=int)
    command.add_argument("new_name")
    command.add_argument("--dry-run", action="store_true", help="Count what would change")
    _add_key(command)

    for field in ("runner", "workspace"):
        command = add("set-" + field, _assignment(field), "Assign a job's %s" % field)
        command.add_argument("id", type=int)
        command.add_argument("value", nargs="?", help="%s id or unique name" % field.capitalize())
        command.add_argument("--clear", action="store_true", help="Remove the %s" % field)
        _add_key(command)

    command = add("logs", cmd_logs, "Print a job's stdout (or --stderr)")
    command.add_argument("id", type=int)
    command.add_argument("--stderr", action="store_true")
    command.add_argument("--json", action="store_true", help="Print the API response instead of the text")

    command = add("files", cmd_files, "List a job's result files")
    command.add_argument("id", type=int)
    command.add_argument("--search", "-q")
    command.add_argument("--sort", choices=("name", "size", "created"))
    command.add_argument("--order", choices=("asc", "desc"))
    command.add_argument("--limit", type=int)
    command.add_argument("--all", action="store_true", help="Fetch every file")

    command = add("download", cmd_download, "Download one result file")
    command.add_argument("id", type=int)
    command.add_argument("name", help="Relative name from the files list")
    command.add_argument("-o", "--output", help="Save path, or - for stdout (default: the file's name)")
    command.add_argument("--force", action="store_true", help="Overwrite an existing file")

    command = add("dag", cmd_dag, "Show the jobs a job depends on and the jobs built from it")
    command.add_argument("id", type=int)
    command.add_argument("--up", type=int, help="Levels upstream (default: 1)")
    command.add_argument("--down", type=int, help="Levels downstream (default: 1)")
    command.add_argument("--max-nodes", type=int)

    add("protocols", cmd_protocols, "List protocols")

    command = add("protocol", cmd_protocol, "Show a protocol document")
    command.add_argument("id", type=int)

    command = add("import", cmd_import, "Create a protocol from a JSON document")
    command.add_argument("file", help="JSON path, or - for stdin")
    _add_key(command)

    add("workspaces", cmd_workspaces, "List workspaces")

    command = add("create-workspace", cmd_create_workspace, "Create a workspace")
    command.add_argument("name")
    command.add_argument("--description")
    _add_key(command)

    add("runners", cmd_runners, "List runners")

    command = add("environments", cmd_environments, "List environments a protocol step's env can name")
    command.add_argument("--search", "-q", help="Text in the name, type, value, or recipe")

    command = add("wait", cmd_wait, "Poll jobs until each finishes, fails, or is interrupted")
    command.add_argument("ids", type=int, nargs="+", metavar="ID")
    command.add_argument("--interval", type=float, default=5.0, help="Seconds between polls (default: 5)")
    command.add_argument("--timeout", type=float, help="Give up after this many seconds")
    command.add_argument("--quiet", action="store_true", help="Do not report status changes on stderr")
    return parser


def main(argv=None, out=None, client=None):
    out = out or sys.stdout
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if client is None:
            client = Transport(
                args.url or os.environ.get("BIOQUEUE_URL") or DEFAULT_URL,
                read_token(),
                timeout=args.timeout,
                retries=args.retries,
            )
        code = args.func(client, args, out)
    except UsageError as exc:
        parser.error(str(exc))
    except BioQueueError as exc:
        report = {"error": str(exc)}
        if exc.status:
            report["status"] = exc.status
        if exc.key:
            report["idempotency_key"] = exc.key
        if isinstance(exc.body, dict):
            report.update({k: v for k, v in exc.body.items() if k != "error"})
        _print_json(report, sys.stderr)
        if exc.key and (exc.status in (0, 502, 503, 504) or (exc.status == 409 and "in progress" in str(exc))):
            _note("The request may still have run. Retry with --key %s to get its result." % exc.key)
        return EXIT_FAILED
    except KeyboardInterrupt:
        return 130
    return EXIT_OK if code is None else code


if __name__ == "__main__":
    raise SystemExit(main())
