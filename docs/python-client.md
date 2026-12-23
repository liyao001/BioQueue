# Python client and notebooks

`BioQueue.client` drives a running BioQueue from Python: a Jupyter notebook, a
script, or an analysis pipeline. It calls the same agent API as
`bioqueue api` and uses only the standard library. pandas is needed only for
`as_frame=True` and `read_csv`.

## Connect

On the computer running the notebook, set the server address and your API key
before starting Jupyter. The key is on **Account** (`/ui/account/`).

```bash
export BIOQUEUE_URL=http://lab-server:8000
export BIOQUEUE_TOKEN=...
jupyter lab
```

```python
from BioQueue.client import connect

bioq = connect()
```

`connect()` reads `BIOQUEUE_URL` and `BIOQUEUE_TOKEN` (or a file named by
`BIOQUEUE_TOKEN_FILE`). With no key set, it asks for one with a hidden prompt.
It then makes one request, so a wrong address or key fails here and not later.
`connect("http://lab-server:8000")` sets the address directly.

Do not type the key into a cell. Notebooks are saved with their code and output
and are often shared. `connect()` and the client never print the key.

## Find jobs

```python
failed = bioq.jobs(workspace=42, status="failed")
for job in failed:
    print(job["id"], job["job_name"], job["status_label"])

bioq.jobs(workspace=42, as_frame=True)     # a pandas DataFrame
bioq.summary(workspace=42)                 # counts by status and runner
bioq.job(41)
```

`jobs()` reads every page unless `limit=` stops it earlier. Filters are
`status`, `workspace`, `protocol`, `search`, `job_name`, and `scope`
(`"own"`, `"shared"`, or `"all"`). A status is a name (`"failed"`,
`"finished"`, `"running"`, `"waiting"`, `"interrupted"`,
`"waiting for resources"`) or its number, and a list such as
`["failed", "interrupted"]` matches any of them.

A job, workspace, runner, or protocol can be given as its id or as a record the
client returned. A workspace, runner, or protocol can also be given by its
exact unique name. In the list filters the client looks a name up and sends its
id, and a name that is missing or shared by several rows raises `UsageError`
rather than returning unfiltered jobs.

## Submit and wait

```python
job = bioq.submit(
    "liver_rep1",
    protocol="trim-reads",
    inputs=["liver_R1.fq.gz", "liver_R2.fq.gz"],
    parameters={"threads": 8, "genome": "hg38"},
    workspace="figure-3",
    key="liver-rep1",
)
job = bioq.wait(job)
print(job["status_label"])
```

`wait()` takes one job or a list. In a notebook it shows a single line of
counts that updates while it waits. Interrupting the kernel stops waiting; the
jobs keep running. `timeout=` (seconds) raises `WaitTimeout`, whose `jobs`
holds the latest records. `raise_on_failure=True` raises `BioQueueError` when a
job failed or was interrupted.

### Keys and repeated cells

Every change carries an idempotency key. With `key="liver-rep1"`, running the
cell again returns the job the first run created instead of creating a second
one; the client warns that an earlier call already did this. Without `key=`,
each run of the cell is a new request and creates a new job. Use one stable key
per logical run, and a new key when you mean to submit again.

### Many jobs

```python
rows = [
    {"name": f"rep{i}", "protocol": "trim-reads", "inputs": [f"rep{i}_R1.fq.gz", f"rep{i}_R2.fq.gz"]}
    for i in range(1, 25)
]
result = bioq.submit_batch(rows, workspace="figure-3", runner="lab-node", key="figure-3-trim")
jobs = bioq.wait(result["jobs"])
```

`submit_batch` creates every row in one request. A row has `name` and
`protocol`, and optionally `inputs`, `parameters`, `array`, and `gpu`. When
some rows fail, the others are already queued: read `result["errors"]` and do
not send the queued rows again.

## Read results

```python
print(bioq.logs(job))                 # stdout
print(bioq.logs(job, stderr=True))

bioq.files(job)                       # name, size, created, ...
counts = bioq.read_csv(job, "counts.tsv", sep="\t")
text = bioq.read_text(job, "report.txt")
bioq.download(job, "aligned.bam", "data/")          # creates data/; keeps an existing file unless overwrite=True

bioq.check_file("counts.tsv", workspace=42, as_frame=True)   # which jobs produced it
```

File names are relative to the job's result folder, as `files()` lists them.
`read_csv` passes keyword arguments to `pandas.read_csv`. A long log returns
its last part with a warning.

## Change jobs

```python
bioq.edit(job, parameters={"threads": 16})   # replaces the whole field
bioq.edit(job, comments=None)                # None clears a field
bioq.rerun(job)                              # resume from the step that stopped
bioq.rerun(job, "resume", from_step=2)
bioq.rerun(job, "insitu")                    # start over, keep the result folder
bioq.rename(job, "liver_rep1_v2", dry_run=True)
bioq.set_runner(job, "lab-node")
bioq.set_workspace(job, None)
```

An edit does not run the job again. `rerun(job, "clean")` deletes the job's
result folder before it starts over. Later jobs that read those files through
`{{History:...}}` lose their inputs, so it needs `confirm_delete=True`.

## Protocols, workspaces, runners, environments

```python
bioq.protocols(as_frame=True)
document = bioq.protocol(7)                  # JSON to copy, edit, and import under a new name
document["name"] = "trim-reads-v2"
bioq.import_protocol(document)               # or a path to a .json file

bioq.workspaces()
bioq.create_workspace("benchmark", "Comparison runs")
bioq.runners()
bioq.environments()                          # used_by_name: the row an env name uses in your protocols
```

## Errors

A failed request raises `BioQueueError`. `status` is the HTTP status, or 0 when
no response arrived. The message is the server's. `key` is the idempotency key
the request used: if a change lost its response, call it again with
`key=error.key` to get the first result instead of acting twice. Dropped
connections and 502, 503, and 504 responses are retried automatically with the
same key. A request whose key is still being handled is asked again for up to
about two minutes. A broken connection during a download also raises
`BioQueueError`, and a partly written file is removed.

For an endpoint without its own method, `bioq.request("GET", "jobs/41/dag/", {"up": 2})`
returns the decoded response. The [API reference](../.agents/skills/bioqueue/reference.md)
lists every endpoint and field.
