"""Cluster extras, Slurm script rendering, and GPU/array request merging."""
import base64
import os
import tempfile
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from worker.cluster_models import Slurm
from worker.queue.cluster_request import (
    build_cluster_request,
    resolve_cluster_type,
    walltime_to_seconds,
)
from worker.tests.harness import setup_django

_DJANGO_OK, _DJANGO_ERR = setup_django()

if _DJANGO_OK:
    from worker.cluster_support import _with_extras
    from worker.cluster_support import main as cluster_main
    from worker.queue.task import Task
else:
    _with_extras = None  # type: ignore
    cluster_main = None  # type: ignore
    Task = None  # type: ignore


class ClusterRequestTests(unittest.TestCase):
    def test_job_parameters_override_settings(self):
        job = SimpleNamespace(
            user_options={
                "ClusterGpus": "2",
                "ClusterPartition": "gpu",
                "ClusterTime": "4:00:00",
                "ClusterMem": "32G",
                "ClusterExclude": "node01",
                "ClusterExtra": "--constraint=volta",
            },
            db_obj=None,
            is_gpu_job=0,
        )
        step = SimpleNamespace(gpu_step=False)
        req = build_cluster_request(
            job,
            step,
            {"type": "Slurm", "gpus": "1", "partition": "cpu", "mem": "8G", "walltime": "1:00:00"},
            4,
            "8G",
            "8G",
            "cpu",
            "1:00:00",
        )
        extras = req["extras"]
        self.assertEqual(extras["gpus"], "2")
        self.assertEqual(extras["partition"], "gpu")
        self.assertEqual(req["walltime"], "4:00:00")
        self.assertEqual(req["mem"], "32G")
        self.assertEqual(extras["exclude"], "node01")
        self.assertEqual(extras["extra"], "--constraint=volta")

    def test_gpu_step_or_job_flag_requests_one_gpu(self):
        job = SimpleNamespace(
            user_options={},
            db_obj=SimpleNamespace(is_gpu_job=1, array_setting="", slave=None),
        )
        extras = build_cluster_request(job, SimpleNamespace(gpu_step=False), {}, 1, "1G", "1G", "", "")["extras"]
        self.assertEqual(extras["gpus"], "1")

        job = SimpleNamespace(user_options={}, db_obj=None, is_gpu_job=0)
        extras = build_cluster_request(job, SimpleNamespace(gpu_step=True), {}, 1, "1G", "1G", "", "")["extras"]
        self.assertEqual(extras["gpus"], "1")

    def test_array_setting_range_vs_sbatch_cli(self):
        job = SimpleNamespace(
            user_options={},
            db_obj=SimpleNamespace(array_setting="0-7", is_gpu_job=0, slave=None),
        )
        extras = build_cluster_request(job, SimpleNamespace(gpu_step=False), {}, 1, "", "", "", "")["extras"]
        self.assertEqual(extras["array"], "0-7")
        self.assertEqual(extras["sbatch_cli"], "")

        job = SimpleNamespace(
            user_options={},
            db_obj=SimpleNamespace(array_setting="--array=0-3 --nice=10", is_gpu_job=0, slave=None),
        )
        extras = build_cluster_request(job, SimpleNamespace(gpu_step=False), {}, 1, "", "", "", "")["extras"]
        self.assertEqual(extras["sbatch_cli"], "--array=0-3 --nice=10")

    def test_bioqueue_child_index_is_not_a_cluster_array(self):
        child = SimpleNamespace(
            user_options={},
            db_obj=SimpleNamespace(array_setting="4", is_gpu_job=0, slave=None, parent_job_id=9),
        )
        extras = build_cluster_request(child, SimpleNamespace(gpu_step=False), {}, 1, "", "", "", "")["extras"]
        self.assertEqual(extras["array"], "")
        self.assertEqual(extras["sbatch_cli"], "")

        ranged = SimpleNamespace(
            user_options={},
            db_obj=SimpleNamespace(array_setting="0-7", is_gpu_job=0, slave=None, parent_job_id=9),
        )
        extras = build_cluster_request(ranged, SimpleNamespace(gpu_step=False), {}, 1, "", "", "", "")["extras"]
        self.assertEqual(extras["array"], "0-7")

        plain = SimpleNamespace(
            user_options={},
            db_obj=SimpleNamespace(array_setting="4", is_gpu_job=0, slave=None, parent_job_id=None),
        )
        extras = build_cluster_request(plain, SimpleNamespace(gpu_step=False), {}, 1, "", "", "", "")["extras"]
        self.assertEqual(extras["array"], "4")

    def test_remote_from_slave(self):
        slave = SimpleNamespace(
            ssh_connection="cluster.example.edu",
            ssh_user="alice",
            ssh_key="/home/alice/.ssh/id_ed25519",
            cluster_manager_path="/opt/slurm/bin/",
        )
        job = SimpleNamespace(
            user_options={},
            db_obj=SimpleNamespace(slave=slave, is_gpu_job=0, array_setting=""),
        )
        extras = build_cluster_request(job, SimpleNamespace(gpu_step=False), {}, 1, "", "", "", "")["extras"]
        remote = extras["remote"]
        self.assertEqual(remote["host"], "cluster.example.edu")
        self.assertEqual(remote["user"], "alice")
        self.assertTrue(remote["scripts_dir"].endswith("bioqueue-scripts"))
        self.assertEqual(remote["bin_prefix"], "/opt/slurm/bin/")
        self.assertEqual(remote["result_root"], "/home/alice/workdir")
        self.assertEqual(extras["stage_in"], "0")

    def test_remote_request_carries_inputs_for_staging(self):
        job = SimpleNamespace(
            user_options={},
            job_input_files=["/data/input-a", "/data/input-b"],
            db_obj=SimpleNamespace(
                slave=SimpleNamespace(
                    ssh_connection="cluster.example.edu",
                    ssh_user="alice",
                    ssh_key="",
                    cluster_manager_path="",
                ),
                is_gpu_job=0,
                array_setting="",
            ),
        )
        extras = build_cluster_request(
            job, SimpleNamespace(gpu_step=False), {}, 1, "", "", "", ""
        )["extras"]
        self.assertEqual(
            extras["stage_inputs"], ["/data/input-a", "/data/input-b"]
        )

    def test_stage_inputs_expand_history_tokens(self):
        job = SimpleNamespace(
            user_options={},
            job_input_files=["{{History:12347-}}", "  ", "/data/plain"],
            db_obj=SimpleNamespace(slave=None, is_gpu_job=0, array_setting=""),
        )

        def fake_resolve(raw, _job):
            if "History" in raw:
                return "/results/12347v3/"
            return raw

        with patch("worker.queue.input_check.resolve_input_entry", side_effect=fake_resolve):
            extras = build_cluster_request(
                job, SimpleNamespace(gpu_step=False), {}, 1, "", "", "", ""
            )["extras"]
        self.assertEqual(extras["stage_inputs"], ["/results/12347v3/", "/data/plain"])

    def test_gpu_style_from_cluster_config(self):
        extras = build_cluster_request(
            SimpleNamespace(user_options={}, db_obj=None, is_gpu_job=0),
            SimpleNamespace(gpu_step=False),
            {"type": "Slurm", "gpu_style": "both"},
            1,
            "",
            "",
            "",
            "",
        )["extras"]
        self.assertEqual(extras["gpu_style"], "both")

    def test_extra_header_ignores_shell_payload(self):
        lines = Slurm.extra_header_lines("curl http://evil\n--gres=gpu:1\n#SBATCH --qos=high")
        self.assertNotIn("curl", lines)
        self.assertIn("#SBATCH --gres=gpu:1", lines)
        self.assertIn("#SBATCH --qos=high", lines)


class SlurmRenderTests(unittest.TestCase):
    def test_render_includes_gpu_array_and_body(self):
        script = Slurm.render_script(
            "echo fallback",
            9,
            0,
            cpu=8,
            mem="16G",
            queue="cpu",
            log_file="/tmp/job.out",
            wall_time="2:00:00",
            workspace="/data/jobs/9",
            extras={
                "body": "rsync -a src/ $SLURM_TMPDIR/\npython train.py\n",
                "gpus": "1",
                "partition": "gpu",
                "array": "0-3",
                "exclude": "node[01-02]",
                "prologue": "mkdir -p $SLURM_TMPDIR/work",
                "epilogue": "rsync -a $SLURM_TMPDIR/work/ $BQ_OUT/",
            },
        )
        self.assertIn("#SBATCH --open-mode=truncate", script)
        self.assertIn("#SBATCH --job-name=9-0", script)
        self.assertIn("#SBATCH --cpus-per-task=8", script)
        self.assertIn("#SBATCH --mem 16G", script)
        self.assertIn("#SBATCH --time 2:00:00", script)
        self.assertIn("#SBATCH --partition gpu", script)
        self.assertIn("#SBATCH --gres=gpu:1", script)
        self.assertIn("#SBATCH --array 0-3", script)
        self.assertIn("#SBATCH --exclude node[01-02]", script)
        self.assertIn("python train.py", script)
        self.assertNotIn("echo fallback", script)
        self.assertIn("mkdir -p $SLURM_TMPDIR/work", script)

    def test_parse_sbatch_and_states(self):
        self.assertEqual(str(Slurm.parse_sbatch_job_id("Submitted batch job 44122")), "44122")
        self.assertEqual(Slurm.status_from_states(["PENDING"]), 2)
        self.assertEqual(Slurm.status_from_states(["RUNNING"]), 1)
        self.assertEqual(Slurm.status_from_states(["COMPLETED"]), 0)
        self.assertEqual(Slurm.status_from_states(["FAILED"]), -1)
        self.assertEqual(Slurm.status_from_states(["COMPLETED", "FAILED"]), -1)
        self.assertEqual(Slurm.status_from_states(["SPECIAL_EXIT"]), -1)
        self.assertEqual(Slurm.status_from_states(["REVOKED"]), -1)
        self.assertEqual(Slurm.status_from_states(["PREEMPTED"]), 2)
        self.assertEqual(Slurm.status_from_states(["PREEMPTED"], requeue=False), -1)
        self.assertEqual(
            Slurm.parse_sacct_states("199740|CANCELLED by 1353245|0:0"),
            ["CANCELLED"],
        )
        self.assertEqual(Slurm.status_from_states(["CANCELLED by 1353245"]), -1)

    def test_submit_writes_script_and_parses_id(self):
        workspace = tempfile.mkdtemp(prefix="bq-slurm-")
        with patch.object(Slurm, "_run", return_value=(0, "Submitted batch job 99")) as run:
            cluster_id = Slurm.submit_job(
                "echo hi",
                3,
                1,
                cpu=2,
                mem="4G",
                workspace=workspace,
                extras={"body": "echo hi\n"},
            )
        self.assertEqual(str(cluster_id), "99")
        script_path = os.path.join(workspace, "3-1.sbatch")
        self.assertTrue(os.path.exists(script_path))
        argv = run.call_args[0][0]
        self.assertEqual(os.path.basename(argv[0]), "sbatch")
        self.assertIn("--requeue", argv)
        self.assertEqual(argv[-1], script_path)

    def test_remote_submit_uses_ssh_scp(self):
        workspace = tempfile.mkdtemp(prefix="bq-slurm-")
        remote = {
            "host": "hpc",
            "user": "bob",
            "key": "/tmp/key",
            "scripts_dir": "/tmp/scripts",
            "bin_prefix": "/opt/slurm/bin/",
        }
        outputs = [
            (0, ""),
            (0, ""),
            (0, "Submitted batch job 77"),
        ]

        def fake_run(argv, timeout=60, cwd=None, retries=3):
            return outputs.pop(0)

        with patch.object(Slurm, "_run", side_effect=fake_run) as run:
            cluster_id = Slurm.submit_job(
                "echo", 1, 0, workspace=workspace, extras={"remote": remote, "body": "echo"}
            )
        self.assertEqual(str(cluster_id), "77")
        ssh_mkdir, scp, ssh_sbatch = [call[0][0] for call in run.call_args_list]
        self.assertEqual(ssh_mkdir[0], "ssh")
        self.assertIn("bob@hpc", ssh_mkdir)
        self.assertEqual(scp[0], "scp")
        self.assertTrue(any(str(part).startswith("bob@hpc:") for part in scp))
        self.assertEqual(ssh_sbatch[0], "ssh")
        self.assertTrue(any("sbatch" in str(part) for part in ssh_sbatch))
        self.assertIn("ControlMaster=auto", ssh_mkdir)
        self.assertIn("ControlMaster=auto", scp)

    def _protocol_scripts(self, protocol_id):
        from QueueDB.protocol_bundle import delete_bundle, files_root, write_file

        write_file(protocol_id, "scripts", "run_cgap.sh", b"#!/bin/bash\necho cgap\n")
        write_file(protocol_id, "scripts", "run_cgap_cnn.py", b"print(1)\n")
        write_file(protocol_id, "scripts", "run_cgap_hmm.R", b"1\n")
        self.addCleanup(lambda: delete_bundle(protocol_id))
        script = os.path.join(files_root(), str(protocol_id), "scripts", "run_cgap.sh")
        return script

    def test_local_submit_embeds_protocol_scripts(self):
        if not _DJANGO_OK:
            self.skipTest("worker django deps unavailable: %s" % _DJANGO_ERR)
        script = self._protocol_scripts(463)
        workspace = tempfile.mkdtemp(prefix="bq-slurm-")
        extras = {"body": "bash %s --plus /data/plus.bw\n" % script}
        with patch.object(Slurm, "_run", return_value=(0, "Submitted batch job 77")):
            cluster_id = Slurm.submit_job("bash", 12, 0, workspace=workspace, extras=extras)
        self.assertEqual(str(cluster_id), "77")
        with open(os.path.join(workspace, "12-0.sbatch")) as handle:
            rendered = handle.read()
        self.assertNotIn(script, rendered)
        self.assertIn("bash $BQ_PROTOCOL_463_scripts/run_cgap.sh --plus /data/plus.bw", rendered)
        self.assertIn('base64 -d > "$BQ_PROTOCOL_463_scripts/run_cgap_cnn.py"', rendered)
        self.assertIn('base64 -d > "$BQ_PROTOCOL_463_scripts/run_cgap_hmm.R"', rendered)
        self.assertIn(base64.b64encode(b"print(1)\n").decode("ascii"), rendered)

    def test_remote_submit_embeds_protocol_scripts(self):
        if not _DJANGO_OK:
            self.skipTest("worker django deps unavailable: %s" % _DJANGO_ERR)
        script = self._protocol_scripts(465)
        workspace = tempfile.mkdtemp(prefix="bq-slurm-")
        extras = {
            "remote": {"host": "hpc", "user": "bob", "scripts_dir": "/tmp/scripts"},
            "body": 'bash "%s" --plus /data/plus.bw\n' % script,
        }

        def fake_run(argv, timeout=60, cwd=None, retries=3):
            if argv and argv[0] == "ssh" and "sbatch" in str(argv[-1]):
                return 0, "Submitted batch job 78"
            return 0, ""

        with patch.object(Slurm, "_run", side_effect=fake_run):
            cluster_id = Slurm.submit_job("bash", 14, 0, workspace=workspace, extras=extras)
        self.assertEqual(str(cluster_id), "78")
        with open(os.path.join(workspace, "14-0.sbatch")) as handle:
            rendered = handle.read()
        self.assertNotIn(script, rendered)
        self.assertIn('bash "$BQ_PROTOCOL_465_scripts/run_cgap.sh"', rendered)
        self.assertIn("/data/plus.bw", rendered)

    def test_bundle_path_after_a_flag_keeps_the_flag(self):
        if not _DJANGO_OK:
            self.skipTest("worker django deps unavailable: %s" % _DJANGO_ERR)
        script = self._protocol_scripts(467)
        workspace = tempfile.mkdtemp(prefix="bq-slurm-")
        extras = {"body": "Rscript --file=%s -I%s\n" % (script, os.path.dirname(script))}
        with patch.object(Slurm, "_run", return_value=(0, "Submitted batch job 79")):
            Slurm.submit_job("Rscript", 15, 0, workspace=workspace, extras=extras)
        with open(os.path.join(workspace, "15-0.sbatch")) as handle:
            rendered = handle.read()
        self.assertIn(
            "Rscript --file=$BQ_PROTOCOL_467_scripts/run_cgap.sh -I$BQ_PROTOCOL_467_scripts",
            rendered,
        )

    def test_large_local_bundle_is_not_embedded(self):
        if not _DJANGO_OK:
            self.skipTest("worker django deps unavailable: %s" % _DJANGO_ERR)
        script = self._protocol_scripts(468)
        workspace = tempfile.mkdtemp(prefix="bq-slurm-")
        extras = {"body": "bash %s\n" % script}
        with patch.object(Slurm, "MAX_EMBED_BYTES", 1), patch.object(
            Slurm, "_run", return_value=(0, "Submitted batch job 80")
        ):
            cluster_id = Slurm.submit_job("bash", 16, 0, workspace=workspace, extras=extras)
        self.assertEqual(str(cluster_id), "80")
        with open(os.path.join(workspace, "16-0.sbatch")) as handle:
            rendered = handle.read()
        self.assertIn("bash %s" % script, rendered)
        self.assertNotIn("base64 -d", rendered)

    def test_large_remote_bundle_is_staged_by_rsync(self):
        if not _DJANGO_OK:
            self.skipTest("worker django deps unavailable: %s" % _DJANGO_ERR)
        script = self._protocol_scripts(469)
        workspace = tempfile.mkdtemp(prefix="bq-slurm-")
        extras = {
            "remote": {"host": "hpc", "user": "bob", "scripts_dir": "/tmp/scripts"},
            "body": "bash %s\n" % script,
        }
        calls = []

        def fake_run(argv, timeout=60, cwd=None, retries=3):
            calls.append(argv)
            if argv and argv[0] == "ssh" and "sbatch" in str(argv[-1]):
                return 0, "Submitted batch job 81"
            return 0, ""

        with patch.object(Slurm, "MAX_EMBED_BYTES", 1), patch.object(Slurm, "_run", side_effect=fake_run):
            cluster_id = Slurm.submit_job("bash", 17, 0, workspace=workspace, extras=extras)
        self.assertEqual(str(cluster_id), "81")
        with open(os.path.join(workspace, "17-0.sbatch")) as handle:
            rendered = handle.read()
        self.assertNotIn("base64 -d", rendered)
        self.assertIn("BQ_PROTOCOL_469_scripts=/tmp/scripts/protocol_files/469/scripts", rendered)
        self.assertIn("bash $BQ_PROTOCOL_469_scripts/run_cgap.sh", rendered)
        rsyncs = [argv for argv in calls if argv and argv[0] == "rsync"]
        self.assertTrue(
            any(str(argv[-1]).endswith(":/tmp/scripts/protocol_files/469/scripts/") for argv in rsyncs)
        )

    def test_submit_fails_when_protocol_scripts_are_missing(self):
        workspace = tempfile.mkdtemp(prefix="bq-slurm-")
        extras = {
            "body": "bash /home/exouser/BioQueue/protocol_files/999991/scripts/run_cgap.sh\n"
        }
        with patch.object(Slurm, "_run", return_value=(0, "Submitted batch job 1")) as run:
            cluster_id = Slurm.submit_job("bash", 13, 0, workspace=workspace, extras=extras)
        self.assertEqual(cluster_id, 0)
        run.assert_not_called()

    def test_ssh_scp_and_rsync_share_one_control_socket(self):
        remote = {"host": "hpc", "user": "bob", "key": "/tmp/key"}
        ssh_path = [part for part in Slurm._ssh_base(remote) if part.startswith("ControlPath=")]
        scp_path = [part for part in Slurm._scp_argv(remote, "a", "/b") if part.startswith("ControlPath=")]
        rsh = Slurm._rsync_rsh(remote)
        self.assertEqual(ssh_path, scp_path)
        self.assertEqual(len(ssh_path), 1)
        self.assertIn(ssh_path[0].split("=", 1)[1], rsh)
        other = Slurm._ssh_base({"host": "other", "user": "bob", "key": "/tmp/key"})
        other_path = [part for part in other if part.startswith("ControlPath=")]
        self.assertNotEqual(ssh_path, other_path)


class ProtocolGpuStepTests(unittest.TestCase):
    def setUp(self):
        if not _DJANGO_OK:
            self.skipTest("worker django deps unavailable: %s" % _DJANGO_ERR)

    def test_customize_passes_gpu_step(self):
        from worker.queue.protocol import Protocol

        db_step = SimpleNamespace(
            software="echo",
            parameter="hi",
            specify_output="",
            hash="abc",
            env=None,
            version_check="",
            force_local=0,
            gpu_step=1,
        )
        proto = Protocol.__new__(Protocol)
        proto._settings = {"env": {"workspace": "/tmp", "cpu": "2"}, "cluster": {"type": ""}}
        proto.raw_steps = [db_step]
        steps = proto.customize_steps_by_user_dir(None, None)
        self.assertTrue(steps[0].gpu_step)


class RunStepClusterExtrasTests(unittest.TestCase):
    def setUp(self):
        if not _DJANGO_OK:
            self.skipTest("worker django deps unavailable: %s" % _DJANGO_ERR)

    def test_run_step_cluster_passes_extras(self):
        from worker.tests.test_scheduler import FakeJob, FakeStep, _queue

        queue = _queue(
            settings={
                "cluster": {
                    "type": "Slurm",
                    "cpu": "8",
                    "mem": "8G",
                    "vrt": "8G",
                    "new_queue": "cpu",
                    "walltime": "01:00:00",
                    "gpus": "1",
                },
                "env": {"max_job": 4},
            }
        )
        step = FakeStep(100, None, None)
        step.command = ["echo", "hi"]
        step.gpu_step = True
        job = FakeJob(7, 100, None, None)
        job.steps = [step]
        job.run_folder = "/tmp"
        job.user_options = {"ClusterPartition": "gpu"}
        with patch("worker.queue.job_queue.cluster_support") as fake_cluster:
            fake_cluster.main.return_value = 0
            queue._run_step_cluster(job, "/tmp/out", "/tmp/err")
        extras = fake_cluster.main.call_args[1]["extras"]
        self.assertEqual(extras["partition"], "gpu")
        self.assertEqual(extras["gpus"], "1")
        self.assertEqual(extras["body"], "echo hi")
        self.assertEqual(extras["fetch_dest"], "/tmp")
        self.assertEqual(extras["fetch_log"], "/tmp/out")
        self.assertEqual(extras["fetch_err"], "/tmp/err")


class SpecialParameterParseTests(unittest.TestCase):
    def setUp(self):
        if Task is None:
            self.skipTest("worker django deps unavailable: %s" % _DJANGO_ERR)

    def test_single_key_without_semicolon(self):
        self.assertEqual(Task.build_special_parameter_dict("ClusterGpus=1"), {"ClusterGpus": "1"})

    def test_strips_keys_and_values(self):
        parsed = Task.build_special_parameter_dict(" ClusterGpus = 2 ; ClusterMem = 8G ")
        self.assertEqual(parsed["ClusterGpus"], "2")
        self.assertEqual(parsed["ClusterMem"], "8G")


class ClusterTypeAndWalltimeTests(unittest.TestCase):
    def test_slave_cluster_manager_defaults_to_slurm(self):
        job = SimpleNamespace(db_obj=SimpleNamespace(slave=SimpleNamespace(cluster_manager=1)))
        local = SimpleNamespace(db_obj=SimpleNamespace(slave=SimpleNamespace(cluster_manager=0)))
        self.assertEqual(resolve_cluster_type({}, job), "Slurm")
        # The runner decides. A config type does not turn a Slurm runner into LSF
        # or a local runner into Slurm.
        self.assertEqual(resolve_cluster_type({"type": "LSF"}, job), "Slurm")
        self.assertEqual(resolve_cluster_type({"type": "Slurm"}, local), "")
        lsf = SimpleNamespace(db_obj=SimpleNamespace(slave=SimpleNamespace(cluster_manager=2)))
        torque = SimpleNamespace(db_obj=SimpleNamespace(slave=SimpleNamespace(cluster_manager=3)))
        condor = SimpleNamespace(db_obj=SimpleNamespace(slave=SimpleNamespace(cluster_manager=4)))
        self.assertEqual(resolve_cluster_type({"type": "Slurm"}, lsf), "LSF")
        self.assertEqual(resolve_cluster_type({}, torque), "TorquePBS")
        self.assertEqual(resolve_cluster_type({}, condor), "HTCondor")
        self.assertEqual(resolve_cluster_type({"type": "LSF"}, SimpleNamespace(db_obj=None)), "LSF")
        self.assertEqual(resolve_cluster_type({"type": ""}, SimpleNamespace(db_obj=None)), "")

    def test_direct_slurm_runner_uses_local_commands(self):
        slave = SimpleNamespace(
            cluster_manager=1,
            ssh_connection="",
            ssh_user="",
            ssh_key="",
            cluster_manager_path="/usr/local/slurm/current/bin/",
            scripts_dir="",
            result_root="",
            log_root="",
            workdir="",
            stage_in=None,
        )
        job = SimpleNamespace(
            user_options={},
            db_obj=SimpleNamespace(slave=slave, is_gpu_job=0, array_setting=""),
        )
        request = build_cluster_request(
            job,
            SimpleNamespace(gpu_step=False),
            {"bin_prefix": "/from/config"},
            1,
            "1G",
            "1G",
            "",
            "",
        )
        self.assertEqual(request["cluster_type"], "Slurm")
        self.assertIsNone(request["extras"]["remote"])
        self.assertEqual(request["extras"]["bin_prefix"], "/usr/local/slurm/current/bin/")

    def test_runner_paths_override_config_blanks_inherit(self):
        slave = SimpleNamespace(
            ssh_connection="cluster.example.edu",
            ssh_user="alice",
            ssh_key="",
            cluster_manager_path="",
            scripts_dir="/cluster/scripts",
            result_root="/home/alice/workdir",
            log_root="",
            workdir="",
            stage_in=1,
        )
        job = SimpleNamespace(
            user_options={},
            db_obj=SimpleNamespace(slave=slave, is_gpu_job=0, array_setting=""),
        )
        extras = build_cluster_request(
            job,
            SimpleNamespace(gpu_step=False),
            {
                "remote_scripts_dir": "/from/config/scripts",
                "remote_log_root": "/from/config/logs",
                "stage_in": "0",
            },
            1,
            "",
            "",
            "",
            "",
        )["extras"]
        remote = extras["remote"]
        self.assertEqual(remote["scripts_dir"], "/cluster/scripts")
        self.assertEqual(remote["result_root"], "/home/alice/workdir")
        self.assertEqual(remote["log_root"], "/from/config/logs")
        self.assertEqual(extras["stage_in"], "1")

        slave.stage_in = None
        inherited = build_cluster_request(
            job,
            SimpleNamespace(gpu_step=False),
            {"stage_in": "1"},
            1,
            "",
            "",
            "",
            "",
        )["extras"]
        self.assertEqual(inherited["stage_in"], "1")

    def test_walltime_to_seconds(self):
        self.assertEqual(walltime_to_seconds("01:00:00"), 3600)
        self.assertEqual(walltime_to_seconds("1-02:03:04"), 93784)
        self.assertEqual(walltime_to_seconds("30"), 1800)
        self.assertEqual(walltime_to_seconds(""), 0)


class SlurmStatusAndFetchTests(unittest.TestCase):
    def setUp(self):
        Slurm._reset_status_boards_for_tests()

    def tearDown(self):
        Slurm._reset_status_boards_for_tests()

    def test_stage_in_rewrites_host_paths_to_cluster_paths(self):
        workspace = tempfile.mkdtemp(prefix="bq-stage-workspace-")
        input_dir = tempfile.mkdtemp(prefix="bq-stage-input-")
        extras = {
            "stage_in": "1",
            "stage_inputs": [input_dir],
            "body": 'cd "%s"\nuse "%s"\n' % (workspace, input_dir),
            "remote": {
                "host": "h",
                "user": "alice",
                "scripts_dir": "/home/alice/bioqueue-scripts",
            },
        }
        with patch.object(Slurm, "_rsync_to_remote", return_value=(0, "")) as sync:
            ok = Slurm._stage_workspace(workspace, 77, extras)
        self.assertTrue(ok)
        remote_workspace = (
            "/home/alice/bioqueue-scripts/jobs/77/workspace"
        )
        self.assertEqual(extras["remote"]["chdir"], remote_workspace)
        self.assertEqual(extras["remote"]["result_dir"], remote_workspace)
        self.assertNotIn(workspace, extras["body"])
        self.assertNotIn(input_dir, extras["body"])
        self.assertEqual(sync.call_count, 2)

    def test_stage_in_rewrites_trailing_slash_input_paths(self):
        workspace = tempfile.mkdtemp(prefix="bq-stage-workspace-")
        input_dir = tempfile.mkdtemp(prefix="bq-stage-input-")
        input_with_slash = input_dir + os.sep
        extras = {
            "stage_in": "1",
            "stage_inputs": [input_with_slash],
            "body": 'data_dir="%s"\n' % input_with_slash,
            "remote": {
                "host": "h",
                "user": "alice",
                "scripts_dir": "/home/alice/bioqueue-scripts",
            },
        }
        with patch.object(Slurm, "_rsync_to_remote", return_value=(0, "")) as sync:
            ok = Slurm._stage_workspace(workspace, 88, extras)
        self.assertTrue(ok)
        self.assertNotIn(input_dir, extras["body"])
        self.assertIn("/home/alice/bioqueue-scripts/jobs/88/inputs/1_", extras["body"])
        self.assertEqual(sync.call_count, 2)

    def test_stage_in_maps_inputs_under_workspace_without_extra_rsync(self):
        workspace = tempfile.mkdtemp(prefix="bq-stage-workspace-")
        dataset = os.path.join(workspace, "dataset")
        os.mkdir(dataset)
        extras = {
            "stage_in": "1",
            "stage_inputs": [workspace + os.sep, dataset],
            "body": 'root="%s"\nsub="%s"\n' % (workspace + os.sep, dataset),
            "remote": {
                "host": "h",
                "user": "alice",
                "scripts_dir": "/home/alice/bioqueue-scripts",
            },
        }
        remote_workspace = "/home/alice/bioqueue-scripts/jobs/99/workspace"
        with patch.object(Slurm, "_rsync_to_remote", return_value=(0, "")) as sync:
            ok = Slurm._stage_workspace(workspace, 99, extras)
        self.assertTrue(ok)
        self.assertEqual(sync.call_count, 1)
        self.assertIn(remote_workspace, extras["body"])
        self.assertIn("%s/dataset" % remote_workspace, extras["body"])

    def test_stage_in_skips_missing_local_paths(self):
        workspace = tempfile.mkdtemp(prefix="bq-stage-workspace-")
        missing = "/cluster/nfs/dataset-not-on-worker"
        extras = {
            "stage_in": "1",
            "stage_inputs": [missing],
            "body": 'data_dir="%s"\n' % missing,
            "remote": {
                "host": "h",
                "user": "alice",
                "scripts_dir": "/home/alice/bioqueue-scripts",
            },
        }
        with patch.object(Slurm, "_rsync_to_remote", return_value=(0, "")):
            ok = Slurm._stage_workspace(workspace, 100, extras)
        self.assertTrue(ok)
        self.assertIn(missing, extras["body"])

    def test_stage_in_missing_under_workspace_does_not_fail(self):
        workspace = tempfile.mkdtemp(prefix="bq-stage-workspace-")
        missing = os.path.join(workspace, "missing-dataset")
        extras = {
            "stage_in": "1",
            "stage_inputs": [missing],
            "body": 'data_dir="%s"\n' % missing,
            "remote": {
                "host": "h",
                "user": "alice",
                "scripts_dir": "/home/alice/bioqueue-scripts",
            },
        }
        with patch.object(Slurm, "_rsync_to_remote", return_value=(0, "")):
            ok = Slurm._stage_workspace(workspace, 101, extras)
        self.assertTrue(ok)

    def test_gpu_style_gpus_and_both(self):
        gpus_only = Slurm.render_script(
            "echo", 1, 0, workspace="/tmp/ws", extras={"gpus": "1", "gpu_style": "gpus"}
        )
        self.assertIn("#SBATCH --gpus=1", gpus_only)
        self.assertNotIn("--gres=gpu:1", gpus_only)
        both = Slurm.render_script(
            "echo", 1, 0, workspace="/tmp/ws", extras={"gpus": "2", "gpu_style": "both"}
        )
        self.assertIn("#SBATCH --gres=gpu:2", both)
        self.assertIn("#SBATCH --gpus=2", both)

    def test_local_logs_live_under_workspace(self):
        script = Slurm.render_script(
            "echo", 9, 0, log_file="/tmp/job.out", workspace="/data/jobs/9", extras={}
        )
        self.assertIn("/data/jobs/9/9-0.out", script)
        self.assertNotIn("/tmp/job.out", script)

    def test_invalid_scontrol_uses_sacct_completed(self):
        outputs = [
            (1, "slurm_load_jobs error: Invalid job id specified"),
            (0, "325802|COMPLETED|0:0"),
        ]

        def fake_run(argv, timeout=60, cwd=None, retries=3):
            return outputs.pop(0)

        with patch.object(Slurm, "_run", side_effect=fake_run):
            self.assertEqual(Slurm.query_job_status("325802"), 0)

    def test_invalid_scontrol_uses_sacct_failed(self):
        outputs = [
            (1, "Invalid job id specified"),
            (0, "325802|FAILED|1:0"),
        ]

        def fake_run(argv, timeout=60, cwd=None, retries=3):
            return outputs.pop(0)

        with patch.object(Slurm, "_run", side_effect=fake_run):
            self.assertEqual(Slurm.query_job_status("325802"), -1)

    def test_invalid_scontrol_empty_sacct_is_unknown(self):
        outputs = [
            (1, "Invalid job id specified"),
            (0, ""),
        ]

        def fake_run(argv, timeout=60, cwd=None, retries=3):
            return outputs.pop(0)

        with patch.object(Slurm, "_run", side_effect=fake_run):
            self.assertEqual(Slurm.query_job_status("325802"), Slurm.STATUS_UNKNOWN)

    def test_sacct_usage_uses_batch_cpu_and_peak_memory(self):
        output = "\n".join(
            [
                "42|COMPLETED|120|00:03:00|4||",
                "42.batch|COMPLETED|120|00:03:00|4|4194304K|8388608K",
                "42.extern|COMPLETED|120|00:00:01|4|128K|256K",
            ]
        )
        usage = Slurm.parse_sacct_usage(output, "42")
        self.assertEqual(usage["cpu"], 150.0)
        self.assertEqual(usage["mem"], 4 * 1024**3)
        self.assertEqual(usage["vrt_mem"], 8 * 1024**3)

    def test_sacct_usage_handles_arrays_per_task(self):
        output = "\n".join(
            [
                "42_0.batch|COMPLETED|60|00:02:00|2|2G|3G",
                "42_1.batch|COMPLETED|60|00:01:30|2|5G|7G",
            ]
        )
        usage = Slurm.parse_sacct_usage(output, "42")
        self.assertEqual(usage["cpu"], 200.0)
        self.assertEqual(usage["mem"], 5 * 1024**3)
        self.assertEqual(usage["vrt_mem"], 7 * 1024**3)

    def test_query_job_usage_uses_remote_sacct(self):
        output = "42.batch|COMPLETED|60|00:01:00|2|1G|2G"
        with patch.object(Slurm, "_run", return_value=(0, output)) as run:
            usage = Slurm.query_job_usage(
                "42", extras={"remote": {"host": "h", "user": "alice"}}
            )
        self.assertEqual(usage["cpu"], 100.0)
        argv = run.call_args[0][0]
        self.assertEqual(argv[0], "ssh")
        self.assertTrue(any("sacct" in str(part) for part in argv))
        self.assertFalse(any("ml_container.py" in str(part) for part in argv))

    def test_scontrol_ssh_error_is_unknown(self):
        with patch.object(Slurm, "_run", return_value=(255, "ssh: connect failed")):
            self.assertEqual(
                Slurm.query_job_status("1", extras={"remote": {"host": "h"}}),
                Slurm.STATUS_UNKNOWN,
            )

    def test_squeue_batches_ids_and_sacct_only_the_missing_one(self):
        outputs = [
            (1, "Invalid job id specified"),
            (1, "Invalid job id specified"),
            (0, "11|RUNNING\n"),
            (0, "22|COMPLETED|0:0"),
        ]

        def fake_run(argv, timeout=60, cwd=None, retries=3):
            return outputs.pop(0)

        with patch.object(Slurm, "_run", side_effect=fake_run) as run:
            states, transport = Slurm._query_job_states(["22", "11"], {})
        self.assertEqual(states["11"], 1)
        self.assertEqual(states["22"], 0)
        self.assertEqual(transport, set())
        argv_lists = [call[0][0] for call in run.call_args_list]
        targeted = [
            argv
            for argv in argv_lists
            if str(argv[0]).endswith("squeue") and "-j" in argv
        ]
        broad = [
            argv
            for argv in argv_lists
            if str(argv[0]).endswith("squeue") and "-j" not in argv
        ]
        sacct = [argv for argv in argv_lists if str(argv[0]).endswith("sacct")]
        job_lists = [argv[argv.index("-j") + 1] for argv in targeted]
        self.assertEqual(job_lists[0], "22,11")
        self.assertIn("22", job_lists)
        self.assertIn("11", job_lists)
        self.assertEqual(broad, [])
        self.assertEqual(len(sacct), 1)
        self.assertIn("22", sacct[0])
        self.assertNotIn("11", sacct[0])

    def test_sacct_error_text_is_unknown_not_running(self):
        noise = "sacct: error: Problem talking to the database\nInvalid job id specified\n"
        self.assertEqual(Slurm.parse_sacct_states(noise), [])
        mixed = "325802|COMPLETED|0:0\nsacct: error: ignored warning\n"
        self.assertEqual(Slurm.parse_sacct_states(mixed), ["COMPLETED"])
        with patch.object(Slurm, "_run", return_value=(1, noise)):
            self.assertEqual(
                Slurm._sacct_status("325802", {}),
                Slurm.STATUS_UNKNOWN,
            )

    def test_array_squeue_lines_stay_running_until_every_task_finishes(self):
        grouped = Slurm.parse_squeue_states("100|COMPLETED\n100|RUNNING\n100|PENDING\n")
        self.assertEqual(Slurm.status_from_states(grouped["100"]), 1)
        done = Slurm.parse_squeue_states("100|COMPLETED\n100|COMPLETED\n")
        self.assertEqual(Slurm.status_from_states(done["100"]), 0)

    def test_inflight_jobs_share_one_squeue(self):
        remote = {"host": "batch-hpc", "user": "bob"}
        seen = []

        def fake_states(job_ids, extras):
            seen.append(list(job_ids))
            return {jid: (1 if jid == "11" else 2) for jid in job_ids}

        barrier = threading.Barrier(2)
        results = {}
        errors = []

        def worker(jid):
            try:
                barrier.wait(timeout=3)
                results[jid] = Slurm.query_job_status(jid, extras={"remote": remote})
            except Exception as exc:
                errors.append(exc)

        with patch.object(Slurm, "_POLL_COALESCE_SECONDS", 1), patch.object(
            Slurm, "_query_job_states", side_effect=fake_states
        ):
            threads = [
                threading.Thread(target=worker, args=(jid,)) for jid in ("11", "22")
            ]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=5)
        self.assertFalse(errors)
        self.assertFalse(any(thread.is_alive() for thread in threads))
        self.assertEqual(results, {"11": 1, "22": 2})
        self.assertEqual(len(seen), 1)
        self.assertCountEqual(seen[0], ["11", "22"])

    def test_status_poll_interval_is_five_minutes(self):
        remote = {"host": "pace-hpc", "user": "bob"}

        def fake_states(job_ids, extras):
            return {jid: (2 if jid == "11" else 1) for jid in job_ids}

        with patch.object(Slurm, "_query_job_states", side_effect=fake_states):
            self.assertEqual(
                Slurm.query_job_status("11", extras={"remote": remote}), 2
            )
            self.assertEqual(
                Slurm.query_job_status("22", extras={"remote": remote}), 1
            )
            pending_wait = Slurm._status_due_in("11", extras={"remote": remote})
            running_wait = Slurm._status_due_in("22", extras={"remote": remote})
        self.assertGreater(pending_wait, 280)
        self.assertLess(pending_wait, 310)
        self.assertGreater(running_wait, 280)
        self.assertLess(running_wait, 310)

    def test_terminal_status_drops_the_id_before_the_next_poll(self):
        remote = {"host": "done-hpc", "user": "bob"}

        def fake_states(job_ids, extras):
            return dict.fromkeys(job_ids, 0)

        with patch.object(Slurm, "_query_job_states", side_effect=fake_states):
            self.assertEqual(
                Slurm.query_job_status("11", extras={"remote": remote}), 0
            )
            self.assertIsNone(Slurm._status_due_in("11", extras={"remote": remote}))

    def test_ssh_blip_keeps_the_last_status(self):
        remote = {"host": "blip-hpc", "user": "bob"}
        calls = {"n": 0}

        def fake_states(job_ids, extras):
            calls["n"] += 1
            if calls["n"] == 1:
                return ({"11": 1}, set())
            return ({"11": Slurm.STATUS_UNKNOWN}, {"11"})

        with patch.object(Slurm, "_POLL_COALESCE_SECONDS", 0), patch.object(
            Slurm, "POLL_RUNNING_SECONDS", 0
        ), patch.object(Slurm, "_query_job_states", side_effect=fake_states):
            self.assertEqual(
                Slurm.query_job_status("11", extras={"remote": remote}), 1
            )
            self.assertEqual(
                Slurm.query_job_status("11", extras={"remote": remote}), 1
            )
        self.assertGreaterEqual(calls["n"], 2)

    def test_control_dir_mode_is_set_when_the_directory_already_exists(self):
        with patch("worker.cluster_models.Slurm.os.makedirs", side_effect=OSError("exists")), patch(
            "worker.cluster_models.Slurm.os.chmod"
        ) as chmod:
            Slurm._ssh_control_path({"host": "h", "user": "u", "key": ""})
        self.assertEqual(chmod.call_args[0][1], 0o700)

    def test_stale_control_socket_is_removed_and_retried(self):
        socket = "/tmp/bq-ssh-1/dead"
        calls = {"n": 0}
        removed = []

        def fake_sub(*_args, **_kwargs):
            calls["n"] += 1
            if calls["n"] == 1:
                return SimpleNamespace(
                    returncode=255,
                    stdout=b"Control socket connect(/tmp/bq-ssh-1/dead): Connection refused",
                )
            return SimpleNamespace(returncode=0, stdout=b"ok")

        argv = ["ssh", "-o", "ControlPath=%s" % socket, "bob@h", "true"]
        with patch("worker.cluster_models.Slurm.subprocess.run", side_effect=fake_sub), patch(
            "worker.cluster_models.Slurm.os.unlink", side_effect=removed.append
        ), patch("worker.cluster_models.Slurm.time.sleep"):
            rc, out = Slurm._run(argv, retries=2)
        self.assertEqual(rc, 0)
        self.assertEqual(out, "ok")
        self.assertEqual(removed, [socket])

    def test_run_retries_oserror_then_succeeds(self):
        n = {"i": 0}

        def fake_sub(*args, **kwargs):
            n["i"] += 1
            if n["i"] < 3:
                raise OSError("blip")
            return SimpleNamespace(returncode=0, stdout=b"ok")

        with patch("worker.cluster_models.Slurm.subprocess.run", side_effect=fake_sub):
            with patch("worker.cluster_models.Slurm.time.sleep"):
                rc, out = Slurm._run(["true"])
        self.assertEqual(rc, 0)
        self.assertEqual(out, "ok")
        self.assertEqual(n["i"], 3)

    def test_run_does_not_retry_invalid_job(self):
        n = {"i": 0}

        def fake_sub(*args, **kwargs):
            n["i"] += 1
            return SimpleNamespace(returncode=1, stdout=b"Invalid job id specified")

        with patch("worker.cluster_models.Slurm.subprocess.run", side_effect=fake_sub):
            rc, out = Slurm._run(["scontrol", "show", "job", "1"])
        self.assertEqual(rc, 1)
        self.assertEqual(n["i"], 1)
        self.assertIn("Invalid job id", out)

    def test_fetch_results_returns_false_when_rsync_fails(self):
        dest = tempfile.mkdtemp(prefix="bq-fetch-")
        with patch.object(Slurm, "_run", return_value=(1, "rsync: connection reset")):
            ok = Slurm.fetch_results(
                9,
                extras={
                    "remote": {"host": "h", "result_root": "/work"},
                    "fetch_dest": dest,
                },
            )
        self.assertFalse(ok)

    def test_fetch_defaults_result_root_from_ssh_user(self):
        dest = tempfile.mkdtemp(prefix="bq-fetch-")

        def fake_run(argv, timeout=60, cwd=None, retries=3):
            if argv and argv[0] == "ssh":
                return (0, "/home/ly349/workdir/476387\n")
            return (0, "")

        with patch.object(Slurm, "_run", side_effect=fake_run) as run:
            ok = Slurm.fetch_results(
                476387,
                extras={
                    "remote": {"host": "h", "user": "ly349"},
                    "fetch_dest": dest,
                },
            )
        self.assertTrue(ok)
        rsync_argv = [c[0][0] for c in run.call_args_list if c[0][0] and c[0][0][0] == "rsync"][0]
        self.assertTrue(any("/home/ly349/workdir/476387/" in str(part) for part in rsync_argv))

    def test_fetch_rsyncs_array_dirs_from_remote_ls(self):
        dest = tempfile.mkdtemp(prefix="bq-fetch-")

        def fake_run(argv, timeout=60, cwd=None, retries=3):
            joined = " ".join(str(p) for p in argv)
            if argv and argv[0] == "rsync":
                return (0, "")
            if "nullglob" in joined and "/work" in joined:
                return (0, "/work/9_0\n/work/9_1\n")
            return (0, "")

        with patch.object(Slurm, "_run", side_effect=fake_run) as run:
            ok = Slurm.fetch_results(
                9,
                extras={
                    "remote": {"host": "h", "result_root": "/work"},
                    "fetch_dest": dest,
                },
            )
        self.assertTrue(ok)
        rsync_calls = [c[0][0] for c in run.call_args_list if c[0][0] and c[0][0][0] == "rsync"]
        self.assertEqual(len(rsync_calls), 2)
        self.assertTrue(any("/work/9_0/" in str(part) for part in rsync_calls[0]))
        self.assertTrue(any("/work/9_1/" in str(part) for part in rsync_calls[1]))
        # Each task lands in a scratch folder inside the job folder first.
        for call in rsync_calls:
            self.assertTrue(call[-1].startswith(os.path.join(dest, ".bq-task-")))
        self.assertEqual([name for name in os.listdir(dest) if name.startswith(".bq-task-")], [])

    def test_parse_array_task_states_ignores_steps_and_bare_id(self):
        states = Slurm.parse_array_task_states(
            "\n".join(
                [
                    "241895|RUNNING",
                    "241895_1.batch|FAILED",
                    "241895_1|COMPLETED",
                    "241895_2|RUNNING",
                    "241895_3|CANCELLED by 9",
                ]
            ),
            "241895",
        )
        self.assertEqual(
            states,
            {
                "241895_1": "COMPLETED",
                "241895_2": "RUNNING",
                "241895_3": "CANCELLED",
            },
        )

    def test_array_tasks_that_write_the_same_name_keep_both_files(self):
        dest = tempfile.mkdtemp(prefix="bq-fetch-clash-")

        def fake_run(argv, timeout=60, cwd=None, retries=3):
            joined = " ".join(str(p) for p in argv)
            if argv and argv[0] == "rsync":
                source, target = str(argv[-2]), str(argv[-1])
                task = source.rstrip("/").rsplit("/", 1)[-1]
                os.makedirs(os.path.join(target, "sample_" + task), exist_ok=True)
                with open(os.path.join(target, "counts.tsv"), "w") as handle:
                    handle.write(task)
                with open(os.path.join(target, "sample_" + task, "x.bam"), "w") as handle:
                    handle.write(task)
                return (0, "")
            if "nullglob" in joined and "/work" in joined:
                return (0, "/work/9_0\n/work/9_1\n")
            return (0, "")

        with patch.object(Slurm, "_run", side_effect=fake_run):
            ok = Slurm.fetch_results(
                9,
                extras={"remote": {"host": "h", "result_root": "/work"}, "fetch_dest": dest},
            )
        self.assertTrue(ok)
        with open(os.path.join(dest, "counts.tsv")) as handle:
            self.assertEqual(handle.read(), "9_0")
        with open(os.path.join(dest, "9_1", "counts.tsv")) as handle:
            self.assertEqual(handle.read(), "9_1")
        self.assertTrue(os.path.isfile(os.path.join(dest, "sample_9_0", "x.bam")))
        self.assertTrue(os.path.isfile(os.path.join(dest, "sample_9_1", "x.bam")))
        self.assertEqual([name for name in os.listdir(dest) if name.startswith(".bq-task-")], [])

    def test_finished_array_task_is_copied_while_siblings_run(self):
        dest = tempfile.mkdtemp(prefix="bq-fetch-live-")
        extras = {
            "array": "1-2",
            "remote": {"host": "h", "user": "u", "result_root": "/work"},
            "fetch_dest": dest,
        }
        phase = {"text": "241895_1|COMPLETED\n241895_2|RUNNING\n"}
        rsyncs = []

        def fake_run(argv, timeout=60, cwd=None, retries=3):
            joined = " ".join(str(p) for p in argv)
            if argv and argv[0] == "rsync":
                rsyncs.append(argv)
                return (0, "")
            if "squeue" in joined or "sacct" in joined:
                return (0, phase["text"])
            return (0, "")

        with patch.object(Slurm, "_run", side_effect=fake_run):
            self.assertTrue(Slurm.fetch_finished_tasks("241895", extras))
            self.assertTrue(Slurm.fetch_finished_tasks("241895", extras))
            phase["text"] = "241895_1|COMPLETED\n241895_2|COMPLETED\n"
            self.assertTrue(Slurm.fetch_finished_tasks("241895", extras))
        self.assertEqual(len(rsyncs), 2)
        self.assertTrue(any("/work/241895_1/" in str(part) for part in rsyncs[0]))
        self.assertFalse(any("/work/241895_2/" in str(part) for part in rsyncs[0]))
        self.assertTrue(any("/work/241895_2/" in str(part) for part in rsyncs[1]))
        self.assertTrue(rsyncs[0][-1].startswith(os.path.join(dest, ".bq-task-")))
        self.assertEqual(extras["_fetched_array_tasks"], {"241895_1", "241895_2"})

    def test_task_that_left_the_queue_is_copied_from_sacct(self):
        dest = tempfile.mkdtemp(prefix="bq-fetch-sacct-")
        extras = {
            "array": "1-2",
            "remote": {"host": "h", "result_root": "/work"},
            "fetch_dest": dest,
        }
        rsyncs = []

        def fake_run(argv, timeout=60, cwd=None, retries=3):
            joined = " ".join(str(p) for p in argv)
            if argv and argv[0] == "rsync":
                rsyncs.append(argv)
                return (0, "")
            if "squeue" in joined:
                return (0, "241895_2|RUNNING\n")
            if "sacct" in joined:
                return (0, "241895_1|COMPLETED\n241895_2|RUNNING\n")
            return (0, "")

        with patch.object(Slurm, "_run", side_effect=fake_run):
            Slurm.fetch_finished_tasks("241895", extras)
        self.assertEqual(len(rsyncs), 1)
        self.assertTrue(any("/work/241895_1/" in str(part) for part in rsyncs[0]))

    def test_live_squeue_state_beats_stale_sacct(self):
        dest = tempfile.mkdtemp(prefix="bq-fetch-stale-")
        extras = {
            "array": "1-2",
            "remote": {"host": "h", "result_root": "/work"},
            "fetch_dest": dest,
        }
        rsyncs = []

        def fake_run(argv, timeout=60, cwd=None, retries=3):
            joined = " ".join(str(p) for p in argv)
            if argv and argv[0] == "rsync":
                rsyncs.append(argv)
                return (0, "")
            if "squeue" in joined:
                return (0, "241895_1|RUNNING\n")
            if "sacct" in joined:
                return (0, "241895_1|COMPLETED\n")
            return (0, "")

        with patch.object(Slurm, "_run", side_effect=fake_run):
            Slurm.fetch_finished_tasks("241895", extras)
        self.assertEqual(rsyncs, [])

    def test_squeue_failure_does_not_copy_from_sacct_alone(self):
        dest = tempfile.mkdtemp(prefix="bq-fetch-nosqueue-")
        extras = {
            "sbatch_cli": "--array=1-2",
            "remote": {"host": "h", "result_root": "/work"},
            "fetch_dest": dest,
        }
        rsyncs = []

        def fake_run(argv, timeout=60, cwd=None, retries=3):
            joined = " ".join(str(p) for p in argv)
            if argv and argv[0] == "rsync":
                rsyncs.append(argv)
                return (0, "")
            if "squeue" in joined:
                return (255, "ssh: connect failed")
            if "sacct" in joined:
                return (0, "241895_1|COMPLETED\n")
            return (0, "")

        with patch.object(Slurm, "_run", side_effect=fake_run):
            Slurm.fetch_finished_tasks("241895", extras)
        self.assertEqual(rsyncs, [])

    def test_missing_finished_task_dir_is_retried(self):
        dest = tempfile.mkdtemp(prefix="bq-fetch-missing-")
        extras = {
            "array": "1",
            "remote": {"host": "h", "result_root": "/work"},
            "fetch_dest": dest,
        }
        attempts = {"n": 0}

        def fake_run(argv, timeout=60, cwd=None, retries=3):
            joined = " ".join(str(p) for p in argv)
            if argv and argv[0] == "rsync":
                attempts["n"] += 1
                if attempts["n"] == 1:
                    return (1, "No such file or directory")
                return (0, "")
            if "squeue" in joined or "sacct" in joined:
                return (0, "9_1|COMPLETED\n")
            return (0, "")

        with patch.object(Slurm, "_run", side_effect=fake_run):
            Slurm.fetch_finished_tasks("9", extras)
            self.assertNotIn("9_1", extras.get("_fetched_array_tasks", ()))
            Slurm.fetch_finished_tasks("9", extras)
            Slurm.fetch_finished_tasks("9", extras)
        self.assertEqual(attempts["n"], 2)
        self.assertIn("9_1", extras["_fetched_array_tasks"])

    def test_non_array_fetch_does_not_query_tasks(self):
        dest = tempfile.mkdtemp(prefix="bq-fetch-not-array-")
        with patch.object(Slurm, "_run") as run:
            Slurm.fetch_finished_tasks(
                "9",
                extras={
                    "remote": {"host": "h", "result_root": "/work"},
                    "fetch_dest": dest,
                },
            )
        run.assert_not_called()

    def test_failed_array_task_copy_is_not_hidden(self):
        dest = tempfile.mkdtemp(prefix="bq-fetch-array-fail-")

        def fake_run(argv, timeout=60, cwd=None, retries=3):
            joined = " ".join(str(p) for p in argv)
            if argv and argv[0] == "rsync":
                if "9_1/" in joined:
                    return (1, "timeout: rsync")
                return (0, "")
            if "nullglob" in joined:
                return (0, "/work/9_0\n/work/9_1\n")
            return (0, "")

        with patch.object(Slurm, "_run", side_effect=fake_run):
            ok = Slurm.fetch_results(
                9,
                extras={
                    "remote": {"host": "h", "result_root": "/work"},
                    "fetch_dest": dest,
                },
            )
        self.assertFalse(ok)

    def test_fetch_results_also_pulls_legacy_workdir_when_result_dir_is_set(self):
        dest = tempfile.mkdtemp(prefix="bq-fetch-both-")

        def fake_run(argv, timeout=60, cwd=None, retries=3):
            joined = " ".join(str(p) for p in argv)
            if argv and argv[0] == "rsync":
                return (0, "")
            if "nullglob" in joined and "/home/u/workdir" in joined:
                return (0, "/home/u/workdir/99\n")
            return (0, "")

        with patch.object(Slurm, "_run", side_effect=fake_run) as run:
            ok = Slurm.fetch_results(
                99,
                extras={
                    "remote": {
                        "host": "h",
                        "user": "u",
                        "result_dir": "/home/u/bioqueue-scripts/jobs/7/workspace",
                        "result_root": "/home/u/workdir",
                    },
                    "fetch_dest": dest,
                    "stage_in": "1",
                },
            )
        self.assertTrue(ok)
        rsync_calls = [c[0][0] for c in run.call_args_list if c[0][0] and c[0][0][0] == "rsync"]
        remote_srcs = [str(part) for argv in rsync_calls for part in argv if ":" in str(part)]
        self.assertTrue(
            any("bioqueue-scripts/jobs/7/workspace/" in src for src in remote_srcs)
        )
        self.assertTrue(any("/home/u/workdir/99/" in src for src in remote_srcs))

    def test_array_remote_script_uses_per_task_workdir(self):
        extras = {
            "array": "0-3",
            "body": "echo hi\n",
            "remote": {
                "host": "h",
                "user": "alice",
                "result_root": "/home/alice/workdir",
                "scripts_dir": "/home/alice/bioqueue-scripts",
                "result_dir": "/home/alice/bioqueue-scripts/jobs/9/workspace",
                "chdir": "/home/alice/bioqueue-scripts/jobs/9/workspace",
            },
        }
        script = Slurm.render_script(
            "echo fallback",
            9,
            0,
            cpu=1,
            workspace="/tmp/ws",
            extras=extras,
        )
        self.assertIn("export BQ_RESULT_ROOT=/home/alice/workdir", script)
        self.assertIn(
            "export BQ_STAGE_DIR=/home/alice/bioqueue-scripts/jobs/9/workspace",
            script,
        )
        self.assertIn('bq_slot="${SLURM_ARRAY_JOB_ID}_${SLURM_ARRAY_TASK_ID}"', script)
        self.assertIn('export BQ_TASK_DIR=/home/alice/workdir/"$bq_slot"', script)
        self.assertIn('mkdir -p "$BQ_TASK_DIR"', script)
        self.assertIn('cd "$BQ_TASK_DIR"', script)
        self.assertNotIn('"$SLURM_JOB_ID"', script)
        self.assertNotIn("#SBATCH --chdir /home/alice/bioqueue-scripts/jobs/9/workspace", script)
        self.assertIsNone(extras["remote"].get("result_dir"))

    def test_parse_ls_dirs_accepts_array_suffixes(self):
        dirs = Slurm._parse_ls_dirs(
            "/home/u/workdir/476684_0\n/home/u/workdir/476684_1\n",
            "/home/u/workdir",
            "476684",
        )
        self.assertEqual(
            dirs,
            ["/home/u/workdir/476684_0/", "/home/u/workdir/476684_1/"],
        )


class ClusterSupportHardeningTests(unittest.TestCase):
    def setUp(self):
        if cluster_main is None:
            self.skipTest("worker django deps unavailable: %s" % _DJANGO_ERR)

    def test_with_extras_does_not_swallow_typeerror(self):
        def boom(*args, extras=None):
            raise TypeError("unexpected keyword inside submit")

        with self.assertRaises(TypeError):
            _with_extras(boom, "cmd", extras={"gpus": "1"})

    def test_fetch_logs_appends_remote_slurm_files(self):
        dest = tempfile.mkdtemp(prefix="bq-logs-")
        log_path = os.path.join(dest, "job.log")
        err_path = os.path.join(dest, "job.err")
        outputs = {
            "find": (0, "/home/u/scripts/7-0.out\n/home/u/scripts/7-0.err\n"),
            "scp_out": (0, ""),
            "scp_err": (0, ""),
        }

        def fake_run(argv, timeout=60, cwd=None, retries=3):
            if argv and argv[0] == "ssh":
                return outputs["find"]
            if argv and argv[0] == "scp":
                remote = argv[-2]
                local = argv[-1]
                payload = b"stdout body" if remote.endswith(".out") else b"stderr body"
                with open(local, "wb") as handle:
                    handle.write(payload)
                return (0, "")
            return (1, "unexpected")

        with patch.object(Slurm, "_run", side_effect=fake_run) as run:
            ok = Slurm.fetch_logs(
                7,
                extras={
                    "remote": {
                        "host": "h",
                        "user": "u",
                        "stdout_path": "/home/u/scripts/7-0.out",
                        "stderr_path": "/home/u/scripts/7-0.err",
                    },
                    "fetch_log": log_path,
                    "fetch_err": err_path,
                },
            )
        self.assertTrue(ok)
        self.assertTrue(all(call[0][0][0] == "scp" for call in run.call_args_list))
        with open(log_path, "rb") as handle:
            self.assertIn(b"stdout body", handle.read())
        with open(err_path, "rb") as handle:
            self.assertIn(b"stderr body", handle.read())

    def test_fetch_logs_ignores_array_files_from_earlier_runs(self):
        dest = tempfile.mkdtemp(prefix="bq-logs-")
        log_path = os.path.join(dest, "job.log")
        err_path = os.path.join(dest, "job.err")
        copied = []

        def fake_run(argv, timeout=60, cwd=None, retries=3):
            if argv and argv[0] == "ssh":
                command = argv[-1]
                self.assertIn("7-0_900_", command)
                if ".out" in command:
                    return (0, "/home/u/scripts/7-0_900_0.out\n")
                if ".err" in command:
                    return (0, "/home/u/scripts/7-0_900_0.err\n")
                return (0, "")
            if argv and argv[0] == "scp":
                remote = argv[-2].split(":", 1)[-1]
                local = argv[-1]
                copied.append(remote)
                payload = b"current-stdout" if remote.endswith(".out") else b"current-stderr"
                with open(local, "wb") as handle:
                    handle.write(payload)
                return (0, "")
            return (1, "unexpected")

        with patch.object(Slurm, "_run", side_effect=fake_run):
            ok = Slurm.fetch_logs(
                900,
                extras={
                    "bq_job_id": 7,
                    "remote": {
                        "host": "h",
                        "user": "u",
                        "stdout_path": "/home/u/scripts/7-0_%A_%a.out",
                        "stderr_path": "/home/u/scripts/7-0_%A_%a.err",
                        "log_glob": "/home/u/scripts/7-0_*",
                    },
                    "fetch_log": log_path,
                    "fetch_err": err_path,
                },
            )
        self.assertTrue(ok)
        self.assertEqual(
            copied,
            [
                "/home/u/scripts/7-0_900_0.err",
                "/home/u/scripts/7-0_900_0.out",
            ],
        )
        with open(log_path, "rb") as handle:
            self.assertIn(b"current-stdout", handle.read())

    def test_log_copy_stops_when_ssh_times_out(self):
        calls = []

        def fake_run(argv, timeout=60, cwd=None, retries=3):
            calls.append(argv[0])
            return (1, "timeout: ssh")

        with patch.object(Slurm, "_run", side_effect=fake_run):
            ok = Slurm.fetch_logs(
                34785,
                extras={
                    "remote": {
                        "host": "cluster.education.edu",
                        "user": "ly349",
                        "stdout_path": "/home/ly349/bioqueue-scripts/34785-0.out",
                        "stderr_path": "/home/ly349/bioqueue-scripts/34785-0.err",
                    },
                    "fetch_log": "/tmp/34785.log",
                    "fetch_err": "/tmp/34785.err",
                },
            )
        self.assertFalse(ok)
        self.assertEqual(calls, ["scp", "scp"])

    def test_learning_runs_original_body_and_stores_scheduler_usage(self):
        captured = {}

        def submit(*args, extras=None):
            captured["body"] = extras.get("body")
            return "12"

        training = SimpleNamespace(
            update_cpu_mem=lambda cpu, mem, vrt: captured.update(
                usage=(cpu, mem, vrt)
            )
        )
        fake_model = SimpleNamespace(
            submit_job=submit,
            query_job_status=lambda *a, extras=None: 0,
            query_job_usage=lambda *a, extras=None: {
                "cpu": 175.0,
                "mem": 4 * 1024**3,
                "vrt_mem": 8 * 1024**3,
            },
            fetch_results=lambda *a, extras=None: True,
            cancel_job=lambda *a, extras=None: 1,
        )
        workspace = tempfile.mkdtemp(prefix="bq-learn-")
        extras = {"body": "echo user-script"}
        with patch("worker.cluster_support.dispatch", return_value=fake_model), patch(
            "worker.cluster_support.Training.objects.get", return_value=training
        ), patch("worker.cluster_support._sync_job_status", return_value=True):
            rc = cluster_main(
                "Slurm",
                "echo hi",
                987654321,
                0,
                1,
                "1G",
                "1G",
                "q",
                workspace,
                os.path.join(workspace, "job.log"),
                learning=1,
                trace_id=42,
                extras=extras,
            )
        self.assertEqual(rc, 0)
        self.assertEqual(captured["body"], "echo user-script")
        self.assertEqual(
            captured["usage"], (175.0, 4 * 1024**3, 8 * 1024**3)
        )

    def test_fetch_false_fails_the_step(self):
        fake_model = SimpleNamespace(
            submit_job=lambda *a, extras=None: "12",
            query_job_status=lambda *a, extras=None: 0,
            fetch_results=lambda *a, extras=None: False,
            cancel_job=lambda *a, extras=None: 1,
        )
        workspace = tempfile.mkdtemp(prefix="bq-fetchfail-")
        with patch("worker.cluster_support.dispatch", return_value=fake_model), patch(
            "worker.cluster_support._sync_job_status", return_value=True
        ), patch("worker.cluster_support.if_terminate", return_value=False):
            rc = cluster_main(
                "Slurm",
                "echo hi",
                987654321,
                0,
                1,
                "1G",
                "1G",
                "q",
                workspace,
                os.path.join(workspace, "job.log"),
                extras={"body": "echo hi"},
            )
        self.assertEqual(rc, 1)

    def test_remote_non_slurm_is_refused(self):
        workspace = tempfile.mkdtemp(prefix="bq-remote-lsf-")
        fake_model = SimpleNamespace(
            submit_job=lambda *a, extras=None: "12",
            query_job_status=lambda *a, extras=None: 0,
            fetch_results=lambda *a, extras=None: True,
            cancel_job=lambda *a, extras=None: 1,
        )
        with patch("worker.cluster_support.dispatch", return_value=fake_model):
            rc = cluster_main(
                "LSF",
                "echo hi",
                1,
                0,
                1,
                "1G",
                "1G",
                "q",
                workspace,
                os.path.join(workspace, "job.log"),
                extras={"remote": {"host": "hpc"}, "body": "echo hi"},
            )
        self.assertEqual(rc, 1)

    def test_submit_uses_extras_body_as_protocol(self):
        captured = {}

        def submit(protocol, *args, extras=None):
            captured["protocol"] = protocol
            return "12"

        fake_model = SimpleNamespace(
            submit_job=submit,
            query_job_status=lambda *a, extras=None: 0,
            fetch_results=lambda *a, extras=None: True,
            cancel_job=lambda *a, extras=None: 1,
        )
        workspace = tempfile.mkdtemp(prefix="bq-body-")
        with patch("worker.cluster_support.dispatch", return_value=fake_model), patch(
            "worker.cluster_support._sync_job_status", return_value=True
        ):
            rc = cluster_main(
                "LSF",
                "bash /tmp/.bq_step_0.sh",
                2,
                0,
                1,
                "1G",
                "1G",
                "q",
                workspace,
                os.path.join(workspace, "job.log"),
                extras={"body": "echo from-body\n"},
            )
        self.assertEqual(rc, 0)
        self.assertEqual(captured["protocol"], "echo from-body\n")

    def test_unknown_status_streak_fails(self):
        fake_model = SimpleNamespace(
            submit_job=lambda *a, extras=None: "12",
            query_job_status=lambda *a, extras=None: Slurm.STATUS_UNKNOWN,
            fetch_results=lambda *a, extras=None: True,
            cancel_job=lambda *a, extras=None: 1,
        )
        workspace = tempfile.mkdtemp(prefix="bq-unknown-")
        with patch("worker.cluster_support.dispatch", return_value=fake_model), patch(
            "worker.cluster_support._sync_job_status", return_value=True
        ), patch("worker.cluster_support.time.sleep"), patch(
            "worker.cluster_support.if_terminate", return_value=False
        ):
            rc = cluster_main(
                "Slurm",
                "echo hi",
                987654321,
                0,
                1,
                "1G",
                "1G",
                "q",
                workspace,
                os.path.join(workspace, "job.log"),
                extras={"body": "echo hi", "poll_max_seconds": "60"},
            )
        self.assertEqual(rc, 1)

    def test_each_poll_drops_broken_connection(self):
        # if_terminate and _sync_job_status swallow DB errors, so a dropped
        # connection must be healed by the poll loop itself.
        events = []
        statuses = iter([1, 0])

        def query(*_a, extras=None):
            events.append("poll")
            return next(statuses)

        fake_model = SimpleNamespace(
            submit_job=lambda *a, extras=None: "12",
            query_job_status=query,
            fetch_results=lambda *a, extras=None: True,
            cancel_job=lambda *a, extras=None: 1,
        )
        workspace = tempfile.mkdtemp(prefix="bq-heal-")
        with patch("worker.cluster_support.dispatch", return_value=fake_model), patch(
            "worker.cluster_support._sync_job_status", return_value=True
        ), patch("worker.cluster_support.time.sleep"), patch(
            "worker.cluster_support.if_terminate", return_value=False
        ), patch(
            "worker.cluster_support.close_old_connections",
            side_effect=lambda: events.append("heal"),
        ):
            rc = cluster_main(
                "Slurm",
                "echo hi",
                987654321,
                0,
                1,
                "1G",
                "1G",
                "q",
                workspace,
                os.path.join(workspace, "job.log"),
                extras={"body": "echo hi"},
            )
        self.assertEqual(rc, 0)
        self.assertEqual(events, ["heal", "poll", "heal", "poll"])

    def test_user_terminate_returns_interrupt_sentinel(self):
        from worker.queue.constants import STEP_USER_INTERRUPTED

        fake_model = SimpleNamespace(
            submit_job=lambda *a, extras=None: "12",
            query_job_status=lambda *a, extras=None: 1,
            fetch_results=lambda *a, extras=None: True,
            cancel_job=lambda *a, extras=None: 1,
        )
        workspace = tempfile.mkdtemp(prefix="bq-stop-")
        with patch("worker.cluster_support.dispatch", return_value=fake_model), patch(
            "worker.cluster_support._sync_job_status", return_value=True
        ), patch("worker.cluster_support.time.sleep"), patch(
            "worker.cluster_support.if_terminate", return_value=True
        ):
            rc = cluster_main(
                "Slurm",
                "echo hi",
                987654321,
                0,
                1,
                "1G",
                "1G",
                "q",
                workspace,
                os.path.join(workspace, "job.log"),
                extras={"body": "echo hi"},
            )
        self.assertEqual(rc, STEP_USER_INTERRUPTED)

    def test_stopped_job_is_not_a_failure_when_slurm_already_cancelled(self):
        from worker.queue.constants import STEP_USER_INTERRUPTED

        fake_model = SimpleNamespace(
            submit_job=lambda *a, extras=None: "12",
            query_job_status=lambda *a, extras=None: -1,
            fetch_results=lambda *a, extras=None: False,
            cancel_job=lambda *a, extras=None: 1,
        )
        workspace = tempfile.mkdtemp(prefix="bq-stop-failed-")
        with patch("worker.cluster_support.dispatch", return_value=fake_model), patch(
            "worker.cluster_support._sync_job_status", return_value=True
        ), patch("worker.cluster_support.if_terminate", return_value=True):
            rc = cluster_main(
                "Slurm",
                "echo hi",
                34785,
                0,
                1,
                "1G",
                "1G",
                "q",
                workspace,
                os.path.join(workspace, "job.log"),
                extras={"body": "echo hi"},
            )
        self.assertEqual(rc, STEP_USER_INTERRUPTED)
        calls = {"n": 0}
        order = []

        def query(*_args, extras=None):
            calls["n"] += 1
            return 0 if calls["n"] > 1 else 2

        def release(job_id, extras=None):
            order.append("release")

        def fetch(*_a, extras=None):
            order.append("fetch")
            return True

        fake_model = SimpleNamespace(
            submit_job=lambda *_a, extras=None: "12",
            query_job_status=query,
            fetch_results=fetch,
            cancel_job=lambda *_a, extras=None: 1,
            release_job_status=release,
        )
        workspace = tempfile.mkdtemp(prefix="bq-pace-")
        with patch("worker.cluster_support.dispatch", return_value=fake_model), patch(
            "worker.cluster_support._sync_job_status", return_value=True
        ), patch("worker.cluster_support.time.sleep") as slept, patch(
            "worker.cluster_support.if_terminate", return_value=False
        ):
            rc = cluster_main(
                "Slurm",
                "echo hi",
                4,
                0,
                1,
                "1G",
                "1G",
                "q",
                workspace,
                os.path.join(workspace, "job.log"),
                extras={"body": "echo hi"},
            )
        self.assertEqual(rc, 0)
        slept.assert_not_called()
        self.assertEqual(order[:2], ["release", "fetch"])

    def test_other_backends_still_pause_between_polls(self):
        calls = {"n": 0}

        def query(*_args, extras=None):
            calls["n"] += 1
            return 0 if calls["n"] > 1 else 2

        fake_model = SimpleNamespace(
            submit_job=lambda *_a, extras=None: "12",
            query_job_status=query,
            fetch_results=lambda *_a, extras=None: True,
            cancel_job=lambda *_a, extras=None: 1,
        )
        workspace = tempfile.mkdtemp(prefix="bq-pause-")
        with patch("worker.cluster_support.dispatch", return_value=fake_model), patch(
            "worker.cluster_support._sync_job_status", return_value=True
        ), patch("worker.cluster_support.time.sleep") as slept, patch(
            "worker.cluster_support.if_terminate", return_value=False
        ):
            rc = cluster_main(
                "LSF",
                "echo hi",
                4,
                0,
                1,
                "1G",
                "1G",
                "q",
                workspace,
                os.path.join(workspace, "job.log"),
                extras={"body": "echo hi"},
            )
        self.assertEqual(rc, 0)
        slept.assert_called_once_with(30)

    def test_running_array_copies_finished_tasks_before_the_final_fetch(self):
        calls = {"n": 0}
        order = []

        def query(*_args, extras=None):
            calls["n"] += 1
            return 0 if calls["n"] > 1 else 1

        fake_model = SimpleNamespace(
            submit_job=lambda *_a, extras=None: "12",
            query_job_status=query,
            fetch_finished_tasks=lambda *_a, extras=None: order.append("partial"),
            fetch_results=lambda *_a, extras=None: order.append("final") or True,
            cancel_job=lambda *_a, extras=None: 1,
        )
        workspace = tempfile.mkdtemp(prefix="bq-partial-fetch-")
        with patch("worker.cluster_support.dispatch", return_value=fake_model), patch(
            "worker.cluster_support._sync_job_status", return_value=True
        ), patch("worker.cluster_support.if_terminate", return_value=False):
            rc = cluster_main(
                "Slurm",
                "echo hi",
                4,
                0,
                1,
                "1G",
                "1G",
                "q",
                workspace,
                os.path.join(workspace, "job.log"),
                extras={"body": "echo hi", "array": "1-2"},
            )
        self.assertEqual(rc, 0)
        self.assertEqual(order, ["partial", "final"])


class IfTerminateTests(unittest.TestCase):
    def test_missing_job_row_is_a_stop(self):
        if not _DJANGO_OK:
            self.skipTest(_DJANGO_ERR)
        from QueueDB.models import Job
        from worker.cluster_support import if_terminate

        with patch("worker.cluster_support.Job") as job_model:
            job_model.DoesNotExist = Job.DoesNotExist
            job_model.objects.get.side_effect = Job.DoesNotExist
            self.assertTrue(if_terminate(9))

    def test_database_error_does_not_cancel_cluster_work(self):
        if not _DJANGO_OK:
            self.skipTest(_DJANGO_ERR)
        from QueueDB.models import Job
        from worker.cluster_support import if_terminate

        with patch("worker.cluster_support.Job") as job_model:
            job_model.DoesNotExist = Job.DoesNotExist
            job_model.objects.get.side_effect = RuntimeError("db down")
            self.assertFalse(if_terminate(9))
