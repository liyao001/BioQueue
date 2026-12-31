# @Author: Li Yao
# @Date: 12/01/16


from django.contrib.auth.models import User
from django.db import models
from django.db.models.signals import post_save, pre_delete
from django.dispatch import receiver
from django.utils.translation import gettext_lazy as _

_YES = 1
_NO = 0

_PD_DISK = 1
_PD_MEM = 2
_PD_CPU = 3
_PD_VRTMEM = 4
PREDICTION_CHOICES = (
    (_PD_DISK, "Disk"),
    (_PD_MEM, "Memory"),
    (_PD_CPU, "CPU"),
    (_PD_VRTMEM, "Virtual Memory"),
)

CHECKPOINT_CHOICES = (
    (0, "Ok"),
    (1, "Disk"),
    (2, "Memory"),
    (3, "CPU"),
    (4, "Former"),
    (5, "Peer"),
    (6, "Virtual Memory"),
)

YES_OR_NO = ((0, "No"), (1, "Yes"))

OPERATIONS_FOR_AUDITION = (
    (0, "Created a job"),
    (1, "Rerun a job"),
    (2, "Resumed a job"),
    (3, "Finished a job"),
    (4, "Deleted a job"),
)


class JobStatus(models.IntegerChoices):
    WRONG = -3, _("Failed")
    RESOURCELOCK = -2, _("Waiting for resources")
    FINISHED = -1, _("Finished")
    WAITING = 0, _("Waiting")
    RUNNING = 1, _("Running")
    INTERRUPTED = 2, _("Interrupted")


class HookState(models.IntegerChoices):
    """Post-finish hooks of a job's latest run (QueueDB.protocol_hooks)."""

    NONE = 0, _("No hooks owed")
    PENDING = 1, _("Hooks owed")
    RUNNING = 2, _("Hooks running")


_JS_WRONG = JobStatus.WRONG.value
_JS_RESOURCELOCK = JobStatus.RESOURCELOCK.value
_JS_FINISHED = JobStatus.FINISHED.value
_JS_WAITING = JobStatus.WAITING.value
_JS_RUNNING = JobStatus.RUNNING.value
_JS_INTERRUPTED = JobStatus.INTERRUPTED.value
JOB_STATUS = JobStatus.choices
# The worker still owns a job in these states. Deleting the row leaves the
# process or cluster submission with nothing that can stop it.
LIVE_JOB_STATUSES = (JobStatus.RUNNING, JobStatus.RESOURCELOCK)


class LiveJobError(Exception):
    """Deleting this job would orphan a process the worker is still running."""

    def __init__(self, job_id, status):
        self.job_id = job_id
        self.status = status
        if status == JobStatus.RESOURCELOCK:
            detail = "It is waiting for resources."
        else:
            detail = "It is still running."
        super().__init__("Stop job #{} before deleting it. {}".format(job_id, detail))


class _OwnerModel(models.Model):
    user = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        blank=True,
        null=True,
        related_name="%(app_label)s_%(class)s_related",
    )

    class Meta:
        abstract = True

    def check_owner(self, user, read_only=True):
        """
        Check whether the requesting user has the permission to read/change the record

        :param user: int or User
            either or int (id of the user) or a User object
        :param read_only: bool
            If the ongoing operation only requires for read permission
        :return:
        has_perm : bool
            True for having permission to access the record
        """
        if not isinstance(user, User):
            if type(user) is int:
                user = User.objects.get(id=user)
            else:
                raise AssertionError("user should be a User object or an integer")
        if self.user is None:
            if read_only:  # public
                return True
            else:
                if user.is_staff:
                    return True
                else:
                    return False
        elif int(self.user.id) == user.id or user.is_staff:  # owner
            return True
        else:
            return False


class Slave(models.Model):
    name = models.CharField(max_length=100, unique=True)
    comment = models.TextField()
    is_master = models.SmallIntegerField(default=0, choices=((0, "No"), (1, "Yes")))
    ssh_connection = models.CharField(
        max_length=1024,
        null=True,
        blank=True,
        help_text="Provide ssh connection info for fabric if this is a remote node",
    )
    ssh_user = models.CharField(
        max_length=1024, null=True, blank=True, help_text="SSH user"
    )
    ssh_key = models.CharField(
        max_length=2048, null=True, blank=True, help_text="SSH private key file"
    )
    cluster_manager = models.SmallIntegerField(
        choices=(
            (0, "Local"),
            (1, "Slurm"),
            (2, "LSF"),
            (3, "TorquePBS"),
            (4, "HTCondor"),
        ),
        default=0,
        help_text=(
            "Local runs the command on this machine. A cluster manager runs "
            "its commands here when SSH host is blank. Slurm uses SSH when a host is set."
        ),
    )
    cluster_manager_path = models.CharField(
        max_length=2048,
        null=True,
        blank=True,
        default="",
        help_text="Directory containing sbatch, scontrol, and sacct. Blank uses cluster.bin_prefix.",
    )
    stage_in = models.SmallIntegerField(
        null=True,
        blank=True,
        default=None,
        choices=((0, "Off"), (1, "On")),
        help_text="Blank inherits cluster.stage_in from custom.conf.",
    )
    scripts_dir = models.CharField(
        max_length=2048,
        blank=True,
        default="",
        help_text="Shared directory on the cluster for uploaded sbatch scripts.",
    )
    result_root = models.CharField(
        max_length=2048,
        blank=True,
        default="",
        help_text="Shared directory the worker fetches results from.",
    )
    log_root = models.CharField(
        max_length=2048,
        blank=True,
        default="",
        help_text="Shared directory for Slurm stdout and stderr.",
    )
    workdir = models.CharField(
        max_length=2048,
        blank=True,
        default="",
        help_text="Optional shared working directory. Blank uses the scripts directory.",
    )

    def cluster_label(self):
        names = {
            0: "Local",
            1: "Slurm",
            2: "LSF",
            3: "Torque/PBS",
            4: "HTCondor",
        }
        if not self.cluster_manager:
            return "Local"
        name = names.get(self.cluster_manager, "Local")
        if str(self.ssh_connection or "").strip():
            return "%s, remote" % name
        return "%s, direct" % name

    def __str__(self):
        return self.name


class Audition(_OwnerModel):
    operation = models.CharField(max_length=50)
    related_job = models.ForeignKey("Job", on_delete=models.SET_NULL, null=True)
    job_name = models.CharField(max_length=100)
    job_ver = models.IntegerField(null=True, default=0)
    prev_par = models.TextField()
    new_par = models.TextField()
    prev_input = models.TextField()
    current_input = models.TextField()
    protocol = models.CharField(max_length=100)
    protocol_ver = models.CharField(max_length=100)
    resume_point = models.SmallIntegerField(default=-1)
    create_time = models.DateTimeField(auto_now_add=True)
    comments = models.TextField(null=True)


class VirtualEnvironment(_OwnerModel):
    """Virtual Environment Table
    Save VEs which can be activated by source command
    """

    name = models.CharField(max_length=50)
    ve_type = models.CharField(
        choices=(("conda", "conda"), ("venv", "venv")), max_length=10, default="conda"
    )
    value = models.TextField()
    activation_command = models.TextField(null=True, blank=True)
    recipe = models.TextField(blank=True, default="")

    class Meta:
        try:
            constraints = [
                models.UniqueConstraint(fields=["name", "user"], name="unique_name")
            ]
        except Exception:
            unique_together = ("name", "user")

    def __str__(self):
        return self.name


class Prediction(models.Model):
    """Prediction Table
    Save linear model for memory, output size
    Or average, sd for CPU
    """

    step_hash = models.CharField(max_length=50, db_index=True)
    a = models.CharField(max_length=50, blank=True, null=True)
    b = models.CharField(max_length=50, blank=True, null=True)
    r = models.CharField(max_length=50, blank=True, null=True)
    create_time = models.DateTimeField(auto_now_add=True)
    type = models.SmallIntegerField(choices=PREDICTION_CHOICES)

    def __str__(self):
        return self.step_hash

    def step_name(self):
        """
        step = Protocol.objects.filter(hash=self.step_hash)
        return step[0].software+' '+step[0].parameter
        """
        steps = Step.objects.filter(hash=self.step_hash)
        step_key = None
        if steps:
            step_key = steps[0]
        if step_key:
            return step_key.software + " " + step_key.parameter
        else:
            return ""

    step_name.admin_order_field = "step_hash"


class Step(_OwnerModel):
    """Protocol Table
    Save steps for protocol
    """

    software = models.CharField(max_length=128)
    parameter = models.TextField()
    specify_output = models.CharField(max_length=50, blank=True, null=True)
    parent = models.ForeignKey("ProtocolList", on_delete=models.CASCADE)
    hash = models.CharField(max_length=50)
    step_order = models.SmallIntegerField(default=1)
    env = models.ForeignKey(
        "VirtualEnvironment", blank=True, null=True, on_delete=models.PROTECT
    )
    force_local = models.SmallIntegerField(default=0, choices=YES_OR_NO)
    version_check = models.TextField(default="", blank=True)
    cpu_prior = models.IntegerField(default=-1, blank=True)
    mem_prior = models.IntegerField(default=-1, blank=True)
    disk_prior = models.IntegerField(default=-1, blank=True)
    gpu_step = models.SmallIntegerField(default=0, choices=((0, "CPU"), (1, "GPU")))
    step_comment = models.TextField(default="", blank=True, null=True)

    def __str__(self):
        return self.software + " " + self.parameter

    def check_parent(self, parent):
        if int(self.parent) == parent:
            return 1
        else:
            return 0

    def update_order(self, new_order):
        self.step_order = new_order
        return 1

    def update_parameter(self, new_parameter):
        import hashlib

        m = hashlib.md5(str(self.software + " " + new_parameter.strip()).encode())
        self.hash = m.hexdigest()
        self.parameter = new_parameter
        return 1


class ProtocolList(_OwnerModel):
    """Protocol List Table
    Save protocol names
    """

    name = models.CharField(max_length=500)
    description = models.TextField(null=True)
    ver = models.CharField(max_length=33, null=True)
    # Compact protocol (samples, blocks, pipeline). Empty means a plain step list.
    template = models.TextField(blank=True, default="")
    # Post-finish hooks as canonical JSON (QueueDB.protocol_hooks). Empty: none.
    hooks = models.TextField(blank=True, default="")

    def __str__(self):
        return f"{self.name} - {self.user}"


class Job(_OwnerModel):
    """Queue Table
    Save tasks
    """

    class JobAudit(models.IntegerChoices):
        OK = 0, _("Ok")
        IN_CHANGED = 1, _("Input/Parameters changed")
        PRT_CHANGED = 2, _("Protocol/Reference changed")
        OUT_CHANGED = 3, _("Output modified outside of the platform")

    parent_job = models.ForeignKey(
        "self", on_delete=models.CASCADE, null=True, editable=False
    )
    protocol = models.ForeignKey("ProtocolList", on_delete=models.CASCADE)
    protocol_ver = models.CharField(max_length=100, blank=True, null=True)
    job_name = models.CharField(max_length=100, blank=True, null=True, default="")
    input_file = models.TextField(blank=True)
    parameter = models.TextField(blank=True)
    # Optional JSON list of per-replicate records for a protocol template.
    sample_sheet = models.TextField(blank=True, default="")
    run_dir = models.TextField(null=True)
    result = models.TextField(blank=True, null=True)
    status = models.SmallIntegerField(default=JobStatus.WAITING, choices=JOB_STATUS)
    update_time = models.DateTimeField(auto_now=True)
    create_time = models.DateTimeField(auto_now_add=True)
    resume = models.SmallIntegerField(default=0)
    ter = models.SmallIntegerField(default=_NO, choices=YES_OR_NO)
    audit = models.SmallIntegerField(default=_NO, choices=JobAudit.choices)
    wait_for = models.SmallIntegerField(default=0, choices=CHECKPOINT_CHOICES)
    workspace = models.ForeignKey(
        "Workspace", blank=True, null=True, on_delete=models.PROTECT
    )
    locked = models.SmallIntegerField(
        choices=((1, "Locked"), (0, "Not locked")), default=0
    )
    comments = models.TextField(blank=True, null=True)
    is_gpu_job = models.SmallIntegerField(
        default=0, choices=((0, "CPU job"), (1, "GPU job"))
    )
    version = models.IntegerField(default=-1, blank=True, null=True)
    slave = models.ForeignKey(
        "Slave", null=True, on_delete=models.DO_NOTHING, blank=True
    )
    array_setting = models.CharField(max_length=100, blank=True, null=True)
    # Post-finish hooks of the latest run. Only the worker writes this, with
    # conditional updates; Job.save() never does (QueueDB.protocol_hooks).
    hooks_state = models.SmallIntegerField(
        default=HookState.NONE, choices=HookState.choices, editable=False
    )
    visibility = models.SmallIntegerField(
        default=1, choices=((0, "Hide"), (1, "Visible"), (2, "Visible in workspace"))
    )
    is_executable = models.SmallIntegerField(
        default=1, choices=((0, "no"), (1, "yes")), editable=False
    )
    insitu = models.SmallIntegerField(
        default=0,
        choices=((0, "ex situ"), (1, "in situ")),
        help_text="Rerun the job in the same folder?",
    )

    def __str__(self):
        return str(self.id) + "-" + self.job_name

    def delete(self, using=None, keep_parents=False):
        self._refuse_live_delete()
        return super().delete(using=using, keep_parents=keep_parents)

    def _refuse_live_delete(self):
        # Re-read. The in-memory status can be stale, and QuerySet.delete()
        # never calls Job.delete(); the pre_delete signal uses this too.
        status = Job.objects.filter(pk=self.pk).values_list("status", flat=True).first()
        if status in LIVE_JOB_STATUSES:
            raise LiveJobError(self.pk, status)

    def _sync_array_parent(self):
        try:
            from QueueDB.array_job import sync_array_parent

            sync_array_parent(self)
        except Exception:
            import logging

            logging.getLogger("BioQueue").exception(
                "Failed to update array parent for job %s", self.pk
            )

    def terminate_job(self, sync=True):
        # Only a job the worker may still be executing should record a stop.
        # Setting ter on an already interrupted (or finished) job makes the
        # next resume kill itself and land back on Interrupted.
        if self.status in (JobStatus.WAITING, JobStatus.RUNNING, JobStatus.RESOURCELOCK):
            # Record the stop on the row itself. A dead worker never reads ter,
            # and the queue will not claim anything but Waiting.
            self.ter = 1
            self.status = JobStatus.INTERRUPTED
            self.save()
            Audition(
                operation="Terminated",
                related_job=self,
                job_ver=self.version,
                job_name=self.job_name,
                prev_par=self.parameter,
                new_par=self.parameter,
                prev_input=self.input_file,
                current_input=self.input_file,
                protocol=self.protocol.name,
                protocol_ver=self.protocol_ver,
                resume_point=self.resume,
                user=self.user,
            ).save()
            try:
                from QueueDB.notifications import notify_job

                notify_job(self, "interrupted")
            except Exception:
                pass
        if self.is_executable == 0:
            for child_job in Job.objects.filter(parent_job=self):
                child_job.terminate_job(sync=False)
            if sync:
                self._sync_array_parent()
            return
        if sync and self.parent_job_id:
            self._sync_array_parent()

    def rerun_job(self, insitu=0, sync=True):
        if not self.locked:
            self.status = 0
            self.resume = 0
            self.ter = 0
            self.protocol_ver = self.protocol.ver
            self.audit = 0
            self.insitu = insitu
            self.save()
            Audition(
                operation="Reran",
                related_job=self,
                job_name=self.job_name,
                job_ver=self.version,
                prev_par=self.parameter,
                new_par=self.parameter,
                prev_input=self.input_file,
                current_input=self.input_file,
                protocol=self.protocol.name,
                protocol_ver=self.protocol_ver,
                resume_point=self.resume,
                user=self.user,
            ).save()
            if self.is_executable == 0:
                for child_job in Job.objects.filter(parent_job=self):
                    # Outputs sit in this parent's result folder. A clean rerun
                    # removes that folder; each child clears its own subfolder
                    # when the worker starts it.
                    child_job.rerun_job(insitu, sync=False)
            if sync and (self.parent_job_id or self.is_executable == 0):
                self._sync_array_parent()

    def resume_job(self, rollback, include_finished=True, sync=True):
        """Queue this job again. ``rollback`` None keeps the current step.

        An array parent resumes each unlocked child. Finished children are
        included only when ``include_finished`` is set (a chosen step). A
        child that is running or waiting for resources is left alone.
        Returns how many jobs were queued (children, for a parent).
        """
        if self.locked:
            return 0
        if self.is_executable == 0:
            statuses = [JobStatus.WAITING, JobStatus.WRONG, JobStatus.INTERRUPTED]
            if include_finished:
                statuses.append(JobStatus.FINISHED)
            children = list(Job.objects.filter(parent_job=self, locked=0, status__in=statuses))
            if not children:
                return 0
            for child_job in children:
                child_job.resume_job(rollback, include_finished=include_finished, sync=False)
            self._write_resume(self.resume if rollback is None else rollback)
            if sync:
                self._sync_array_parent()
            return len(children)
        self._write_resume(self.resume if rollback is None else rollback)
        if sync and self.parent_job_id:
            self._sync_array_parent()
        return 1

    def _write_resume(self, rollback):
        if not self.locked:
            self.resume = rollback
            self.status = 0
            self.ter = 0
            self.protocol_ver = self.protocol.ver
            self.audit = 0
            self.save()
            Audition(
                operation="Resumed",
                related_job=self,
                job_name=self.job_name,
                job_ver=self.version,
                prev_par=self.parameter,
                new_par=self.parameter,
                prev_input=self.input_file,
                current_input=self.input_file,
                protocol=self.protocol.name,
                protocol_ver=self.protocol_ver,
                resume_point=self.resume,
                user=self.user,
            ).save()

    def set_done(self):
        if not self.locked:
            self.status = JobStatus.FINISHED
            self.save()
            Audition(
                operation="Done",
                related_job=self,
                job_name=self.job_name,
                job_ver=self.version,
                prev_par=self.parameter,
                new_par=self.parameter,
                prev_input=self.input_file,
                current_input=self.input_file,
                protocol=self.protocol.name,
                protocol_ver=self.protocol_ver,
                resume_point=self.resume,
                user=self.user,
            ).save()
            if self.user.queuedb_profile_related.notification_enabled:
                Notification(
                    msg=self.job_name + " (" + str(self.id) + ") " + "is done.",
                    user=self.user,
                ).save()
            if self.parent_job_id:
                self._sync_array_parent()

    def set_result(self, value):
        if not self.locked:
            self.result = value
            self.save()

    def set_status(self, status):
        if not self.locked:
            self.status = status
            self.save()
            if self.parent_job_id:
                self._sync_array_parent()

    def set_wait(self, for_what):
        if not self.locked:
            self.status = JobStatus.WAITING
            self.wait_for = for_what
            self.save()

    def get_result(self):
        return self.result

    def update_status(self, status):
        if not self.locked:
            self.status = status
            self.save()

    def update_inputs(self, new_inputs):
        if not self.locked:
            Audition(
                operation="Changed inputs",
                related_job=self,
                job_name=self.job_name,
                job_ver=self.version,
                prev_par=self.parameter,
                new_par=self.parameter,
                prev_input=self.input_file,
                current_input=new_inputs,
                protocol=self.protocol.name,
                protocol_ver=self.protocol_ver,
                resume_point=self.resume,
                user=self.user,
            ).save()
            self.input_file = new_inputs
            self.audit = 1
            self.save()

    def update_parameter(self, new_par):
        if not self.locked:
            Audition(
                operation="Changed parameters",
                related_job=self,
                job_name=self.job_name,
                job_ver=self.version,
                prev_par=self.parameter,
                new_par=new_par,
                prev_input=self.input_file,
                current_input=self.input_file,
                protocol=self.protocol.name,
                protocol_ver=self.protocol_ver,
                resume_point=self.resume,
                user=self.user,
            ).save()
            self.parameter = new_par
            self.audit = 1
            self.save()

    def update_comments(self, new_comments):
        if not self.locked:
            Audition(
                operation="Changed comments",
                related_job=self,
                job_name=self.job_name,
                job_ver=self.version,
                prev_par=self.parameter,
                new_par=self.parameter,
                prev_input=self.input_file,
                current_input=self.input_file,
                protocol=self.protocol.name,
                protocol_ver=self.protocol_ver,
                resume_point=self.resume,
                user=self.user,
                comments=new_comments or "",
            ).save()
            self.comments = new_comments
            self.audit = 0  # update comments does not trigger audit
            self.save()

    def save(self, *args, **kwargs):
        if "update_fields" in kwargs:
            kwargs["update_fields"] = list(
                set(
                    list(kwargs["update_fields"])
                    + [
                        "update_time",
                    ]
                )
            )
        elif (
            not args
            and not self._state.adding
            and self.pk is not None
            and not kwargs.get("force_insert")
            and Job.objects.filter(pk=self.pk).exists()
        ):
            # A stale instance must not undo a worker's claim on the hooks.
            kwargs["update_fields"] = _job_save_fields()
        return super().save(*args, **kwargs)

    class Meta:
        ordering = [
            "id",
        ]


def _job_save_fields():
    """Fields a whole-row Job.save() writes: all but the hooks state."""
    return [
        field.name
        for field in Job._meta.concrete_fields
        if not field.primary_key and field.name != "hooks_state"
    ]


# class PostJobHook(_OwnerModel):
#     """Hooks for different protocols

#     """
#     protocol = models.ForeignKey(ProtocolList, on_delete=models.CASCADE)
#     display_text = models.CharField(max_length=100)
#     display_style = models.CharField(default="btn btn-primary px-2 py-0")
#     action = models.CharField(max_length=100)


class Reference(_OwnerModel):
    """Reference Table
    Save custom references
    """

    name = models.CharField(max_length=255)
    path = models.CharField(max_length=500)
    description = models.TextField()

    def __str__(self):
        return self.name


class Training(models.Model):
    """Training Table
    Save training items
    """

    step_hash = models.CharField(max_length=50, db_index=True)
    input = models.CharField(max_length=50, blank=True, null=True)
    output = models.CharField(max_length=50, blank=True, null=True)
    mem = models.CharField(max_length=50, blank=True, null=True)
    vrt_mem = models.CharField(max_length=50, blank=True, null=True)
    cpu = models.CharField(max_length=50, blank=True, null=True)
    create_time = models.DateTimeField(auto_now_add=True)
    lock = models.SmallIntegerField(default=1)

    def __str__(self):
        return self.step_hash

    def step_name(self):
        steps = Step.objects.filter(hash=self.step_hash)
        step_key = None
        if steps:
            step_key = steps[0]
        if step_key:
            return step_key.software + " " + step_key.parameter
        else:
            return "Step missing"

    def update_cpu_mem(self, cpu, mem, vrt_mem):
        self.mem = mem
        self.cpu = cpu
        self.vrt_mem = vrt_mem
        self.save()

    def mem_in_gb(self):
        if self.mem:
            try:
                return str(round(float(self.mem) / 1024 / 1024 / 1024, 2)) + "GB"
            except Exception:
                return ""
        else:
            return "-"

    def vrt_mem_in_gb(self):
        if self.vrt_mem:
            try:
                return str(round(float(self.vrt_mem) / 1024 / 1024 / 1024, 2)) + "GB"
            except Exception:
                return ""
        else:
            return "-"

    step_name.admin_order_field = "step"


class Experiment(models.Model):
    name = models.CharField(max_length=300)
    required_fields = models.TextField()
    file_support = models.CharField(null=True, blank=True, max_length=500)

    def __str__(self):
        return self.name


class Profile(models.Model):
    from uuid import uuid4

    user = models.OneToOneField(
        User, on_delete=models.CASCADE, related_name="%(app_label)s_%(class)s_related"
    )
    delegate = models.ForeignKey(
        User, on_delete=models.CASCADE, related_name="%(app_label)s_delegate_related"
    )
    api_key = models.CharField(default=uuid4, max_length=64, unique=True)
    api_secret = models.CharField(default=uuid4, max_length=64)
    upload_folder = models.CharField(default="", blank=True, max_length=1024)
    archive_folder = models.CharField(default="", blank=True, max_length=1024)
    notification_enabled = models.SmallIntegerField(
        choices=((0, "No"), (1, "Yes")), default=0
    )

    def __str__(self):
        return self.user.username

    def check_owner(self, user, read_only=True):
        """
        Check whether the requesting user has the permission to read/change the record

        :param user: int or User
            either or int (id of the user) or a User object
        :param read_only: bool
            If the ongoing operation only requires for read permission
        :return:
        has_perm : bool
            True for having permission to access the record
        """
        if not isinstance(user, User):
            if type(user) is int:
                user = User.objects.get(id=user)
            else:
                raise AssertionError("user should be a User object or an integer")
        if self.user is None:
            if read_only:  # public
                return True
            else:
                if user.is_staff:
                    return True
                else:
                    return False
        elif int(self.user.id) == user.id or user.is_staff:  # owner
            return True
        else:
            return False


class CrossAccess(_OwnerModel):
    grantee = models.ForeignKey(User, on_delete=models.PROTECT)
    allow_read = models.SmallIntegerField(
        choices=((0, "Deny"), (1, "Allow")), default=1
    )
    allow_write = models.SmallIntegerField(
        choices=((0, "Deny"), (1, "Allow")), default=0
    )

    def __str__(self):
        return "%s -> %s" % (self.user.username, self.grantee.username)


class ProtocolShortcut(_OwnerModel):
    """configurable ui shortcut links for protocols"""

    protocol = models.ForeignKey(
        "ProtocolList",
        on_delete=models.CASCADE,
        related_name="%(app_label)s_%(class)s_related",
        null=True,
        blank=True,
    )
    label = models.CharField(max_length=200)
    href_template = models.TextField(
        help_text="url template, may include {id} placeholder for job id"
    )
    params_template = models.TextField(
        blank=True,
        null=True,
        help_text="optional extra path or query, may include {id}",
    )
    order = models.PositiveIntegerField(default=0)
    active = models.SmallIntegerField(
        default=1, choices=((0, "inactive"), (1, "active"))
    )

    class Meta(_OwnerModel.Meta):
        indexes = [
            models.Index(fields=["protocol", "order"], name="shortcut_protocol_order"),
        ]
        ordering = ["protocol", "order", "id"]

    def __str__(self):
        return f"{self.protocol_id}:{self.label}"


class Notification(_OwnerModel):
    msg = models.CharField(max_length=500)


class NotificationHook(models.Model):
    """Per-user outbound notification (Discord, Telegram, email, and similar).

    ``events`` is a comma-separated list of ``started``, ``finished``, ``failed``,
    and ``interrupted``. ``config`` is JSON with provider-specific secrets.
    The worker reads these rows when a job changes status.
    """

    user = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name="notification_hooks",
    )
    name = models.CharField(max_length=80)
    provider = models.CharField(max_length=32)
    enabled = models.SmallIntegerField(default=1, choices=YES_OR_NO)
    events = models.CharField(max_length=120, default="finished,failed,interrupted")
    config = models.TextField(blank=True, default="")
    create_time = models.DateTimeField(auto_now_add=True)
    update_time = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["id"]
        indexes = [
            models.Index(fields=["user", "enabled"], name="notifhook_user_enabled"),
        ]

    def __str__(self):
        return "{} ({})".format(self.name, self.provider)

    def event_keys(self):
        return [part for part in (self.events or "").split(",") if part]

    def event_label_text(self):
        from QueueDB.notifications import event_labels

        return event_labels(self.events)

    def provider_label(self):
        from QueueDB.notifications import provider_label

        return provider_label(self.provider)

    def destination_summary(self):
        from QueueDB.notifications import destination_summary

        return destination_summary(self.provider, self.config)


class ApiIdempotency(models.Model):
    """Stored response for one agent POST, keyed by account and Idempotency-Key.

    A retry with the same key and the same body returns this response instead of
    creating another job or protocol. ``status_code`` 0 means the first request
    has not finished.
    """

    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name="api_idempotency")
    key = models.CharField(max_length=200)
    request_hash = models.CharField(max_length=64)
    status_code = models.PositiveSmallIntegerField(default=0)
    response_body = models.TextField(blank=True, default="")
    created = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["user", "key"], name="api_idempotency_user_key"),
        ]


@receiver(post_save, sender=User)
def create_user_profile(sender, instance, created, **kwargs):
    if created:
        Profile.objects.create(user=instance, delegate=instance)


@receiver(post_save, sender=User)
def save_user_profile(sender, instance, **kwargs):
    try:
        instance.queuedb_profile_related.save()
    except Exception as e:
        print(e)


@receiver(post_save, sender=Job)
def job_audition(sender, instance, created, **kwargs):
    if created:
        Audition(
            operation="Created a new job",
            related_job=instance,
            job_name=instance.job_name,
            prev_par=instance.parameter,
            new_par=instance.parameter,
            prev_input=instance.input_file,
            current_input=instance.input_file,
            protocol=instance.protocol.name,
            protocol_ver=instance.protocol_ver,
            resume_point=instance.resume,
            user=instance.user,
        ).save()
    else:
        pass


class Sample(_OwnerModel):
    name = models.CharField(max_length=500)
    file_path = models.TextField()  # real file path with uploads as prefix
    inner_path = models.TextField()  # file path without uploads as prefix
    experiment = models.ForeignKey(
        Experiment,
        on_delete=models.PROTECT,
        related_name="%(app_label)s_%(class)s_related",
    )
    attribute = models.TextField(blank=True, null=True)
    create_time = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return self.name


class FileArchive(_OwnerModel):
    protocol = models.ForeignKey(
        "ProtocolList",
        on_delete=models.PROTECT,
        related_name="%(app_label)s_%(class)s_related",
    )
    protocol_ver = models.CharField(max_length=33, null=True)
    inputs = models.TextField()
    files = models.TextField()
    file_md5s = models.TextField()
    job = models.ForeignKey(Job, on_delete=models.PROTECT, null=True, blank=True)
    raw_files = models.TextField(null=True, blank=True)
    audit = models.SmallIntegerField(default=0)
    description = models.TextField(null=True, blank=True)
    comment = models.TextField(null=True, blank=True)
    status = models.SmallIntegerField(default=0)
    archive_file = models.TextField(null=True, blank=True)
    create_time = models.DateTimeField(auto_now_add=True)
    shared_with = models.TextField(null=True, blank=True)
    file_id_remote = models.TextField(null=True, blank=True, default="ph")


class Workspace(_OwnerModel):
    name = models.CharField(max_length=255)
    description = models.TextField(null=True, blank=True)
    create_time = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return "%s - %s" % (self.name, self.user)


# Backward-compatible proxies with new names
class Protocol(ProtocolList):
    class Meta(ProtocolList.Meta):
        proxy = True
        verbose_name = "Protocol"
        verbose_name_plural = "Protocols"


class Environment(VirtualEnvironment):
    class Meta(VirtualEnvironment.Meta):
        proxy = True
        verbose_name = "Environment"
        verbose_name_plural = "Environments"


def _recompute_protocol_ver(proto):
    try:
        import hashlib
        import json

        template = (getattr(proto, "template", None) or "").strip()
        if template:
            payload = template
        else:
            steps = (
                Step.objects.filter(parent=proto)
                .values("step_order", "software", "parameter")
                .order_by("step_order", "id")
            )
            canon = [
                {
                    "order": int(s["step_order"]),
                    "software": s["software"],
                    "parameter": (s["parameter"] or ""),
                }
                for s in steps
            ]
            payload = json.dumps(canon, separators=(",", ":"), ensure_ascii=False)
        # Stored scripts and assets change what a step runs. A protocol with
        # no files keeps the hash it had before bundles existed.
        try:
            from QueueDB.protocol_bundle import bundle_digest

            digest = bundle_digest(proto.id)
        except Exception:
            digest = ""
        if digest:
            payload += "\nbundle:" + digest
        # Hooks run after every job. A protocol without hooks keeps its hash.
        hooks = (getattr(proto, "hooks", None) or "").strip()
        if hooks:
            payload += "\nhooks:" + hooks
        sig = hashlib.md5(payload.encode("utf-8")).hexdigest()
        if proto.ver != sig:
            proto.ver = sig
            proto.save(update_fields=["ver"])
    except Exception:
        # never block step save on version update
        pass


@receiver(post_save, sender=Step)
def step_changed(sender, instance, created, **kwargs):
    try:
        _recompute_protocol_ver(instance.parent)
    except Exception:
        pass


def blocking_live_jobs(instances):
    """Live jobs that deleting ``instances`` would remove, including cascades."""
    job_ids = []
    protocol_ids = []
    for obj in instances:
        if isinstance(obj, Job) and obj.pk:
            job_ids.append(obj.pk)
        elif isinstance(obj, ProtocolList) and obj.pk:
            protocol_ids.append(obj.pk)
    found = {}
    if protocol_ids:
        for job in Job.objects.filter(protocol_id__in=protocol_ids, status__in=LIVE_JOB_STATUSES):
            found[job.pk] = job
    if job_ids:
        seen = set(job_ids)
        frontier = list(job_ids)
        for job in Job.objects.filter(pk__in=job_ids, status__in=LIVE_JOB_STATUSES):
            found[job.pk] = job
        while frontier:
            children = list(Job.objects.filter(parent_job_id__in=frontier))
            frontier = []
            for child in children:
                if child.pk in seen:
                    continue
                seen.add(child.pk)
                if child.status in LIVE_JOB_STATUSES:
                    found[child.pk] = child
                frontier.append(child.pk)
    return list(found.values())


@receiver(pre_delete, sender=Job, dispatch_uid="job_refuse_live_delete")
def job_refuse_live_delete(sender, instance, **kwargs):
    # Covers instance.delete(), QuerySet.delete(), and cascades from a parent
    # job, a protocol, or the owning user. Runs before any DELETE SQL.
    instance._refuse_live_delete()


@receiver(pre_delete, sender=Sample, dispatch_uid="sample_delete_signal")
def remove_sample_links(sender, instance, using, **kwargs):
    """
    Check the existence of symbolic links to the sample
    and if there's any, remove them

    Parameters
    ----------
    sender :
    instance :
    using :
    kwargs :

    Returns
    -------

    """
    import base64
    import os

    if (
        instance.user.queuedb_profile_related.delegate.queuedb_profile_related.upload_folder
        != ""
    ):
        for file in instance.inner_path.split(";"):
            # users_upload_path = os.path.join(get_config('env', 'workspace'),
            #                                  str(instance.user.profile.delegate.id),
            #                                  "uploads")
            users_upload_path = "t"
            potential_link_path = os.path.join(
                users_upload_path,
                os.path.split(base64.b64decode(file).decode("utf-8"))[1],
            )

            # make sure the file exist and it's a symbolic link
            if os.path.exists(potential_link_path) and os.path.islink(
                potential_link_path
            ):
                os.remove(potential_link_path)


# import plugin models
