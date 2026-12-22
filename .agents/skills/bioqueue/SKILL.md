---
name: bioqueue
description: >-
  Use the BioQueue HTTP API to manage workspaces, import protocols, submit
  jobs or batches to a runner, edit job parameters and inputs, rerun or
  resume jobs, rename and reassign jobs, monitor progress,
  check files across runs, read logs, download results, and chain analyses.
---

# Use BioQueue

Drive a running BioQueue through `GET` and `POST /api/v1/`. A session cookie is rejected. Full field lists are in [reference.md](reference.md).

## Connect

1. Base URL: `BIOQUEUE_URL`, or `http://127.0.0.1:8000`.
2. Token: `BIOQUEUE_TOKEN`. Send `Authorization: Bearer $BIOQUEUE_TOKEN`.
3. If the variable is missing or the response is 401, ask the user to set `BIOQUEUE_TOKEN` locally using the key on **Account** (`/ui/account/`). Keep the key out of chat. Rotate it only if requested.
4. Check `GET /api/v1/` for supported endpoints. Older servers can lack the management endpoints or batch runner option. Verify the batch description before relying on runner selection.

Pass the token with an environment variable in the header. Do not write it into the repo, a job comment, or a command that gets committed.

## Choose a workspace and runner

- Look up the exact names with `GET /api/v1/workspaces/` and `GET /api/v1/runners/`. Use numeric IDs when names are ambiguous. A runner name must match exactly.
- For a requested new workspace, send `POST /api/v1/workspaces/` with `{"name":"benchmark","description":"Comparison runs"}`. Use the returned `workspace.id` for submissions. A duplicate name returns 409. Check the existing workspace before reusing it.
- When the user names a runner, set `runner` at creation and verify the resulting assignment. A worker bound to a runner can leave unassigned jobs waiting.

## Submit one job

1. `GET /api/v1/protocols/`, `/workspaces/`, and `/runners/`. Use an id or a unique name. If `has_more` is true, do not guess at protocols past the page; ask for an id.
2. If the protocol does not exist, create it with the steps in **Create a protocol**. Importing the same name again is an error.
3. `POST /api/v1/jobs/` with `job_name`, `protocol`, and the inputs. Optional: `parameter`, `input_file`, `workspace`, `comments`, `is_gpu_job`, `array_setting`, `sample_sheet`, `runner`. Unknown fields are a 400.
4. Send `Idempotency-Key` on every POST, including changes to existing jobs. Use a stable key for that logical run, such as `liver-rep1`. Retry a lost response with the **same key and the same body**. The first response is returned again, including its job id. A different body with that key is 409; choose a new key only when the request itself changed. A 409 that says the key is in progress means the first request is still running: wait, then retry the same request. An abandoned claim can be retried after two minutes.

`parameter` is `name=value;` repeated, for example `threads=8;`. `sample_sheet` is only valid on a protocol that has a template; its shape is in [reference.md](reference.md). `job_name` is at most 100 characters.

Job creation returns 201 and `{"job": {...}}`. The new job stays **Waiting** until the worker claims it.

## Create a protocol

Import creates a protocol. There is no edit endpoint, and a second import of the same name is an error. Read [reference.md](reference.md) before writing the JSON.

1. `GET /api/v1/protocols/`. When one is close, `GET /api/v1/protocols/<id>/` and start from that document.
2. Use a **step protocol** (`step`) for one ordered command list. Use a **template** (`samples`, `blocks`, `pipeline`) when the same commands run once per sample and a later command sees every sample.
3. `POST /api/v1/protocols/import/` with `Idempotency-Key`. Send the document, or `{"protocol": <document>}`.
4. On 201 the protocol exists. `missing_references` names tokens that will not become paths, because this account has no reference of that name. `unchanged_environments` names recipes that were left as already stored. To change a protocol, import a new name.

The worker runs `software`, a space, then `parameter`. Leave placeholders in `parameter`. A step with an empty `software` is dropped, so check the saved document with `GET /api/v1/protocols/<id>/`. A template rejects a missing software name. Import stores `software`, `parameter`, `step_order`, `env`, and `version_check`. On a `step` list it ignores `force_local` and `gpu_step`; a template step keeps them. `env` must name an environment that exists, or one created by the document's `environment` object. Import stores that recipe and does not run it. The `reference` object does not create reference files. `{{Script:…}}` and `{{Asset:…}}` need files already attached on the Protocols page; this API cannot upload them.

```json
{
  "name": "trim-reads",
  "description": "Trim the first input file.",
  "step": [
    {
      "software": "fastp",
      "parameter": "-i {{InputFile:1}} -o {{JobName}}.fq.gz -w {{ThreadN}}",
      "version_check": "fastp --version"
    }
  ]
}
```

A multi-line script sets `software` to `__SHELL__` and puts the script in `parameter`. The tag is not part of the script. Placeholder and template fields are in [reference.md](reference.md).

## Submit many jobs

Send `POST /api/v1/jobs/batch/` with a JSON body. The optional `workspace` and `runner` apply to every row. Group jobs by destination. For large batches use `compact: true` to receive only the job ID, name, workspace ID and runner ID per successful row.

```json
{"workspace":42,"runner":"lab-node","compact":true,"tsv":"7\trun-01\tinput-a.tsv\tthreads=4;\n7\trun-02\tinput-b.tsv\tthreads=4;"}
```

Supply tab-separated values in this order without a header.

```text
protocol_id	job_name	input_file	parameter	array_setting	is_gpu
```

`protocol_id` is numeric. The last two columns are optional.

- **201** — every row was created.
- **207** — some rows were created. Read `errors` and do not resubmit the rows already in `jobs`.
- **400** — nothing was created.
- **413** — a keyed batch response exceeded the replay limit and the batch was rolled back. Use compact responses or split into smaller batches with new keys.

## Update an existing job

Use the job ID. Writes require ownership or staff access. A locked job returns 409. A shared read grant does not allow changes.

- To change parameters or inputs, send `POST /api/v1/jobs/<id>/edit/` with only the fields to change, for example `{"parameter":"threads=8;genome=hg38;"}`. The value replaces the whole field, so start from the current `parameter` in `GET /api/v1/jobs/<id>/` and change the one entry. You can also send `input_file`, `comments`, `array_setting`, and `sample_sheet`. `changed` lists the fields whose value changed. A running job or one waiting for resources returns 409. An edit does not run the job again, and a finished job keeps the results of its earlier settings.
- To run a finished, failed, or interrupted job again, send `POST /api/v1/jobs/<id>/rerun/` with a `mode`:
  - `{"mode":"resume"}` continues a failed or interrupted job from the step where it stopped. `{"mode":"resume","from_step":2}` restarts from an earlier step (0-based). A later step than the current one is lowered to the current step. Check `resume` in the response.
  - `{"mode":"insitu"}` starts at the first step and keeps the result folder.
  - `{"mode":"clean"}` deletes the result folder and then starts at the first step. The deleted files cannot be recovered, and later jobs that read them through `{{History:...}}` lose their inputs. Use it only with the user's authorization.
  A job that is running, waiting for resources, or already waiting returns 409. So does an array whose task is still running.
- To rename, preview `POST /api/v1/jobs/<id>/rename/` with `{"new_name":"run-01","dry_run":true}`. This counts matching result files and directories that would also change names. Check downstream references before moving outputs. Apply with `{"new_name":"run-01"}` and a different key. Check that `rename_count` matches `planned_count` after applying. History references are not rewritten.
- To assign a runner, send `POST /api/v1/jobs/<id>/runner/` with `{"runner":"lab-node"}`. A running job or one waiting for resources returns 409. Do not stop a job to reassign it without the user's authorization.
- To move a job, send `POST /api/v1/jobs/<id>/workspace/` with `{"workspace":42}`. Use JSON `null` in the corresponding field to clear a runner or workspace. Verify the returned `job`.

## Wait, then read the outcome

For many jobs, use `GET /api/v1/jobs/summary/?workspace=42`. It returns a total and counts grouped by status and runner for the entire filtered selection. Check for unexpected runner IDs. Use `GET /api/v1/jobs/?workspace=42&status=-3` to inspect failures.

To check one output across jobs, request `GET /api/v1/jobs/files/?workspace=42&name=results.csv&page_size=100`. Follow `has_next` by incrementing `page`. Match by job ID and check `exists` and `size` before reusing an output. A zero-byte file can exist.

Poll `GET /api/v1/jobs/<id>/` every few seconds. Stop on a terminal `status`:

| status | label | What to do |
| --- | --- | --- |
| 0 | Waiting | Keep polling |
| -2 | Waiting for resources | Keep polling |
| 1 | Running | Keep polling |
| -1 | Finished | List and download results |
| -3 | Failed | Read both logs |
| 2 | Interrupted | Read both logs |

Logs: `GET /api/v1/jobs/<id>/logs/?kind=stdout` and `kind=stderr`. `text` is chronological. When `truncated` is true, `text` is the tail.

Files: `GET /api/v1/jobs/<id>/files/`, then `GET .../files/download/?name=` with the relative `name` from that list. Do not send absolute paths or `..`.

`scope=all` on the job list includes jobs shared with this account. The default list is the account's own jobs.

## Chain a follow-up job

Put the upstream file in `input_file`:

```text
{{History:JOBID-relative/name}}
```

BioQueue waits until that job succeeds. `GET /api/v1/jobs/<id>/dag/?up=1&down=1` returns the jobs this run depends on and the jobs built from it.

## When a call fails

The body is `{"error": "..."}` with an HTTP 4xx. Fix the request the message names. A 404 means the job or protocol is missing or belongs to another account. A 500 that mentions `api_idempotency` means this install has not applied the migration (`python manage.py migrate`).
