import json

from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse

from QueueDB.models import JobStatus, ProtocolList, Step, _recompute_protocol_ver
from QueueDB.protocol_hooks import (
    DEFAULT_TIMEOUT,
    ProtocolHookError,
    events_for,
    load_hooks,
    normalize_hooks,
)
from ui.services import compute_step_hash, update_protocol_hooks
from ui.tests import Ui3TestCase


class NormalizeHooksTests(Ui3TestCase):
    def test_empty_hooks_store_nothing(self):
        self.assertEqual(normalize_hooks(None), "")
        self.assertEqual(normalize_hooks(""), "")
        self.assertEqual(normalize_hooks({"on_success": "  ", "timeout": 30}), "")

    def test_canonical_json_drops_blank_hooks_and_default_timeout(self):
        stored = normalize_hooks({"always": "rm -rf tmp\r\n", "on_failure": "", "timeout": str(DEFAULT_TIMEOUT)})
        self.assertEqual(stored, '{"always":"rm -rf tmp\\n"}')
        self.assertEqual(json.loads(normalize_hooks({"always": "x", "timeout": "30"}))["timeout"], 30)

    def test_rejects_bad_input(self):
        for bad in ("[1]", "not json", {"on_finish": "x"}, {"always": 3}, {"always": "x", "timeout": 0},
                    {"always": "x", "timeout": "soon"}, {"always": "x", "timeout": True},
                    {"always": "echo a\x00b"}):
            with self.assertRaises(ProtocolHookError, msg=repr(bad)):
                normalize_hooks(bad)

    def test_events_for_each_outcome(self):
        hooks = {"on_success": "s", "on_failure": "f", "always": "a", "on_array_done": "d"}
        self.assertEqual([e for e, _ in events_for(hooks, JobStatus.FINISHED)], ["on_success", "always"])
        self.assertEqual([e for e, _ in events_for(hooks, JobStatus.WRONG)], ["on_failure", "always"])
        self.assertEqual([e for e, _ in events_for(hooks, JobStatus.INTERRUPTED)], ["always"])
        self.assertEqual(events_for(hooks, JobStatus.RUNNING), [])
        self.assertEqual([e for e, _ in events_for(hooks, JobStatus.WRONG, array_parent=True)], ["on_array_done"])
        self.assertEqual(load_hooks("{broken"), {})


class ProtocolHooksPageTests(Ui3TestCase):
    def _post(self, pk, htmx=True, **values):
        extra = {"HTTP_HX_REQUEST": "true"} if htmx else {}
        return self.client.post(reverse("ui3:protocol_hooks_update", args=[pk]), values, **extra)

    def test_detail_shows_hooks_form_to_owner(self):
        self.login()
        page = self.client.get(reverse("ui3:protocol_detail", args=[self.protocol.id]))
        self.assertContains(page, "Post-finish hooks")
        self.assertContains(page, reverse("ui3:protocol_hooks_update", args=[self.protocol.id]))

    def test_panel_follows_shortcuts_and_starts_collapsed(self):
        self.protocol.hooks = '{"always":"cleanup.sh"}'
        self.protocol.save(update_fields=["hooks"])
        self.login()
        html = self.client.get(reverse("ui3:protocol_detail", args=[self.protocol.id])).content.decode()
        self.assertLess(html.index('id="protocol-shortcuts"'), html.index('id="protocol-hooks"'))
        for panel in ("protocol-shortcuts", "protocol-hooks"):
            tag = html[html.index('<details id="{}"'.format(panel)):]
            tag = tag[: tag.index(">")]
            self.assertIn('class="tpl-entry"', tag)
            self.assertIn("data-remember-open=", tag)
            self.assertNotIn(" open", tag)

    def test_save_and_clear_hooks_htmx(self):
        self.login()
        response = self._post(self.protocol.id, always="rm -rf scratch/", timeout="120")
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Hooks saved.")
        self.assertContains(response, "rm -rf scratch/")
        self.protocol.refresh_from_db()
        self.assertEqual(load_hooks(self.protocol.hooks), {"always": "rm -rf scratch/", "timeout": 120})

        cleared = self._post(self.protocol.id, always="", timeout="120")
        self.assertEqual(cleared.status_code, 200)
        self.protocol.refresh_from_db()
        self.assertEqual(self.protocol.hooks, "")

    def test_full_page_post_redirects(self):
        self.login()
        response = self._post(self.protocol.id, htmx=False, on_success="echo ok")
        self.assertEqual(response.status_code, 302)
        self.assertIn("select={}".format(self.protocol.id), response["Location"])

    def test_invalid_hooks_are_rejected(self):
        self.login()
        response = self._post(self.protocol.id, always="x", timeout="-1")
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response["HX-Retarget"], "#toast-root")
        self.assertContains(response, "Hook timeout must be between", status_code=400)
        self.protocol.refresh_from_db()
        self.assertEqual(self.protocol.hooks, "")
        full = self._post(self.protocol.id, htmx=False, always="x", timeout="-1")
        self.assertEqual(full.status_code, 400)

    def test_cannot_edit_hooks_of_other_users_or_public_protocols(self):
        self.login()
        response = self._post(self.other_protocol.id, always="rm -rf /tmp/x")
        self.assertEqual(response.status_code, 403)
        self.other_protocol.refresh_from_db()
        self.assertEqual(self.other_protocol.hooks, "")
        public = ProtocolList.objects.create(name="public", user=None, ver="p")
        self.assertEqual(self._post(public.id, always="x").status_code, 403)

    def test_requires_login(self):
        response = self._post(self.protocol.id, always="x", htmx=False)
        self.assertNotEqual(response.status_code, 200)
        self.protocol.refresh_from_db()
        self.assertEqual(self.protocol.hooks, "")

    def test_read_only_view_shows_hooks(self):
        public = ProtocolList.objects.create(name="public", user=None, ver="p", hooks='{"always":"cleanup.sh"}')
        self.login()
        page = self.client.get(reverse("ui3:protocol_detail", args=[public.id]))
        self.assertContains(page, "cleanup.sh")
        self.assertNotContains(page, reverse("ui3:protocol_hooks_update", args=[public.id]))


class ProtocolHooksCarryOverTests(Ui3TestCase):
    def setUp(self):
        super().setUp()
        Step.objects.create(
            parent=self.protocol, software="echo", parameter="hi", step_order=1,
            hash=compute_step_hash("echo", "hi"), user=self.user,
        )
        _recompute_protocol_ver(self.protocol)
        self.protocol.refresh_from_db()

    def test_hooks_change_the_protocol_version(self):
        before = self.protocol.ver
        update_protocol_hooks(self.protocol, {"always": "rm -rf tmp"})
        self.protocol.refresh_from_db()
        self.assertNotEqual(self.protocol.ver, before)
        update_protocol_hooks(self.protocol, {"always": ""})
        self.protocol.refresh_from_db()
        self.assertEqual(self.protocol.ver, before)

    def test_export_import_roundtrip_keeps_hooks(self):
        update_protocol_hooks(self.protocol, {"on_failure": "rm -rf work", "timeout": "60"})
        self.login()
        exported = json.loads(self.client.get(reverse("ui3:protocol_export", args=[self.protocol.id])).content)
        self.assertEqual(exported["hooks"], {"on_failure": "rm -rf work", "timeout": 60})
        exported["name"] = "Imported with hooks"
        self.client.post(
            reverse("ui3:protocol_import"),
            {"file": SimpleUploadedFile("p.json", json.dumps(exported).encode(), content_type="application/json")},
        )
        imported = ProtocolList.objects.get(name="Imported with hooks", user=self.user)
        self.assertEqual(load_hooks(imported.hooks), {"on_failure": "rm -rf work", "timeout": 60})
        self.protocol.refresh_from_db()
        self.assertEqual(imported.ver, self.protocol.ver)

    def test_export_without_hooks_has_no_hooks_key(self):
        self.login()
        exported = json.loads(self.client.get(reverse("ui3:protocol_export", args=[self.protocol.id])).content)
        self.assertNotIn("hooks", exported)

    def test_import_rejects_invalid_hooks(self):
        self.login()
        payload = {"name": "bad hooks", "step": [{"software": "echo", "parameter": "x"}], "hooks": {"later": "x"}}
        self.client.post(
            reverse("ui3:protocol_import"),
            {"file": SimpleUploadedFile("p.json", json.dumps(payload).encode(), content_type="application/json")},
        )
        self.assertFalse(ProtocolList.objects.filter(name="bad hooks").exists())

    def test_clone_copies_hooks(self):
        update_protocol_hooks(self.protocol, {"always": "rm -rf tmp"})
        self.login()
        self.client.post(reverse("ui3:protocol_clone", args=[self.protocol.id]), {"name": "copy"})
        self.assertEqual(ProtocolList.objects.get(name="copy").hooks, self.protocol.hooks)


class HooksRunningJobActionTests(Ui3TestCase):
    def test_rerun_and_delete_wait_for_running_hooks(self):
        from QueueDB.models import HookState, Job
        from ui.services import JobActionError, delete_job, requeue_job

        job = self.make_job(status=JobStatus.WRONG)
        Job.objects.filter(pk=job.id).update(hooks_state=HookState.RUNNING)
        for action in (lambda: requeue_job(job, "resume"), lambda: requeue_job(job, "clean"), lambda: delete_job(job)):
            with self.assertRaises(JobActionError) as caught:
                action()
            self.assertEqual(caught.exception.code, "live")
            self.assertIn("Post-finish hooks are still running", str(caught.exception))
        job.refresh_from_db()
        self.assertEqual(job.status, JobStatus.WRONG)

        Job.objects.filter(pk=job.id).update(hooks_state=HookState.NONE)
        requeue_job(job, "resume")
        job.refresh_from_db()
        self.assertEqual(job.status, JobStatus.WAITING)

    def test_array_rerun_waits_for_a_task_running_hooks(self):
        from QueueDB.models import HookState, Job
        from ui.services import JobActionError, requeue_job

        parent = self.make_job(status=JobStatus.FINISHED, is_executable=0)
        self.make_job(status=JobStatus.FINISHED, parent_job=parent, hooks_state=HookState.RUNNING)
        with self.assertRaises(JobActionError):
            requeue_job(parent, "insitu")
        self.assertEqual(Job.objects.get(pk=parent.id).status, JobStatus.FINISHED)

    def test_rerun_endpoint_reports_running_hooks(self):
        from QueueDB.models import HookState, Job

        job = self.make_job(status=JobStatus.WRONG)
        Job.objects.filter(pk=job.id).update(hooks_state=HookState.RUNNING)
        self.login()
        response = self.client.post(reverse("ui3:job_rerun", args=[job.id]), HTTP_HX_REQUEST="true")
        self.assertIn("Post-finish hooks are still running", response.content.decode())
        self.assertEqual(Job.objects.get(pk=job.id).status, JobStatus.WRONG)

    def test_task_actions_wait_for_the_array_hook(self):
        from QueueDB.models import HookState, Job
        from ui.services import JobActionError, ensure_job_not_live, migrate_jobs, requeue_job

        parent = self.make_job(status=JobStatus.WRONG, is_executable=0, hooks_state=HookState.RUNNING)
        task = self.make_job(status=JobStatus.WRONG, parent_job=parent)
        for action in (lambda: requeue_job(task, "resume"), lambda: ensure_job_not_live(task, action="purge")):
            with self.assertRaises(JobActionError) as caught:
                action()
            self.assertIn("Post-finish hooks are still running", str(caught.exception))
        self.assertEqual(Job.objects.get(pk=task.id).status, JobStatus.WRONG)
        rows = migrate_jobs(self.user, self.other, job_ids=[task.id], move_files=False, dry_run=True)
        self.assertIn("Post-finish hooks are still running", str(rows))

    def test_rerun_and_delete_drop_hooks_still_owed(self):
        from QueueDB.models import HookState, Job
        from ui.services import delete_job, ensure_job_not_live, requeue_job

        # A claim can no longer start under the action: the owed hooks are gone.
        rerun = self.make_job(status=JobStatus.FINISHED, hooks_state=HookState.PENDING)
        requeue_job(rerun, "clean")
        self.assertEqual(Job.objects.get(pk=rerun.id).hooks_state, HookState.NONE)
        purged = self.make_job(status=JobStatus.FINISHED, hooks_state=HookState.PENDING)
        ensure_job_not_live(purged, action="purge")
        self.assertEqual(Job.objects.get(pk=purged.id).hooks_state, HookState.NONE)
        deleted = self.make_job(status=JobStatus.WRONG, hooks_state=HookState.PENDING)
        self.assertTrue(delete_job(deleted))
        self.assertFalse(Job.objects.filter(pk=deleted.id).exists())

    def test_a_refused_action_keeps_hooks_still_owed(self):
        from QueueDB.models import HookState, Job
        from ui.services import JobActionError, requeue_job

        parent = self.make_job(status=JobStatus.FINISHED, is_executable=0)
        owed = self.make_job(status=JobStatus.FINISHED, parent_job=parent, hooks_state=HookState.PENDING)
        self.make_job(status=JobStatus.FINISHED, parent_job=parent, hooks_state=HookState.RUNNING)
        with self.assertRaises(JobActionError):
            requeue_job(parent, "insitu")
        self.assertEqual(Job.objects.get(pk=owed.id).hooks_state, HookState.PENDING)

    def test_moving_a_job_drops_hooks_still_owed(self):
        from QueueDB.models import HookState, Job
        from ui.services import migrate_jobs

        job = self.make_job(status=JobStatus.FINISHED, hooks_state=HookState.PENDING)
        migrate_jobs(self.user, self.other, job_ids=[job.id], move_files=False)
        moved = Job.objects.get(pk=job.id)
        self.assertEqual(moved.user_id, self.other.id)
        self.assertEqual(moved.hooks_state, HookState.NONE)
