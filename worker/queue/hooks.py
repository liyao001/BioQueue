"""Run protocol post-finish hooks on the worker machine.

Rules (see ``QueueDB.protocol_hooks`` for which hook runs when):

* A run that a worker has queued owes hooks (``Job.hooks_state`` PENDING) when
  its protocol has any. Its array parent owes ``on_array_done`` the same way.
  A run that never started (a template error, a Stop before step 1) owes none,
  and a job that goes back to WAITING owes none until its next claim.
* The UI drops hooks a job still owes before it reruns, deletes, purges or
  moves it, with an update on the same condition as the claim below, so a
  claim cannot start under those actions.
* Once a job is terminal, one worker claims the hooks with a conditional
  update (PENDING to RUNNING), so a run's hooks execute at most once. The
  claim fixes the status the hooks run for.
* While a job's hooks are RUNNING no worker claims the job again and the UI
  refuses a rerun, so a hook never shares the result folder with a new run.
* An array parent's hook waits until no task of the array owes or runs hooks;
  the last task to finish its hooks starts the parent's.
* Hooks run on a small pool of threads, in the job's result folder, with a
  timeout. Their process group is killed when they end. Output is appended to the job's log files; each hook adds a
  history record.
* Crash recovery runs no hooks: ``clean_dead_jobs`` clears a crashed job's
  claim, and :meth:`HookRunner.sweep` frees hooks this runner left RUNNING when
  it died (it assumes one worker per runner, as ``clean_dead_jobs`` does).
"""
from __future__ import annotations

import logging
import os
import queue
import shutil
import signal
import subprocess
import threading
from datetime import timedelta

from django.db import close_old_connections, connection
from django.utils import timezone

from QueueDB.models import Audition, HookState, Job, Reference
from QueueDB.protocol_hooks import (
    STATUS_NAMES,
    TERMINAL_STATUSES,
    events_for,
    has_array_hooks,
    has_job_hooks,
    hook_timeout,
    protocol_hooks,
)

logger = logging.getLogger("BioQueue")

# A sweep leaves a newly terminal job alone this long, so the worker that ran
# it (and is still stopping its step) gets to run the hooks itself.
SWEEP_GRACE_SECONDS = 120
SWEEP_BATCH = 20
MAX_PARALLEL_HOOKS = 2

_BUSY = (HookState.PENDING, HookState.RUNNING)


def _bash():
    return shutil.which("bash") or "/bin/bash"


def disarm_hooks(job_id, terminal_only=False):
    """Drop hooks a run owes but has not started.

    With ``terminal_only`` a row that is no longer terminal is left alone: it
    belongs to a newer run, which owes its own hooks.
    """
    rows = Job.objects.filter(pk=job_id, hooks_state=HookState.PENDING)
    if terminal_only:
        rows = rows.filter(status__in=TERMINAL_STATUSES)
    rows.update(hooks_state=HookState.NONE)


def arm_hooks(job):
    """Mark a newly queued run (and its array parent) as owing hooks."""
    job_id = getattr(job, "id", None)
    if not isinstance(job, Job) or job_id is None:
        return
    try:
        hooks = protocol_hooks(job.protocol) if job.protocol_id else {}
        state = HookState.PENDING if has_job_hooks(hooks) else HookState.NONE
        Job.objects.filter(pk=job_id).exclude(hooks_state=HookState.RUNNING).update(hooks_state=state)
        if job.parent_job_id and has_array_hooks(hooks):
            Job.objects.filter(pk=job.parent_job_id, is_executable=0).exclude(
                hooks_state=HookState.RUNNING
            ).update(hooks_state=HookState.PENDING)
    except Exception:
        logger.exception("Failed to arm hooks for job %s", job_id)


def claim_hooks(job_id):
    """Claim a terminal job's hooks. Returns the status they run for, or None.

    An array parent is not claimed while any of its tasks owes or runs hooks.
    """
    row = Job.objects.filter(pk=job_id, hooks_state=HookState.PENDING).values("is_executable").first()
    if row is None:
        return None
    if row["is_executable"] == 0 and Job.objects.filter(
        parent_job_id=job_id, hooks_state__in=_BUSY
    ).exists():
        return None
    for status in TERMINAL_STATUSES:
        claimed = Job.objects.filter(
            pk=job_id, hooks_state=HookState.PENDING, status=status
        ).update(hooks_state=HookState.RUNNING)
        if claimed == 1:
            return status
    return None


def release_hooks(job_id):
    Job.objects.filter(pk=job_id, hooks_state=HookState.RUNNING).update(hooks_state=HookState.NONE)


def _parameters(job):
    params = {}
    for option in (job.parameter or "").split(";"):
        key, sep, value = option.partition("=")
        if sep and key.strip():
            params[key.strip()] = value.strip()
    # Same precedence as Task.initialize_job_parameters: references win over
    # job parameters, and the user's references win over global ones.
    try:
        for owner in (None, job.user_id):
            for ref in Reference.objects.filter(user=owner):
                params[ref.name] = ref.path
    except Exception:
        logger.exception("Failed to load references for hooks of job %s", job.id)
    return params


def result_folder(job):
    """Absolute result folder of ``job``, or None when it is unsafe or missing."""
    from QueueDB.array_job import _under, result_abspath

    run_dir = (job.run_dir or "").strip()
    if not run_dir or not job.user_id:
        return None
    user_folder = os.path.join(os.path.abspath(run_dir), str(job.user_id))
    folder = result_abspath(user_folder, job.result or "")
    if not folder or not _under(user_folder, folder) or os.path.abspath(folder) == user_folder:
        return None
    return folder if os.path.isdir(folder) else None


def render_script(script, job, folder, status_name, settings):
    from worker.step import _Step

    user_bin = os.path.join(((settings or {}).get("env") or {}).get("workspace") or job.run_dir or "", str(job.user_id), "bin")
    text = (
        script.replace("{{JobStatus}}", status_name)
        .replace("{{JobName}}", str(job.job_name or ""))
        .replace("{{Job}}", str(job.id))
        .replace("{{Workspace}}", folder)
        .replace("{{UserBin}}", user_bin)
    )
    return _Step._special_parameter_map(text, _parameters(job))


def hook_environment(job, folder, event, status_name, array_counts=None):
    env = dict(os.environ)
    env.update(
        {
            "BIOQ_HOOK_EVENT": event,
            "BIOQ_JOB_ID": str(job.id),
            "BIOQ_JOB_NAME": str(job.job_name or ""),
            "BIOQ_JOB_STATUS": status_name,
            "BIOQ_RESULT_DIR": folder,
            "BIOQ_PROTOCOL_ID": str(job.protocol_id or ""),
            "BIOQ_PROTOCOL_NAME": str(job.protocol.name if job.protocol_id else ""),
        }
    )
    if job.parent_job_id:
        env["BIOQ_ARRAY_PARENT_ID"] = str(job.parent_job_id)
        env["BIOQ_ARRAY_INDEX"] = str(job.array_setting or "")
    if array_counts is not None:
        for key, value in array_counts.items():
            env["BIOQ_ARRAY_" + key.upper()] = str(value)
    return env


def _array_counts(parent):
    statuses = list(Job.objects.filter(parent_job_id=parent.id).values_list("status", flat=True))
    counts = {"total": len(statuses)}
    for status, name in STATUS_NAMES.items():
        counts[name] = sum(1 for value in statuses if value == status)
    return counts


def _kill_group(proc):
    try:
        if os.name == "posix":
            os.killpg(proc.pid, signal.SIGKILL)
        else:
            proc.kill()
    except (OSError, ProcessLookupError):
        pass


def execute(script, cwd, env, timeout, stdout, stderr):
    """Run one hook script. Returns (exit code, timed_out)."""
    proc = subprocess.Popen(
        [_bash(), "-c", script],
        cwd=cwd,
        env=env,
        stdout=stdout,
        stderr=stderr,
        stdin=subprocess.DEVNULL,
        start_new_session=(os.name == "posix"),
    )
    try:
        code, timed_out = proc.wait(timeout=timeout), False
    except subprocess.TimeoutExpired:
        _kill_group(proc)
        proc.wait()
        code, timed_out = proc.returncode, True
    # Stop anything the script left in the background, so nothing still works
    # in the folder once the hook is recorded as done.
    if os.name == "posix":
        _kill_group(proc)
    return code, timed_out


def _open_log(path):
    if not path:
        return None
    try:
        return open(path, "a")
    except OSError:
        logger.exception("Cannot open job log %s for hooks", path)
        return None


def _record(job, event, outcome):
    try:
        Audition(
            operation="Ran {} hook ({})".format(event, outcome)[:50],
            related_job=job,
            job_name=job.job_name or "",
            job_ver=job.version,
            prev_par=job.parameter or "",
            new_par=job.parameter or "",
            prev_input=job.input_file or "",
            current_input=job.input_file or "",
            protocol=(job.protocol.name if job.protocol_id else "")[:100],
            protocol_ver=job.protocol_ver or "",
            resume_point=job.resume,
            user=job.user,
        ).save()
    except Exception:
        logger.exception("Failed to record %s hook for job %s", event, job.id)


def run_job_hooks(job_id, settings):
    """Claim and run the hooks a terminal job owes. Returns the events run."""
    status = claim_hooks(job_id)
    if status is None:
        return []
    return run_claimed_hooks(job_id, status, settings)


def run_claimed_hooks(job_id, status, settings):
    """Run hooks this caller claimed at ``status``, then release the claim."""
    try:
        return _run_hooks(job_id, status, settings)
    finally:
        try:
            release_hooks(job_id)
        except Exception:
            logger.exception("Failed to release hooks of job %s", job_id)


def _run_hooks(job_id, status, settings):
    job = Job.objects.select_related("protocol", "user").filter(pk=job_id).first()
    if job is None or not job.protocol_id:
        return []
    hooks = protocol_hooks(job.protocol)
    array_parent = job.is_executable == 0
    events = events_for(hooks, status, array_parent=array_parent)
    if not events:
        return []
    status_name = STATUS_NAMES.get(status, str(status))
    folder = result_folder(job)
    if folder is None:
        logger.warning("Job %s has no result folder; skipping its hooks", job_id)
        return []
    log_dir = ((settings or {}).get("env") or {}).get("log") or ""
    out = _open_log(os.path.join(log_dir, "{}.log".format(job_id)) if log_dir else "")
    err = _open_log(os.path.join(log_dir, "{}.err".format(job_id)) if log_dir else "")
    counts = _array_counts(job) if array_parent else None
    timeout = hook_timeout(hooks)
    ran = []
    try:
        for event, script in events:
            text = render_script(script, job, folder, status_name, settings)
            env = hook_environment(job, folder, event, status_name, counts)
            if out is not None:
                out.write("\n[BioQueue] Running {} hook (job {}).\n".format(event, status_name))
                out.flush()
            try:
                code, timed_out = execute(
                    text, folder, env, timeout,
                    out if out is not None else subprocess.DEVNULL,
                    err if err is not None else subprocess.DEVNULL,
                )
            except OSError as exc:
                logger.exception("Could not start %s hook for job %s", event, job_id)
                code, timed_out = None, False
                if err is not None:
                    err.write("[BioQueue] Could not start {} hook: {}\n".format(event, exc))
                    err.flush()
            if timed_out:
                outcome = "timed out after {}s".format(timeout)
            elif code is None:
                outcome = "did not start"
            else:
                outcome = "exit {}".format(code)
            if code != 0 or timed_out:
                logger.warning("%s hook for job %s: %s", event, job_id, outcome)
            else:
                logger.info("%s hook for job %s: %s", event, job_id, outcome)
            if out is not None:
                out.write("[BioQueue] {} hook: {}.\n".format(event, outcome))
                out.flush()
            _record(job, event, outcome)
            ran.append((event, outcome))
    finally:
        for handle in (out, err):
            if handle is not None:
                handle.close()
    return ran


class HookRunner:
    """Claims hooks and runs them on a small pool of background threads."""

    def __init__(self, settings_getter, max_parallel=MAX_PARALLEL_HOOKS):
        self._settings_getter = settings_getter
        self._max_parallel = max_parallel
        self._queue = queue.Queue()
        self._lock = threading.Lock()
        self._in_flight = set()
        # Ids asked for again while a claim on them was in progress.
        self._recheck = set()
        self._threads = []

    def in_flight(self):
        with self._lock:
            return set(self._in_flight)

    def schedule(self, job_id):
        """Claim ``job_id``'s hooks if it owes any, and queue them to run.

        Returns True when claimed. Never raises.
        """
        if not isinstance(job_id, int) or isinstance(job_id, bool):
            return False
        # Mark the id before the claim, so recovery never sees a RUNNING row
        # this runner holds without the id in the in-flight set.
        with self._lock:
            if job_id in self._in_flight:
                # Another thread is claiming or running it. If its claim
                # fails, it tries once more: the state may have changed since
                # (e.g. the last task of an array released its hooks).
                self._recheck.add(job_id)
                return False
            self._in_flight.add(job_id)
            self._recheck.discard(job_id)
        while True:
            try:
                status = claim_hooks(job_id)
            except Exception:
                logger.exception("Failed to claim hooks for job %s", job_id)
                status = None
            if status is not None:
                break
            with self._lock:
                if job_id in self._recheck:
                    self._recheck.discard(job_id)
                    continue
                self._in_flight.discard(job_id)
            return False
        try:
            self._dispatch(job_id, status)
        except Exception:
            logger.exception("Could not queue hooks for job %s; leaving them for a later sweep", job_id)
            try:
                Job.objects.filter(pk=job_id, hooks_state=HookState.RUNNING).update(
                    hooks_state=HookState.PENDING
                )
            except Exception:
                logger.exception("Failed to return the hooks claim of job %s", job_id)
            with self._lock:
                self._in_flight.discard(job_id)
            return False
        return True

    def _dispatch(self, job_id, status):
        self._ensure_threads()
        self._queue.put((job_id, status))

    def _ensure_threads(self):
        with self._lock:
            self._threads = [t for t in self._threads if t.is_alive()]
            while len(self._threads) < self._max_parallel:
                thread = threading.Thread(
                    target=self._loop, name="bq-hooks-{}".format(len(self._threads)), daemon=True
                )
                thread.start()
                self._threads.append(thread)

    def _loop(self):
        while True:
            job_id, status = self._queue.get()
            try:
                close_old_connections()
                self._execute(job_id, status)
            except Exception:
                logger.exception("Hooks for job %s failed", job_id)
            finally:
                self._queue.task_done()
                try:
                    connection.close()
                except Exception:
                    pass

    def _execute(self, job_id, status):
        """Run claimed hooks, then the array parent's if this was its last task."""
        try:
            run_claimed_hooks(job_id, status, self._settings_getter())
        finally:
            with self._lock:
                self._in_flight.discard(job_id)
                self._recheck.discard(job_id)
        parent_id = Job.objects.filter(pk=job_id).values_list("parent_job_id", flat=True).first()
        if parent_id:
            self.schedule(parent_id)

    def join(self):
        """Wait until every queued hook has run (tests, shutdown)."""
        self._queue.join()

    def recover(self, queryset_filter=None):
        """Free RUNNING hooks of this runner that no thread here holds."""
        try:
            qs = Job.objects.filter(hooks_state=HookState.RUNNING)
            if queryset_filter is not None:
                qs = queryset_filter(qs)
            running = set(qs.values_list("id", flat=True))
            # Read the in-flight set after the query (see schedule()).
            stale = running - self.in_flight()
            if stale:
                logger.warning("Hooks of jobs %s did not finish (worker restart?); not retrying", sorted(stale))
                Job.objects.filter(id__in=stale, hooks_state=HookState.RUNNING).update(
                    hooks_state=HookState.NONE
                )
            return sorted(stale)
        except Exception:
            logger.exception("Failed to recover unfinished hooks")
            return []

    def sweep(self, queryset_filter=None, exclude_ids=()):
        """Recover abandoned claims, then claim hooks no thread here picked up.

        ``queryset_filter`` narrows the rows to this worker's runner.
        """
        self.recover(queryset_filter)
        try:
            cutoff = timezone.now() - timedelta(seconds=SWEEP_GRACE_SECONDS)
            qs = Job.objects.filter(
                hooks_state=HookState.PENDING, status__in=TERMINAL_STATUSES, update_time__lte=cutoff
            )
            if queryset_filter is not None:
                qs = queryset_filter(qs)
            if exclude_ids:
                qs = qs.exclude(id__in=list(exclude_ids))
            ids = list(qs.order_by("id").values_list("id", flat=True)[:SWEEP_BATCH])
        except Exception:
            logger.exception("Failed to look for pending hooks")
            return []
        return [job_id for job_id in ids if self.schedule(job_id)]
