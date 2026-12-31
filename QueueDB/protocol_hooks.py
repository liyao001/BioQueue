"""Post-finish hooks: shell scripts a protocol runs after each of its jobs ends.

A protocol stores its hooks as canonical JSON in ``ProtocolList.hooks``::

    {"on_success": "...", "on_failure": "...", "always": "...",
     "on_array_done": "...", "timeout": 600}

Every key is optional. The worker runs the hooks on the worker machine, in the
job's result folder, once the job reaches a terminal status:

* Finished: ``on_success``, then ``always``
* Failed: ``on_failure``, then ``always``
* Interrupted (a user Stop): ``always``
* An array parent whose children have all stopped: ``on_array_done``

Hooks run only for a run that started a step. A job that the worker marks
failed while recovering from a crash runs no hooks. ``Job.hooks_state`` tracks
whether the latest run owes hooks or is running them (worker/queue/hooks.py).
A failing hook is logged and recorded in the job history. It never changes the
job's status.

The UI validates hooks with :func:`normalize_hooks`; the worker reads them with
:func:`load_hooks`. Keep both on this module so they agree.
"""
from __future__ import annotations

import json

from QueueDB.models import JobStatus

JOB_EVENTS = ("on_success", "on_failure", "always")
ARRAY_EVENTS = ("on_array_done",)
HOOK_EVENTS = JOB_EVENTS + ARRAY_EVENTS

DEFAULT_TIMEOUT = 600
MAX_TIMEOUT = 24 * 3600
MAX_SCRIPT_LENGTH = 20000

TERMINAL_STATUSES = (JobStatus.FINISHED, JobStatus.WRONG, JobStatus.INTERRUPTED)

STATUS_NAMES = {
    JobStatus.FINISHED: "finished",
    JobStatus.WRONG: "failed",
    JobStatus.INTERRUPTED: "interrupted",
}

_JOB_EVENTS_FOR_STATUS = {
    JobStatus.FINISHED: ("on_success", "always"),
    JobStatus.WRONG: ("on_failure", "always"),
    JobStatus.INTERRUPTED: ("always",),
}


class ProtocolHookError(ValueError):
    """Hooks a user entered are not valid."""


def _script(value, event):
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ProtocolHookError("Hook {} must be a shell script (text).".format(event))
    if "\x00" in value:
        raise ProtocolHookError("Hook {} contains a NUL character.".format(event))
    text = value.replace("\r\n", "\n").replace("\r", "\n")
    if len(text) > MAX_SCRIPT_LENGTH:
        raise ProtocolHookError(
            "Hook {} is longer than {} characters.".format(event, MAX_SCRIPT_LENGTH)
        )
    return text if text.strip() else ""


def _timeout(value):
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        raise ProtocolHookError("Hook timeout must be a number of seconds.")
    try:
        seconds = int(str(value).strip())
    except (TypeError, ValueError):
        raise ProtocolHookError("Hook timeout must be a number of seconds.") from None
    if seconds < 1 or seconds > MAX_TIMEOUT:
        raise ProtocolHookError(
            "Hook timeout must be between 1 and {} seconds.".format(MAX_TIMEOUT)
        )
    return seconds


def normalize_hooks(value):
    """Validate hooks and return their canonical JSON. No hooks returns ``""``.

    ``value`` may be a dict, a JSON string, or None.
    """
    if value is None:
        return ""
    if isinstance(value, str):
        if not value.strip():
            return ""
        try:
            value = json.loads(value)
        except json.JSONDecodeError:
            raise ProtocolHookError("Hooks must be a JSON object.") from None
    if not isinstance(value, dict):
        raise ProtocolHookError("Hooks must be a JSON object.")
    unknown = sorted(set(value) - set(HOOK_EVENTS) - {"timeout"})
    if unknown:
        raise ProtocolHookError(
            "Unknown hook {}. Use {} or timeout.".format(
                ", ".join(unknown), ", ".join(HOOK_EVENTS)
            )
        )
    kept = {}
    for event in HOOK_EVENTS:
        script = _script(value.get(event), event)
        if script:
            kept[event] = script
    timeout = _timeout(value.get("timeout"))
    if not kept:
        return ""
    if timeout is not None and timeout != DEFAULT_TIMEOUT:
        kept["timeout"] = timeout
    return json.dumps(kept, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def load_hooks(text):
    """Hooks stored on a protocol, as a dict. Unreadable data reads as no hooks."""
    try:
        return json.loads(normalize_hooks(text) or "{}")
    except (ProtocolHookError, TypeError, ValueError):
        return {}


def protocol_hooks(protocol):
    return load_hooks(getattr(protocol, "hooks", None) or "")


def hook_timeout(hooks):
    try:
        return int(hooks.get("timeout") or DEFAULT_TIMEOUT)
    except (TypeError, ValueError, AttributeError):
        return DEFAULT_TIMEOUT


def has_job_hooks(hooks):
    return any(hooks.get(event) for event in JOB_EVENTS)


def has_array_hooks(hooks):
    return any(hooks.get(event) for event in ARRAY_EVENTS)


def events_for(hooks, status, *, array_parent=False):
    """``[(event, script), ...]`` to run, in order, for a job ending at ``status``."""
    if array_parent:
        names = ARRAY_EVENTS if status in TERMINAL_STATUSES else ()
    else:
        names = _JOB_EVENTS_FOR_STATUS.get(status, ())
    return [(name, hooks[name]) for name in names if hooks.get(name)]


def hooks_form_values(protocol):
    """Field values for the protocol page's hooks form."""
    hooks = protocol_hooks(protocol) if protocol is not None else {}
    values = {event: hooks.get(event, "") for event in HOOK_EVENTS}
    values["timeout"] = hook_timeout(hooks)
    values["active"] = bool(hooks)
    return values
