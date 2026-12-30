# BioQueue agent API

Base path `/api/v1/`. Header `Authorization: Bearer <api_key>`. Failures are `{"error": "..."}`.

## Endpoints

| Method | Path | Result |
| --- | --- | --- |
| GET | `/api/v1/` | Discovery document |
| GET | `/api/v1/jobs/` | `jobs`, `page`, `page_size`, `total`, `has_next` |
| POST | `/api/v1/jobs/` | 201 `{"job": {...}}` |
| POST | `/api/v1/jobs/batch/` | `created`, `errors`, `jobs`. See Batch below for 207 and 413 |
| GET | `/api/v1/jobs/summary/` | `total`, `groups` across all matching jobs |
| GET | `/api/v1/jobs/files/?name=` | Exact file check per job with `name`, `jobs`, `page`, `page_size`, `total`, `has_next` |
| POST | `/api/v1/jobs/<id>/edit/` | 200 with updated `job` and `changed` field names |
| POST | `/api/v1/jobs/<id>/rerun/` | 200 with updated `job`, `mode`, and `resume` (the step it starts from) |
| POST | `/api/v1/jobs/<id>/rename/` | 200 with `job`, `dry_run`, `rename_count`, `planned_count` |
| POST | `/api/v1/jobs/<id>/workspace/` | 200 with updated `job` |
| POST | `/api/v1/jobs/<id>/runner/` | 200 with updated `job` |
| GET | `/api/v1/jobs/<id>/` | `{"job": {...}}` |
| GET | `/api/v1/jobs/<id>/logs/?kind=stdout\|stderr` | `kind`, `text`, `truncated`. `unavailable` when the file cannot be read |
| GET | `/api/v1/jobs/<id>/files/` | `items` of `name`, `size`, `size_label`, `created`, `is_link` |
| GET | `/api/v1/jobs/<id>/files/download/?name=` | File bytes |
| GET | `/api/v1/jobs/<id>/dag/?up=&down=&max_nodes=` | `root`, `nodes`, `edges` (`from`, `to`), `truncated` |
| GET | `/api/v1/protocols/` | `protocols`, `total`, `has_more` (capped at 500) |
| GET | `/api/v1/protocols/<id>/` | Protocol JSON |
| POST | `/api/v1/protocols/import/` | 201 `protocol`, `missing_references`, `unchanged_environments` |
| GET | `/api/v1/workspaces/` | `workspaces` of `id`, `name` |
| POST | `/api/v1/workspaces/` | 201 with `workspace` containing `id`, `name`, `description` |
| GET | `/api/v1/runners/` | `runners` of `id`, `name`. No SSH fields |
| GET | `/api/v1/environments/?q=` | `environments` of `id`, `name`, `ve_type`, `value`, `activation_command`, `recipe`, `owned`, `used_by_name` |

List filters match the job monitor: `q`, `status`, `protocol`, `workspace`, `job_name`, `scope` (`own`, `shared`, `all`), `page`, `page_size` (max 100).

The environment list holds this account's environments and public ones. `q` matches text in the name, type, value, or recipe. In a protocol this account owns or imports, a step's `env` name resolves to this account's row of that name, otherwise to the only public row of that name; that row has `used_by_name: true`. A name with several public rows and no owned row resolves to none, so every row of it is false. The flag is worked out over every visible row, so `q` does not change it. A public protocol resolves its names among public rows only.

Use numeric workspace and protocol IDs in list filters. The summary and file check use the same filters and read scope. A summary ignores pagination. Each group has `status`, `status_label`, `runner`, `runner_name`, and `count`. An unassigned job has runner `null`.

For the file check, pass a relative path such as `name=reports%2Fscores.csv`. Each row has `id`, `job_name`, `exists`, and `size` in bytes. An absent or inaccessible result has `exists=false` and `size=null`. An empty file has `exists=true` and `size=0`. Use the single job download endpoint to read the file.

## Workspaces and job changes

Create a workspace with `{"name":"experiment","description":"Optional description"}`. The trimmed name must be nonempty and at most 255 characters. The account's delegate owns the workspace. Duplicate names for that owner return 409.

Send JSON to the job POST endpoints. Unknown fields return 400. Write access requires the owner or staff. Inaccessible jobs return 404 and locked jobs return 409.

| Operation | Body | Notes |
| --- | --- | --- |
| Edit fields | `{"parameter":"threads=8;"}` | Any of `parameter`, `input_file`, `comments`, `array_setting` (at most 100 characters), `sample_sheet`. Omitted fields keep their value. `null` or `""` clears a field. Each value replaces the whole field. A `sample_sheet` requires a template protocol. With a template, a new `input_file` or `sample_sheet` must still expand, or the request returns 400. A worker holding the job (status 1 or -2) returns 409. A changed parameter or input is recorded in the job history and does not start a run. |
| Rerun | `{"mode":"resume","from_step":2}` | `mode` is required. `clean` deletes the result folder and starts at step 0. `insitu` keeps the folder and starts at step 0. `resume` keeps the folder and continues from the current step. Without `from_step`, it applies only to a failed (-3) or interrupted (2) job. `from_step` is a 0-based step no later than the current one. A higher value is lowered to the current step. Only finished, failed, or interrupted jobs are accepted. Other statuses return 409. An array job is checked through its tasks instead: a running or resource-locked task returns 409, and waiting or finished tasks can be queued again. |
| Rename | `{"new_name":"run-01","dry_run":true}` | A printable name of 1–100 characters without path separators. Omit `dry_run` or use `false` to apply. A conflict returns 409. |
| Set workspace | `{"workspace":42}` | ID, unique name, or `null` to clear. |
| Set runner | `{"runner":"lab-node"}` | ID, unique name, or `null` to clear. A worker holding the job (status 1 or -2) prevents runner changes and returns 409. |

A rename also moves matching files and directories as in the UI. Preview and apply require distinct idempotency keys. Compare `planned_count` with `rename_count` after applying. The preview reports planned changes in both fields. Check for a difference because some moves may fail. Downstream `{{History:...}}` tokens keep their previous paths.

## Job record

`id`, `job_name`, `protocol`, `protocol_name`, `protocol_ver`, `parameter`, `input_file`, `sample_sheet`, `comments`, `status`, `status_label`, `workspace`, `workspace_name`, `runner`, `runner_name`, `is_gpu_job`, `locked`, `visibility`, `resume`, `result`, `parent_job`, `create_time`, `update_time`.

`protocol`, `workspace`, and `runner` on create accept an id or a unique name. Several rows with the same name is an error; pass the id.

## Status

| Value | Label |
| --- | --- |
| -3 | Failed |
| -2 | Waiting for resources |
| -1 | Finished |
| 0 | Waiting |
| 1 | Running |
| 2 | Interrupted |

## Create body

```json
{
  "job_name": "liver_rep1",
  "protocol": "RNA-seq",
  "parameter": "threads=8;",
  "input_file": "sample.fq",
  "workspace": "figure-3",
  "comments": "",
  "is_gpu_job": false,
  "array_setting": null,
  "sample_sheet": "",
  "runner": "lab-node"
}
```

`job_name` max 100 characters. `array_setting` max 100 characters. `is_gpu_job` accepts a boolean or `1` / `0` / `yes` / `no`.

## Batch

Use JSON `{"tsv":"...","workspace":42,"runner":"lab-node","compact":true}` or a raw UTF-8 TSV body. Each line has these fields.

```text
protocol_id	job_name	input_file	parameter	array_setting	is_gpu
```

The JSON fields `workspace` and `runner` are optional and take an ID or unique name for all rows. An invalid destination rejects the whole request. The optional boolean `compact` defaults to false. When true, each successful entry contains only `id`, `job_name`, `workspace` and `runner`. Raw TSV uses the defaults. Omit the header.

201 means all rows succeeded. 400 means none were accepted. With an idempotency key, a response exceeding 1,000,000 characters returns 413 and rolls back job creation. Retry with `compact: true` or smaller batches, giving each changed request a fresh key.

At least four columns. `errors` entries are `{"line": <n>, "error": "..."}`. On 207 the successful rows are already queued.

## Protocol JSON

`POST /api/v1/protocols/import/` creates an owned protocol. The body is the document, or `{"protocol": <document>}`. `name` is required, unique for this account, and at most 500 characters. `description` is optional. Exported `ver` and step `hash` are ignored and recomputed.

`missing_references` lists names from `reference` that this account does not have. `unchanged_environments` lists environments whose stored recipe was left in place. The protocol is still created.

### Step protocol

One ordered command list. The worker runs `software`, a space, then `parameter`, then replaces placeholders.

```json
{
  "name": "trim-reads",
  "description": "Trim the first input file.",
  "step": [
    {
      "software": "fastp",
      "parameter": "-i {{InputFile:1}} -o {{JobName}}.fq.gz -w {{ThreadN}}",
      "step_order": 1,
      "version_check": "fastp --version",
      "env": "analysis"
    }
  ],
  "reference": { "hg38": "human genome" },
  "environment": {
    "analysis": { "ve_type": "conda", "value": "analysis", "recipe": "fastp" }
  }
}
```

Stored step fields are `software`, `parameter`, `step_order` (default 1, 2, …), `env`, and `version_check`. An empty `software` is skipped, and the protocol can be saved with no steps. `force_local`, `gpu_step`, and `specify_output` on a step-list entry are not stored.

`env` is an environment name. The `environment` object creates a missing row and stores `ve_type` (default `conda`), `value` (default the name), and `recipe`. It does not run the recipe. An owned row with an empty recipe is filled in. A different recipe already stored is left unchanged.

`"software": "__SHELL__"` runs `parameter` as a bash script. The tag is removed before the script runs.

### Placeholders

Job inputs are semicolon-separated. Job parameters are `name=value;` repeated.

| Token | Becomes |
| --- | --- |
| `{{InputFile}}` | Every input path, space-separated |
| `{{InputFile:1}}` | One input path. The number starts at 1 |
| `{{JobName}}` | Job name |
| `{{Job}}` | Job id |
| `{{ThreadN}}` | CPU count for this run |
| `{{Workspace}}` | Job result directory |
| `{{UserBin}}` | This account's `bin` directory |
| `{{KEY}}` | Reference path named `KEY` when one exists; otherwise job parameter `KEY` |
| `{{KEY\|\|default}}` | Job parameter `KEY` when it is non-empty, otherwise `default`. The default may be another token, such as `{{hg38}}` |
| `{{LastOutput}}` | Files created by the previous step, space-separated |
| `{{LastOutput:1}}` | One of those files. The number starts at 1 |
| `{{Output:2-1}}` | File 1 recorded for step 2. Both numbers start at 1 |
| `{{AllOutputBefore}}` | Files recorded by earlier steps, space-separated |
| `{{Suffix:bam}}` | Previous-step files with that suffix |
| `{{History:18-counts.txt}}` | `counts.txt` from job 18. The job waits until 18 succeeds |
| `{{Uploaded:name}}` | A file uploaded for this account |
| `{{Script:trim.sh}}` | A script file already attached to this protocol |
| `{{Asset:regions.csv}}` | An asset file already attached to this protocol |

A reference token is the reference name, `{{hg38}}`. A reference of that name wins over a job parameter of the same name. To let the job override a reference, write `{{GenomeFasta||{{hg38}}}}`. `reference` in the document is `{ "name": "description" }` and does not create the reference row or the file. This API cannot upload `{{Script:…}}` or `{{Asset:…}}` files.

### Template protocol

Use a template when the same commands run once per sample and a later command sees every sample. A document with a `pipeline` list is a template. Import keeps `samples`, `blocks`, and `pipeline` only.

```json
{
  "name": "paired-trim",
  "description": "Trim each pair, then merge the cleaned files.",
  "samples": {
    "group": 2,
    "name": "rep{{index}}",
    "fields": { "umi_len": "{{UMI_LEN||6}}" }
  },
  "blocks": {
    "trim": {
      "steps": [
        {
          "software": "fastp",
          "parameter": "-i {{sample.r1}} -I {{sample.r2}} --umi_len={{sample.umi_len}} -o {{sample.prefix}}.fq.gz",
          "outputs": { "clean": "{{sample.prefix}}.fq.gz" },
          "version_check": "fastp --version",
          "env": "analysis",
          "force_local": false,
          "gpu_step": false
        }
      ]
    }
  },
  "pipeline": [
    { "map": "samples", "steps": [ { "call": "trim" } ] },
    {
      "software": "__SHELL__",
      "parameter": "cat {{samples.clean}} > {{JobName}}_merged.fq.gz",
      "outputs": { "merged": "{{JobName}}_merged.fq.gz" }
    }
  ]
}
```

- `samples.group` is how many input files belong to one sample. Omitted means 1. The job's semicolon-separated file count must divide by `group`.
- Each sample has `index` (from 1), `name` (from `samples.name`, default `rep{{index}}`), `prefix` (`{{JobName}}_` plus the name), `r1`, `r2`, …, and `files`. `samples.fields` adds further values.
- A pipeline entry is a command, a call, or `{ "map": "samples", "steps": [ ... ] }`. The map runs once per sample and finishes one sample before the next. Maps stay at the top of `pipeline`.
- `{ "call": "trim", "args": { "bam": "{{sample.clean}}" } }` passes arguments. Inside the block they are `{{bam}}`, filled in before the block starts. A block may call another block. A block may not call itself.
- `outputs` records a path under a chosen name. It does not discover files the command wrote. Inside the map, a later command for that sample reads `{{sample.clean}}`. After the map, `{{samples.clean}}` lists every sample separated by spaces, `{{samples.first.clean}}` and `{{samples.last.clean}}` pick one end, and `{{samples.2.clean}}` is sample 2. An output outside the map is read as `{{shared.merged}}`.
- `{{sample.field}}` is valid only inside a map. A field one edit away from a declared name is rejected.
- A template step keeps `version_check`, `env`, `force_local`, and `gpu_step` (`true` or `false`). `env` must resolve after the document's `environment` object is imported. A missing software name is a 400.
- Expansion runs when the worker claims the job. At most 500 samples and 5000 steps.

`sample_sheet` on the job is a JSON list, one object per sample. Fewer rows than samples keeps the defaults. More rows than input groups is an error.

```json
[{ "name": "rep1" }, { "name": "rep2", "umi_len": "8" }]
```

To take paths from the sheet instead of `input_file`, put `r1` and `r2` (or a `files` array) on every row. Mixing rows that have files with rows that do not is an error.

Longer template rules are in `docs/protocol-templates.md`.

### Post-finish hooks

Either kind of protocol may carry a `hooks` object. Export includes it when the protocol has hooks, and import stores it.

```json
"hooks": {
  "on_success": "rm -rf tmp/",
  "on_failure": "tar czf debug.tgz logs/ && rm -rf tmp/",
  "always": "rm -f *.lock",
  "on_array_done": "cat */summary.tsv > summary.tsv",
  "timeout": 600
}
```

Every key is optional. Any other key is a 400. `timeout` is seconds per hook, 1 to 86400, default 600. The worker runs the hooks in bash on its own machine, in the job's result folder: `on_success` then `always` after Finished, `on_failure` then `always` after Failed, and `always` after a user Stop. `on_array_done` runs once on an array job after all its tasks stop and their hooks finish. Hooks run only for a run that started a step, and not for a job the worker fails while recovering from a crash. While hooks run, rerun and delete return 409. Rerunning or deleting a job whose hooks have not started yet skips them. A failing hook does not change the job's status. Hooks change the protocol `ver`. More in `docs/protocol-hooks.md`.

## Idempotency

`Idempotency-Key` is at most 200 characters. The stored response is replayed with header `Idempotency-Replayed: true`. The same key is scoped to the signed-in account and includes the path and body. A key still in progress is 409. After two minutes an unfinished claim can be retried with the same body.

## Command line

`bioqueue api` wraps these endpoints. It reads `BIOQUEUE_URL` (or `--url`) and `BIOQUEUE_TOKEN` (or `BIOQUEUE_TOKEN_FILE`). A value written `@path` is read from that file and `-` from stdin. A purely numeric workspace, runner, or protocol is sent as an id.

| Command | Request |
| --- | --- |
| `info` | `GET /api/v1/` |
| `jobs [filters] [--page N] [--page-size N] [--all]` | `GET /api/v1/jobs/` |
| `job ID` | `GET /api/v1/jobs/<id>/` |
| `summary [filters]` | `GET /api/v1/jobs/summary/` |
| `check-file NAME [filters] [--all]` | `GET /api/v1/jobs/files/?name=` |
| `submit --name --protocol [--input] [--parameter] [--workspace] [--runner] [--comments] [--array] [--sample-sheet] [--gpu]` | `POST /api/v1/jobs/` |
| `batch FILE [--workspace] [--runner] [--compact]` | `POST /api/v1/jobs/batch/` |
| `edit ID [--parameter] [--input] [--comments] [--array] [--sample-sheet]` | `POST /api/v1/jobs/<id>/edit/` |
| `rerun ID --mode resume\|insitu\|clean [--from-step N] [--yes]` | `POST /api/v1/jobs/<id>/rerun/` |
| `rename ID NEW_NAME [--dry-run]` | `POST /api/v1/jobs/<id>/rename/` |
| `set-runner ID (RUNNER\|--clear)`, `set-workspace ID (WORKSPACE\|--clear)` | `POST /api/v1/jobs/<id>/runner/`, `.../workspace/` |
| `logs ID [--stderr] [--json]` | `GET /api/v1/jobs/<id>/logs/` |
| `files ID [-q TEXT] [--sort] [--order] [--limit N] [--all]` | `GET /api/v1/jobs/<id>/files/` |
| `download ID NAME [-o PATH\|-] [--force]` | `GET /api/v1/jobs/<id>/files/download/` |
| `dag ID [--up N] [--down N] [--max-nodes N]` | `GET /api/v1/jobs/<id>/dag/` |
| `protocols`, `protocol ID`, `import FILE` | `GET /api/v1/protocols/`, `.../<id>/`, `POST .../import/` |
| `workspaces`, `create-workspace NAME [--description]`, `runners` | `GET`/`POST /api/v1/workspaces/`, `GET /api/v1/runners/` |
| `environments [-q TEXT]` | `GET /api/v1/environments/` |
| `wait ID... [--interval S] [--timeout S] [--quiet]` | Polls `GET /api/v1/jobs/<id>/` |
| `get PATH [-Q NAME=VALUE] [--all]`, `post PATH [-d JSON] [--key KEY]` | Any path under `/api/v1/` |

Filters are `--status`, `--workspace`, `--protocol`, `-q/--search`, `--job-name`, and `--scope`. `--status` takes a name (`failed`) or number, or several separated by commas (`-3,2`). `--workspace` and `--protocol` take an id or an exact unique name; the command looks the name up and sends the id, because the server filters by id only. Every POST command takes `--key`; without it a new key is made per call and reused only for that call's retries. `--all` merges every page into one list and drops the paging fields. Exit status is 0 success, 1 failure, 2 bad arguments, 3 partial, 4 `wait` timeout. Dropped connections and 502/503/504 are retried `--retries` times (default 3). A 409 for a key still in progress is asked again every 5 seconds for up to about two minutes, the time after which the server lets a retry take over an abandoned request. If it still fails, the error names the key so you can run the same command later with `--key`.

## Shell

```bash
curl -sS -X POST "$BIOQUEUE_URL/api/v1/jobs/" \
  -H "Authorization: Bearer $BIOQUEUE_TOKEN" \
  -H "Content-Type: application/json" \
  -H "Idempotency-Key: liver-rep1" \
  -d '{"job_name":"liver_rep1","protocol":"RNA-seq","input_file":"sample.fq","parameter":"threads=8;"}'
```
