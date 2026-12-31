"""Protocol post-finish hooks run by the worker."""

import json
import os
import shutil
import signal
import tempfile
import time
import unittest
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

from worker.tests.harness import setup_django

_DJANGO_OK, _DJANGO_ERR = setup_django()

if _DJANGO_OK:
    try:
        from django.test import TestCase
        from django.utils import timezone

        from QueueDB.models import Audition, HookState, Job, JobStatus, Reference
        from worker.queue import hooks as hook_mod
        from worker.queue.job_queue import JobQueue
        from worker.testing import disable_ml_collector, seed_echo_job, worker_settings
    except Exception as _import_err:  # pragma: no cover - env-specific
        _DJANGO_OK, _DJANGO_ERR = False, _import_err
        TestCase = unittest.TestCase  # type: ignore
else:
    TestCase = unittest.TestCase  # type: ignore


class HookTests(TestCase):
    def setUp(self):
        if not _DJANGO_OK:
            self.skipTest("worker django deps unavailable: %s" % _DJANGO_ERR)
        self.tmp = tempfile.mkdtemp(prefix="worker-hooks-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.log_dir = Path(self.tmp) / "log"
        self.log_dir.mkdir()
        self.settings = worker_settings(self.tmp, str(self.log_dir))

    def _queue(self):
        queue = JobQueue(
            max_job=4,
            cpu_pool=10000,
            memory_pool=10 * 1024 ** 3,
            disk_pool=10 * 1024 ** 3,
            work_dir=self.tmp,
            settings=self.settings,
            n_retries=1,
        )
        # Threads would use another database connection than the test's.
        queue._hooks._dispatch = queue._hooks._execute
        return queue

    def _state(self, job):
        return Job.objects.get(pk=job.id).hooks_state

    def _set_hooks(self, job, **hooks):
        job.protocol.hooks = json.dumps(hooks)
        job.protocol.save(update_fields=["hooks"])

    def _ended_job(self, status, name="ended", **hooks):
        """A job whose run ended at ``status`` and owes hooks."""
        job = seed_echo_job(self.tmp, job_name=name)
        self._set_hooks(job, **hooks)
        job.result = "{}v1".format(job.id)
        job.status = status
        job.save()
        Job.objects.filter(pk=job.id).update(hooks_state=HookState.PENDING)
        os.makedirs(self._folder(job), exist_ok=True)
        return job

    def _folder(self, job):
        return os.path.join(self.tmp, str(job.user_id), job.result)

    def _read(self, job, name):
        with open(os.path.join(self._folder(job), name)) as fh:
            return fh.read().strip()

    def _exists(self, job, name):
        return os.path.exists(os.path.join(self._folder(job), name))

    def test_finished_run_runs_success_then_always_in_result_folder(self):
        job = seed_echo_job(self.tmp, job_name="echo-job")
        self._set_hooks(
            job,
            on_success='echo "$BIOQ_HOOK_EVENT $BIOQ_JOB_STATUS {{JobStatus}} {{Job}}" > success.txt',
            on_failure="touch failure.txt",
            always='echo "$BIOQ_HOOK_EVENT" > always.txt; test "$PWD" = "$BIOQ_RESULT_DIR" && touch cwd-ok',
        )
        queue = self._queue()
        with patch("worker.queue.job_queue.notify_job"):
            queue.fetch_jobs()
            self.assertEqual(self._state(job), HookState.PENDING)
            task = queue.queued_jobs_snapshot()[job.id]
            disable_ml_collector(task)
            queue.run_step(task)
        job.refresh_from_db()
        self.assertEqual(job.status, JobStatus.FINISHED)
        self.assertEqual(job.hooks_state, HookState.NONE)
        self.assertEqual(self._read(job, "success.txt"), "on_success finished finished {}".format(job.id))
        self.assertEqual(self._read(job, "always.txt"), "always")
        self.assertTrue(self._exists(job, "cwd-ok"))
        self.assertFalse(self._exists(job, "failure.txt"))
        operations = list(
            Audition.objects.filter(related_job=job, operation__startswith="Ran ").values_list("operation", flat=True)
        )
        self.assertEqual(operations, ["Ran on_success hook (exit 0)", "Ran always hook (exit 0)"])
        log = (self.log_dir / "{}.log".format(job.id)).read_text()
        self.assertIn("[BioQueue] Running on_success hook (job finished).", log)

    def test_failed_run_runs_failure_then_always(self):
        job = self._ended_job(
            JobStatus.WRONG, on_success="touch success.txt", on_failure="touch failure.txt", always="touch always.txt"
        )
        ran = hook_mod.run_job_hooks(job.id, self.settings)
        self.assertEqual([event for event, _ in ran], ["on_failure", "always"])
        self.assertTrue(self._exists(job, "failure.txt"))
        self.assertTrue(self._exists(job, "always.txt"))
        self.assertFalse(self._exists(job, "success.txt"))

    def test_interrupted_run_runs_only_always(self):
        job = self._ended_job(
            JobStatus.INTERRUPTED, on_success="touch s", on_failure="touch f", always="echo $BIOQ_JOB_STATUS > a"
        )
        ran = hook_mod.run_job_hooks(job.id, self.settings)
        self.assertEqual([event for event, _ in ran], ["always"])
        self.assertEqual(self._read(job, "a"), "interrupted")

    def test_hooks_run_once(self):
        job = self._ended_job(JobStatus.FINISHED, on_success="echo x >> count.txt")
        hook_mod.run_job_hooks(job.id, self.settings)
        self.assertEqual(hook_mod.run_job_hooks(job.id, self.settings), [])
        self.assertEqual(self._read(job, "count.txt"), "x")

    def test_running_job_does_not_run_hooks(self):
        job = self._ended_job(JobStatus.RUNNING, always="touch a")
        self.assertEqual(hook_mod.run_job_hooks(job.id, self.settings), [])
        self.assertEqual(self._state(job), HookState.PENDING)

    def test_failing_hook_keeps_job_status(self):
        job = self._ended_job(JobStatus.FINISHED, on_success="exit 3", always="touch a")
        ran = hook_mod.run_job_hooks(job.id, self.settings)
        self.assertEqual(ran, [("on_success", "exit 3"), ("always", "exit 0")])
        job.refresh_from_db()
        self.assertEqual(job.status, JobStatus.FINISHED)
        self.assertTrue(Audition.objects.filter(related_job=job, operation="Ran on_success hook (exit 3)").exists())

    def _assert_stopped(self, pid):
        """``pid`` exits soon (a zombie waiting for its new parent counts)."""
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return
            try:
                with open("/proc/{}/stat".format(pid)) as fh:
                    if fh.read().rsplit(")", 1)[1].split()[0] == "Z":
                        return
            except OSError:
                return
            time.sleep(0.05)
        os.kill(pid, signal.SIGKILL)
        self.fail("process {} still runs".format(pid))

    @unittest.skipUnless(os.name == "posix", "process groups are POSIX")
    def test_hook_timeout_kills_the_script_and_its_children(self):
        # The sleep is a child of bash, so killing only bash would leave it.
        job = self._ended_job(JobStatus.FINISHED, on_success="sleep 30 & echo $! > pid; wait", timeout=1)
        started = timezone.now()
        ran = hook_mod.run_job_hooks(job.id, self.settings)
        self.assertLess((timezone.now() - started).total_seconds(), 15)
        self.assertEqual(ran, [("on_success", "timed out after 1s")])
        self._assert_stopped(int(self._read(job, "pid")))

    @unittest.skipUnless(os.name == "posix", "process groups are POSIX")
    def test_background_work_stops_when_the_hook_ends(self):
        job = self._ended_job(JobStatus.FINISHED, on_success="sleep 30 & echo $! > pid")
        ran = hook_mod.run_job_hooks(job.id, self.settings)
        self.assertEqual(ran, [("on_success", "exit 0")])
        self._assert_stopped(int(self._read(job, "pid")))

    def test_hooks_see_parameters_and_references(self):
        job = self._ended_job(JobStatus.FINISHED, on_success="echo {{Sample}} {{GENOME}} {{Missing||none}} > p")
        job.parameter = "Sample=s1;"
        job.save(update_fields=["parameter"])
        Reference.objects.create(name="GENOME", path="/ref/hg38.fa", user=job.user)
        hook_mod.run_job_hooks(job.id, self.settings)
        self.assertEqual(self._read(job, "p"), "s1 /ref/hg38.fa none")

    def test_missing_result_folder_skips_hooks(self):
        job = self._ended_job(JobStatus.FINISHED, on_success="touch s")
        shutil.rmtree(self._folder(job))
        self.assertEqual(hook_mod.run_job_hooks(job.id, self.settings), [])

    def test_crash_recovery_skips_hooks(self):
        job = seed_echo_job(self.tmp, job_name="orphaned")
        self._set_hooks(job, always="touch a")
        job.status = JobStatus.RUNNING
        job.save()
        Job.objects.filter(pk=job.id).update(hooks_state=HookState.PENDING)
        queue = self._queue()
        with patch("worker.queue.job_queue.notify_job"):
            queue.clean_dead_jobs()
        job.refresh_from_db()
        self.assertEqual(job.status, JobStatus.WRONG)
        self.assertEqual(job.hooks_state, HookState.NONE)

    def test_claim_without_hooks_arms_nothing(self):
        job = seed_echo_job(self.tmp, job_name="plain")
        queue = self._queue()
        with patch("worker.queue.job_queue.notify_job"):
            queue.fetch_jobs()
        self.assertEqual(self._state(job), HookState.NONE)

    def test_sweep_waits_for_the_grace_period(self):
        job = self._ended_job(JobStatus.INTERRUPTED, always="touch a")
        queue = self._queue()
        self.assertEqual(queue.run_pending_hooks(), [])
        self.assertFalse(self._exists(job, "a"))
        Job.objects.filter(pk=job.id).update(
            update_time=timezone.now() - timedelta(seconds=hook_mod.SWEEP_GRACE_SECONDS + 5)
        )
        self.assertEqual(queue.run_pending_hooks(), [job.id])
        self.assertTrue(self._exists(job, "a"))

    def test_array_done_runs_once_on_the_parent_with_counts(self):
        child = seed_echo_job(self.tmp, job_name="task-0")
        protocol = child.protocol
        self._set_hooks(child, on_array_done="env | grep ^BIOQ_ARRAY_ | sort > counts.txt", on_success="touch child-hook")
        parent = Job.objects.create(
            user=child.user, protocol=protocol, job_name="array", run_dir=self.tmp,
            input_file=";", parameter=";", is_executable=0, status=JobStatus.WAITING, protocol_ver="test",
        )
        parent.result = "{}v0".format(parent.id)
        parent.save(update_fields=["result"])
        os.makedirs(self._folder(parent), exist_ok=True)
        child.parent_job = parent
        child.array_setting = "0"
        child.save()
        Job.objects.create(
            user=child.user, protocol=protocol, job_name="task-1", run_dir=self.tmp,
            parent_job=parent, array_setting="1", status=JobStatus.WRONG, protocol_ver="test",
        )
        hook_mod.arm_hooks(Job.objects.get(pk=child.id))
        self.assertEqual(self._state(parent), HookState.PENDING)
        # Not done while a task is still open.
        Job.objects.filter(pk=parent.id).update(status=JobStatus.RUNNING)
        self.assertEqual(hook_mod.run_job_hooks(parent.id, self.settings), [])
        Job.objects.filter(pk=child.id).update(status=JobStatus.FINISHED, hooks_state=HookState.NONE)
        Job.objects.filter(pk=parent.id).update(status=JobStatus.WRONG)
        ran = hook_mod.run_job_hooks(parent.id, self.settings)
        self.assertEqual([event for event, _ in ran], ["on_array_done"])
        self.assertEqual(
            self._read(parent, "counts.txt").splitlines(),
            ["BIOQ_ARRAY_FAILED=1", "BIOQ_ARRAY_FINISHED=1", "BIOQ_ARRAY_INTERRUPTED=0", "BIOQ_ARRAY_TOTAL=2"],
        )
        # Job hooks never run on the parent itself.
        self.assertFalse(self._exists(parent, "child-hook"))
        self.assertEqual(hook_mod.run_job_hooks(parent.id, self.settings), [])

    def test_job_with_running_hooks_is_not_claimed(self):
        job = seed_echo_job(self.tmp, job_name="busy")
        Job.objects.filter(pk=job.id).update(hooks_state=HookState.RUNNING)
        queue = self._queue()
        with patch("worker.queue.job_queue.notify_job"):
            queue.fetch_jobs()
        self.assertEqual(Job.objects.get(pk=job.id).status, JobStatus.WAITING)
        Job.objects.filter(pk=job.id).update(hooks_state=HookState.NONE)
        with patch("worker.queue.job_queue.notify_job"):
            queue.fetch_jobs()
        self.assertEqual(Job.objects.get(pk=job.id).status, JobStatus.RUNNING)

    def test_hooks_run_for_the_status_claimed(self):
        job = self._ended_job(JobStatus.FINISHED, on_success="touch s", on_failure="touch f")
        status = hook_mod.claim_hooks(job.id)
        self.assertEqual(status, JobStatus.FINISHED)
        self.assertEqual(self._state(job), HookState.RUNNING)
        # The row changes after the claim; the claimed status still decides.
        Job.objects.filter(pk=job.id).update(status=JobStatus.WRONG)
        hook_mod.run_claimed_hooks(job.id, status, self.settings)
        self.assertTrue(self._exists(job, "s"))
        self.assertFalse(self._exists(job, "f"))
        self.assertEqual(self._state(job), HookState.NONE)

    def test_whole_row_save_keeps_the_hooks_state(self):
        job = self._ended_job(JobStatus.RUNNING, always="touch a")
        stale = Job.objects.get(pk=job.id)
        Job.objects.filter(pk=job.id).update(hooks_state=HookState.NONE)
        stale.job_name = "renamed"
        stale.save()
        fresh = Job.objects.get(pk=job.id)
        self.assertEqual(fresh.job_name, "renamed")
        self.assertEqual(fresh.hooks_state, HookState.NONE)

    def test_template_error_drops_hooks(self):
        from QueueDB.protocol_template import ProtocolTemplateError

        job = seed_echo_job(self.tmp, job_name="broken")
        self._set_hooks(job, on_failure="touch f")
        queue = self._queue()
        with patch.object(queue, "_parse_api_job", side_effect=ProtocolTemplateError("bad")), patch(
            "worker.queue.job_queue.notify_job"
        ):
            queue.fetch_jobs()
        self.assertEqual(Job.objects.get(pk=job.id).status, JobStatus.WRONG)
        self.assertEqual(self._state(job), HookState.NONE)

    def test_stop_before_the_first_step_drops_hooks(self):
        job = seed_echo_job(self.tmp, job_name="stopped-early")
        self._set_hooks(job, always="touch a")
        queue = self._queue()
        with patch("worker.queue.job_queue.notify_job"):
            queue.fetch_jobs()
            task = queue.queued_jobs_snapshot()[job.id]
            disable_ml_collector(task)
            Job.objects.filter(pk=job.id).update(status=JobStatus.INTERRUPTED)
            queue.run_step(task)
        self.assertEqual(self._state(job), HookState.NONE)
        self.assertFalse(self._exists(Job.objects.get(pk=job.id), "a"))

    def test_failed_input_check_drops_hooks(self):
        job = seed_echo_job(self.tmp, job_name="no-input", input_file="/nonexistent/reads.fq")
        self._set_hooks(job, on_failure="touch f")
        queue = self._queue()
        with patch("worker.queue.job_queue.notify_job"):
            queue.fetch_jobs()
            task = queue.queued_jobs_snapshot()[job.id]
            disable_ml_collector(task)
            queue.run_step(task)
        job.refresh_from_db()
        self.assertEqual(job.status, JobStatus.WRONG)
        self.assertEqual(job.hooks_state, HookState.NONE)
        self.assertFalse(self._exists(job, "f"))

    def test_recover_frees_hooks_no_thread_holds(self):
        job = self._ended_job(JobStatus.FINISHED, on_success="touch s")
        Job.objects.filter(pk=job.id).update(hooks_state=HookState.RUNNING)
        queue = self._queue()
        with queue._hooks._lock:
            queue._hooks._in_flight.add(job.id)
        self.assertEqual(queue._hooks.recover(), [])
        self.assertEqual(self._state(job), HookState.RUNNING)
        with queue._hooks._lock:
            queue._hooks._in_flight.discard(job.id)
        self.assertEqual(queue._hooks.recover(), [job.id])
        self.assertEqual(self._state(job), HookState.NONE)
        self.assertFalse(self._exists(job, "s"))

    def test_array_hook_waits_for_task_hooks_then_follows_the_last(self):
        first = seed_echo_job(self.tmp, job_name="task-0")
        protocol = first.protocol
        self._set_hooks(
            first,
            on_success="sleep 0.2; echo $BIOQ_ARRAY_INDEX > done.txt",
            on_array_done="cat */done.txt | sort > all.txt",
        )
        parent = Job.objects.create(
            user=first.user, protocol=protocol, job_name="array", run_dir=self.tmp, input_file=";",
            parameter=";", is_executable=0, status=JobStatus.FINISHED, protocol_ver="test",
        )
        parent.result = "{}v0".format(parent.id)
        parent.save(update_fields=["result"])
        tasks = [first]
        for index in (1,):
            tasks.append(Job.objects.create(
                user=first.user, protocol=protocol, job_name="task-%d" % index, run_dir=self.tmp,
                protocol_ver="test",
            ))
        for index, task in enumerate(tasks):
            Job.objects.filter(pk=task.id).update(
                parent_job=parent, array_setting=str(index), status=JobStatus.FINISHED,
                result="{}v0/{}".format(parent.id, index), hooks_state=HookState.PENDING,
            )
            os.makedirs(os.path.join(self.tmp, str(first.user_id), str(parent.id) + "v0", str(index)))
        Job.objects.filter(pk=parent.id).update(hooks_state=HookState.PENDING)
        queue = self._queue()
        # Tasks still owe hooks: the parent cannot be claimed yet.
        self.assertIsNone(hook_mod.claim_hooks(parent.id))
        self.assertTrue(queue._hooks.schedule(tasks[0].id))
        self.assertEqual(self._state(parent), HookState.PENDING)
        self.assertTrue(queue._hooks.schedule(tasks[1].id))
        # The last task's hooks started the parent's, after writing done.txt.
        self.assertEqual(self._state(parent), HookState.NONE)
        self.assertEqual(self._read(Job.objects.get(pk=parent.id), "all.txt").splitlines(), ["0", "1"])

    def _array_with_running_hook(self):
        task = seed_echo_job(self.tmp, job_name="task-0")
        parent = Job.objects.create(
            user=task.user, protocol=task.protocol, job_name="array", run_dir=self.tmp, input_file=";",
            parameter=";", is_executable=0, status=JobStatus.FINISHED, protocol_ver="test",
        )
        Job.objects.filter(pk=task.id).update(parent_job=parent, array_setting="0")
        Job.objects.filter(pk=parent.id).update(hooks_state=HookState.RUNNING)
        return task, parent

    def test_task_waits_while_its_array_hook_runs(self):
        task, parent = self._array_with_running_hook()
        queue = self._queue()
        with patch("worker.queue.job_queue.notify_job"):
            queue.fetch_jobs()
        self.assertEqual(Job.objects.get(pk=task.id).status, JobStatus.WAITING)
        Job.objects.filter(pk=parent.id).update(hooks_state=HookState.NONE)
        with patch("worker.queue.job_queue.notify_job"):
            queue.fetch_jobs()
        self.assertEqual(Job.objects.get(pk=task.id).status, JobStatus.RUNNING)

    def test_a_request_during_a_failed_claim_triggers_one_retry(self):
        job = self._ended_job(JobStatus.FINISHED, on_success="touch s")
        runner = self._queue()._hooks
        real_claim = hook_mod.claim_hooks
        calls = []

        def racing_claim(job_id):
            calls.append(job_id)
            if len(calls) == 1:
                # Another thread asks while this claim is in progress, then this claim fails.
                self.assertFalse(runner.schedule(job_id))
                return None
            return real_claim(job_id)

        with patch.object(hook_mod, "claim_hooks", side_effect=racing_claim):
            self.assertTrue(runner.schedule(job.id))
        self.assertEqual(calls, [job.id, job.id])
        self.assertTrue(self._exists(job, "s"))
        self.assertEqual(runner.in_flight(), set())

    def test_failed_dispatch_returns_the_claim(self):
        job = self._ended_job(JobStatus.FINISHED, on_success="touch s")
        runner = self._queue()._hooks
        with patch.object(runner, "_dispatch", side_effect=RuntimeError("can't start new thread")):
            self.assertFalse(runner.schedule(job.id))
        self.assertEqual(self._state(job), HookState.PENDING)
        self.assertEqual(runner.in_flight(), set())
        self.assertFalse(self._exists(job, "s"))

    def test_rerun_claimed_while_the_old_run_ends_keeps_its_hooks(self):
        job = seed_echo_job(self.tmp, job_name="quick-rerun")
        self._set_hooks(job, on_success="touch ran")
        queue = self._queue()
        sync = queue._sync_array_parent
        reran = []

        def rerun_after_finish(obj):
            # The old run has saved Finished but not reached its hooks yet.
            sync(obj)
            row = Job.objects.get(pk=job.id)
            if not reran and row.status == JobStatus.FINISHED:
                reran.append(True)
                Job.objects.filter(pk=job.id).update(hooks_state=HookState.NONE)
                row.rerun_job()
                queue.fetch_jobs()

        with patch("worker.queue.job_queue.notify_job"), patch.object(
            queue, "_sync_array_parent", side_effect=rerun_after_finish
        ):
            queue.fetch_jobs()
            task = queue.queued_jobs_snapshot()[job.id]
            disable_ml_collector(task)
            queue.run_step(task)
        self.assertTrue(reran)
        row = Job.objects.get(pk=job.id)
        self.assertEqual(row.status, JobStatus.RUNNING)
        self.assertEqual(row.hooks_state, HookState.PENDING)

    def test_an_old_run_that_never_started_leaves_a_rerun_armed(self):
        job = seed_echo_job(self.tmp, job_name="rerun-armed")
        self._set_hooks(job, always="touch a")
        Job.objects.filter(pk=job.id).update(status=JobStatus.RUNNING, hooks_state=HookState.PENDING)
        queue = self._queue()
        old_run = Job.objects.get(pk=job.id)
        queue._schedule_hooks(old_run)
        self.assertEqual(self._state(job), HookState.PENDING)

    def test_restart_while_waiting_for_resources_owes_no_hooks(self):
        job = seed_echo_job(self.tmp, job_name="resource-wait")
        self._set_hooks(job, always="touch a")
        with patch("worker.queue.job_queue.notify_job"):
            self._queue().fetch_jobs()
        Job.objects.filter(pk=job.id).update(status=JobStatus.RESOURCELOCK)
        restarted = self._queue()
        with patch("worker.queue.job_queue.notify_job"):
            restarted.clean_dead_jobs()
        row = Job.objects.get(pk=job.id)
        self.assertEqual(row.status, JobStatus.WAITING)
        self.assertEqual(row.hooks_state, HookState.NONE)
        # A Stop now must not run ``always`` from the sweep.
        with patch("QueueDB.notifications.notify_job"):
            row.terminate_job()
        Job.objects.filter(pk=job.id).update(update_time=timezone.now() - timedelta(seconds=300))
        restarted.run_pending_hooks()
        self.assertEqual(Audition.objects.filter(related_job=job, operation__startswith="Ran ").count(), 0)

    def test_unclaimed_job_owes_no_hooks(self):
        job = seed_echo_job(self.tmp, job_name="unclaimed")
        self._set_hooks(job, always="touch a")
        queue = self._queue()
        with patch("worker.queue.job_queue.notify_job"), patch.object(
            queue, "_parse_api_job", side_effect=RuntimeError("boom")
        ):
            queue.fetch_jobs()
        row = Job.objects.get(pk=job.id)
        self.assertEqual(row.status, JobStatus.WAITING)
        self.assertEqual(row.hooks_state, HookState.NONE)
