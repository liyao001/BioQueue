# Post-finish hooks

A protocol can run shell scripts after each of its jobs ends, for example to
remove scratch files or collect array results. Set them on the protocol page
under **Post-finish hooks**, or in the `hooks` object of an exported protocol.

## When each hook runs

| Job ends as | Hooks, in order |
| --- | --- |
| Finished | `on_success`, then `always` |
| Failed | `on_failure`, then `always` |
| Interrupted (a user pressed Stop) | `always` |
| An array job whose tasks have all stopped | `on_array_done`, once |

Each task of an array is a job of its own and runs the first three hooks.
`on_array_done` runs once, on the array job, in its result folder, which holds
each task's folder. It starts after every task's own hooks have finished.

Hooks run once for each run of a job that started at least one step. A resumed
or rerun job runs them again when it ends. They do not run:

- for a run that never started a step, such as a template error, missing
  inputs, or a Stop before the first step;
- for a job that the worker marks failed, or returns to waiting, while
  recovering from a crash. Its array's `on_array_done` still runs once the
  other tasks stop;
- for a run that is rerun, resumed, deleted, purged, or moved to another
  account before its hooks start. The new run, if any, owes its own.

While a job's hooks are running, BioQueue refuses to rerun, resume, delete,
purge, or move it to another account, and a worker does not start it again.
The same holds for every task of an array while its `on_array_done` runs.

## Where and how they run

- The worker runs hooks on its own machine, never on a cluster node, even when
  the job's steps ran through Slurm or another scheduler. The working directory
  is the job's result folder. A job without a result folder runs no hooks.
- Each hook runs in `bash -c` and is stopped after the timeout (600 seconds by
  default, set per protocol, at most one day).
- When a hook ends, anything it left running in the background (`cmd &`,
  `nohup`) is stopped too. Wait for background work inside the hook.
- Hook output is appended to the job's log. Each hook adds a line such as
  `Ran on_success hook (exit 0)` to the job history.
- A hook that fails or times out does not change the job's status.
- Hooks run in the background, two at a time, so they do not hold up other
  jobs.
- If the worker stops while a hook runs, the hook's process keeps running
  but BioQueue no longer tracks it, so the job can be rerun or deleted
  underneath it. The hook is not run again.
- Hooks inherit the worker's environment variables, as steps do.
- Placeholders are pasted into the script as text, as in steps. A job name or
  parameter that contains shell syntax runs as shell code. Quote values, for
  example `rm -rf "{{Sample}}_tmp"`.

## Values a hook can use

Placeholders: `{{Job}}`, `{{JobName}}`, `{{JobStatus}}` (`finished`, `failed`,
or `interrupted`), `{{Workspace}}` (the result folder), `{{UserBin}}`, job
parameters such as `{{Sample}}`, and references such as `{{hg38}}`. A default
works as in steps: `{{Sample||none}}`. Output and input-file placeholders are
not available.

Environment variables:

| Variable | Value |
| --- | --- |
| `BIOQ_HOOK_EVENT` | `on_success`, `on_failure`, `always`, or `on_array_done` |
| `BIOQ_JOB_ID`, `BIOQ_JOB_NAME` | The job |
| `BIOQ_JOB_STATUS` | `finished`, `failed`, or `interrupted` |
| `BIOQ_RESULT_DIR` | The result folder (also the working directory) |
| `BIOQ_PROTOCOL_ID`, `BIOQ_PROTOCOL_NAME` | The protocol |
| `BIOQ_ARRAY_PARENT_ID`, `BIOQ_ARRAY_INDEX` | Set for an array task |
| `BIOQ_ARRAY_TOTAL`, `BIOQ_ARRAY_FINISHED`, `BIOQ_ARRAY_FAILED`, `BIOQ_ARRAY_INTERRUPTED` | Task counts, for `on_array_done` |

## Example

```json
"hooks": {
  "on_success": "rm -rf tmp/ *.sam",
  "on_failure": "tar czf debug.tgz tmp/ && rm -rf tmp/",
  "on_array_done": "cat */counts.tsv > all_counts.tsv",
  "timeout": 300
}
```

Changing a protocol's hooks changes its version, so jobs already created with
the old version show the usual protocol-changed warning.
