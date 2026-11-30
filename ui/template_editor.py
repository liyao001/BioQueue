"""Form bindings for template drafts. Draft edits never write to the database."""
import copy
import json

from QueueDB.protocol_template import (
    EXAMPLE_JOB_NAME,
    ProtocolTemplateError,
    example_inputs,
    example_text,
    expand_document,
    metadata_fields,
    outline_document,
)


def blank_template_document():
    """Starter template for the create page: one command that runs for each sample."""
    return {
        "samples": {"group": 1, "name": "rep{{index}}", "fields": {}},
        "blocks": {},
        "pipeline": [
            {
                "map": "samples",
                "steps": [
                    {
                        "software": "echo",
                        "parameter": "Processing {{sample.name}} with {{sample.r1}}",
                    },
                ],
            },
        ],
    }


def _path(value):
    path = json.loads(value)
    if not isinstance(path, list) or not path or any(type(key) not in (str, int) for key in path):
        raise ProtocolTemplateError("Invalid editor field path.")
    return path


_FIELD_LABELS = {("samples", "group"): "Files per sample"}


def _get(document, path):
    try:
        for key in path:
            document = document[key]
    except (KeyError, IndexError, TypeError) as exc:
        # The form names an entry the draft no longer has, for example after
        # Advanced JSON edits or a second tab.
        raise ProtocolTemplateError(
            "The editor is out of date with this draft. Reload the page and try again."
        ) from exc
    return document


def apply_posted_block_names(document, form):
    """Keep a block name typed in the form when the draft is redrawn or saved.

    The name field is separate from the Rename block button. A later editor
    action still addresses the block by the name it had when the page was drawn,
    so callers apply this after that action.
    """
    if form.get("template_mode") == "json" or not isinstance(document, dict):
        return document
    if not isinstance(document.get("blocks"), dict):
        return document
    pending = []
    for key, value in form.items():
        if not str(key).startswith("br:"):
            continue
        old = str(key)[3:]
        new = ("" if value is None else str(value)).strip()
        if old and new and new != old:
            pending.append((old, new))
    for old, new in pending:
        if old not in document.get("blocks", {}):
            continue
        if new in document["blocks"]:
            raise ProtocolTemplateError("Enter a new, unique block name.")
        document = edit_template_document(
            document, "rename_block", json.dumps(["blocks", old]), rename_to=new,
        )
    return document


def read_template_form(form):
    raw = form.get("template") or ""
    if len(raw.encode()) > 1024 * 1024:
        raise ProtocolTemplateError("Template is too large (max 1 MB).")
    document = json.loads(raw)
    if not isinstance(document, dict):
        raise ProtocolTemplateError("Template must be a JSON object.")
    if form.get("template_mode") != "visual":
        return document
    for name, value in form.items():
        prefix, _, encoded = name.partition(":")
        if prefix not in ("tf", "tj", "ti", "tb"):
            continue
        path = _path(encoded)
        if prefix == "tj":
            value = json.loads(value or "{}")
            if not isinstance(value, dict):
                raise ProtocolTemplateError(f"{path[-1]} must be a JSON object.")
        elif prefix == "ti":
            label = _FIELD_LABELS.get(tuple(path), str(path[-1]))
            try:
                value = int(str(value).strip())
            except ValueError as exc:
                raise ProtocolTemplateError(f"{label} must be a whole number.") from exc
        elif prefix == "tb":
            value = value == "1"
        _get(document, path[:-1])[path[-1]] = value
    _apply_pair_fields(document, form)
    return document


def _apply_pair_fields(document, form):
    """Replace dicts edited as name/value rows. A marker is sent even when every row was removed."""
    grouped = {}
    managed = []
    for name in form:
        if name.startswith("tpset:"):
            path = _path(name[len("tpset:"):])
            managed.append(path)
            grouped.setdefault(tuple(path), {})
        elif name.startswith("tp:"):
            try:
                path_json, index, side = name[len("tp:"):].rsplit(":", 2)
            except ValueError as exc:
                raise ProtocolTemplateError("Invalid field row.") from exc
            if side not in ("k", "v"):
                raise ProtocolTemplateError("Invalid field row.")
            path = _path(path_json)
            grouped.setdefault(tuple(path), {}).setdefault(index, {})[side] = form.get(name) or ""
    for path in managed:
        rows = grouped.get(tuple(path), {})
        result = {}
        order = sorted(rows, key=lambda item: int(item) if str(item).isdigit() else str(item))
        for index in order:
            slot = rows[index]
            key = (slot.get("k") or "").strip()
            value = slot.get("v") if slot.get("v") is not None else ""
            if not key and not str(value).strip():
                continue
            if not key:
                raise ProtocolTemplateError("Enter a name for each field.")
            if key in result:
                raise ProtocolTemplateError(f"Duplicate name '{key}'.")
            result[key] = value
        _get(document, path[:-1])[path[-1]] = result


def _rename_calls(value, old, new):
    if isinstance(value, dict):
        if value.get("call") == old:
            value["call"] = new
        for item in value.values():
            _rename_calls(item, old, new)
    elif isinstance(value, list):
        for item in value:
            _rename_calls(item, old, new)


def edit_template_document(document, action, encoded_path="", block_name="", rename_to=""):
    if action in ("show_json", "show_forms", "format"):
        return document
    if action == "add_block":
        name = block_name.strip()
        if not name or name in document.setdefault("blocks", {}):
            raise ProtocolTemplateError("Enter a new, unique block name.")
        document["blocks"][name] = {"steps": []}
        return document
    if action == "rename_block":
        path = _path(encoded_path)
        if path[:1] != ["blocks"] or len(path) != 2:
            raise ProtocolTemplateError("Choose a block to rename.")
        old = path[1]
        new = (rename_to or "").strip()
        blocks = document.setdefault("blocks", {})
        if old not in blocks:
            raise ProtocolTemplateError("That block is no longer in the template.")
        if not new:
            raise ProtocolTemplateError("Enter a block name.")
        if new != old and new in blocks:
            raise ProtocolTemplateError("Enter a new, unique block name.")
        if new != old:
            document["blocks"] = {(new if key == old else key): value for key, value in blocks.items()}
            _rename_calls(document, old, new)
        return document
    path = _path(encoded_path)
    if action in ("add_step", "add_call", "add_map"):
        items = _get(document, path)
        if not isinstance(items, list):
            raise ProtocolTemplateError("Choose a steps list.")
        if action == "add_step":
            items.append({"software": "", "parameter": ""})
        elif action == "add_call":
            if not document.get("blocks"):
                raise ProtocolTemplateError("Add a reusable block first, then call it.")
            items.append({"call": next(iter(document["blocks"])), "args": {}})
        else:
            if path != ["pipeline"]:
                raise ProtocolTemplateError("Sample maps belong in the pipeline.")
            items.append({"map": "samples", "steps": []})
    elif action == "remove":
        parent = _get(document, path[:-1])
        if path[:1] == ["blocks"] and len(path) == 2:
            def calls(value):
                if isinstance(value, dict):
                    return value.get("call") == path[1] or any(calls(item) for item in value.values())
                return isinstance(value, list) and any(calls(item) for item in value)
            if calls(document):
                raise ProtocolTemplateError("Remove calls to this block before deleting it.")
        del parent[path[-1]]
    elif action in ("up", "down"):
        parent, index = _get(document, path[:-1]), path[-1]
        target = index + (-1 if action == "up" else 1)
        if 0 <= target < len(parent):
            parent[index], parent[target] = parent[target], parent[index]
    else:
        raise ProtocolTemplateError("Unknown editor action.")
    return document


def _one_line(value, limit=72):
    text = " ".join(str(value or "").split())
    if len(text) > limit:
        return text[: limit - 1] + "…"
    return text


def _pair_rows(value):
    if not isinstance(value, dict):
        return []
    return [{"key": str(key), "value": "" if item is None else str(item)} for key, item in value.items()]


def _preview_count(value):
    try:
        count = int(value)
    except (TypeError, ValueError):
        count = 2
    return min(8, max(1, count))


def _template_tokens(document):
    samples = document.get("samples") or {}
    try:
        group = max(1, int(samples.get("group") or 1))
    except (TypeError, ValueError):
        group = 1
    tokens = ["sample.index", "sample.name", "sample.prefix", "sample.files"]
    tokens.extend("sample.r{}".format(slot) for slot in range(1, group + 1))
    fields = set()
    declared = samples.get("fields") or {}
    if isinstance(declared, dict):
        fields.update(str(key) for key in declared)
    args = set()

    def visit(items):
        for item in items if isinstance(items, list) else []:
            if not isinstance(item, dict):
                continue
            outputs = item.get("outputs") or {}
            if isinstance(outputs, dict):
                fields.update(str(key) for key in outputs)
            call_args = item.get("args") or {}
            if isinstance(call_args, dict):
                args.update(str(key) for key in call_args if str(key).isidentifier())
            if "map" in item or "call" in item:
                visit(item.get("steps"))

    visit(document.get("pipeline"))
    for block in (document.get("blocks") or {}).values():
        if isinstance(block, dict):
            visit(block.get("steps"))
    for key in sorted(fields):
        tokens.extend([
            "sample.{}".format(key),
            "samples.{}".format(key),
            "samples.first.{}".format(key),
            "samples.last.{}".format(key),
            "shared.{}".format(key),
        ])
    for key in ("name", "prefix", "index", "files"):
        tokens.extend(["samples.{}".format(key), "samples.first.{}".format(key), "samples.last.{}".format(key)])
    tokens.extend(sorted(args))
    return sorted(set(tokens), key=str.lower)


def template_preview(document, preview_samples=2):
    """Expand a draft with example inputs.

    Returns a dict with ``steps`` (commands shown with example file names and
    job name), ``outline``, ``error``, ``error_key`` (the editor key of the
    entry the error belongs to), ``files``, and ``metadata`` (fields the job's
    sample sheet supplies, shown as ``<name>``).
    """
    files, sheet = example_inputs(document, preview_samples)
    try:
        steps = expand_document(document, ";".join(files), sheet)
        error = ""
        error_key = ""
    except ProtocolTemplateError as exc:
        steps = []
        error = str(exc)
        error_key = json.dumps(exc.path) if exc.path else ""
    for step in steps:
        step.parameter = example_text(step.parameter, files)
        step.version_check = example_text(step.version_check, files)
    try:
        outline = outline_document(document)
    except ProtocolTemplateError as exc:
        outline = []
        error = error or str(exc)
    return {
        "steps": steps,
        "outline": outline,
        "error": error,
        "error_key": error_key,
        "files": files,
        "metadata": metadata_fields(document),
        "job_name": EXAMPLE_JOB_NAME,
    }


def template_editor_context(document, environments, mode="visual", preview_samples=2):
    document = copy.deepcopy(document)
    if not isinstance(document, dict) or not isinstance(document.get("pipeline"), list):
        raise ProtocolTemplateError("Template needs a pipeline list.")
    if not isinstance(document.setdefault("blocks", {}), dict) or not isinstance(document.setdefault("samples", {}), dict):
        raise ProtocolTemplateError("Samples and blocks must be JSON objects.")
    preview_samples = _preview_count(preview_samples)
    env_by_name = {}
    for env in sorted(environments, key=lambda env: env.user_id is None):
        env_by_name.setdefault(env.name, env)

    def action(name, path):
        return json.dumps({"editor_action": name, "editor_path": json.dumps(path)})

    def field(path):
        return json.dumps(path)

    block_anchors = {
        name: "tpl-block-{}".format(index)
        for index, name in enumerate(document["blocks"], start=1)
    }

    preview = template_preview(document, preview_samples)
    error_key = preview["error_key"]
    has_blocks = bool(document["blocks"])

    def items_context(items, path, place):
        if not isinstance(items, list):
            raise ProtocolTemplateError("Steps must be a list.")
        nodes = []
        for index, item in enumerate(items):
            if not isinstance(item, dict):
                raise ProtocolTemplateError("Steps must be JSON objects.")
            if item.get("env") is not None and not isinstance(item["env"], str):
                raise ProtocolTemplateError("Step env must be an environment name.")
            here = path + [index]
            kind = "map" if "map" in item else "call" if "call" in item else "step"
            if kind == "step":
                summary = _one_line(item.get("parameter")) or (item.get("env") or "Default environment")
            elif kind == "call":
                args = item.get("args") or {}
                if isinstance(args, dict) and args:
                    summary = _one_line(", ".join("{}={}".format(key, value) for key, value in args.items())) or "Block call"
                else:
                    summary = "Block call"
            else:
                summary = "Runs once per sample"
            node = {
                "kind": kind, "item": item, "number": index + 1, "summary": summary,
                "key": json.dumps(here),
                "anchor": block_anchors.get(item.get("call"), "") if kind == "call" else "",
                "paths": {key: field(here + [key]) for key in ("software", "parameter", "env", "version_check", "force_local", "gpu_step", "outputs", "call", "args")},
                "output_rows": _pair_rows(item.get("outputs")),
                "arg_rows": _pair_rows(item.get("args")),
                "up": action("up", here), "down": action("down", here), "remove": action("remove", here),
                "env_input_name": "tf:" + field(here + ["env"]),
                "env_obj": env_by_name.get(item.get("env") or ""),
                "error": preview["error"] if error_key and json.dumps(here) == error_key else "",
            }
            if kind == "map":
                node["children"] = items_context(item.get("steps", []), here + ["steps"], "each")
            nodes.append(node)
        labels = {
            "pipeline": "Add command (runs once)",
            "each": "Add command for each sample",
            "block": "Add command",
        }
        return {
            "nodes": nodes,
            "add_step": action("add_step", path),
            # A call needs a block to point at. Offer it once a block exists.
            "add_call": action("add_call", path) if has_blocks else "",
            "add_command_label": labels[place],
            "add_call_label": "Add block call for each sample" if place == "each" else "Add block call",
            "add_map": action("add_map", path) if path == ["pipeline"] else "",
            "add_map_label": "Add for each sample",
        }

    blocks = []
    for name, block in document["blocks"].items():
        if not isinstance(block, dict):
            raise ProtocolTemplateError("Each block must be an object with a steps list.")
        blocks.append({
            "name": name,
            "anchor": block_anchors[name],
            "body": items_context(block.get("steps", []), ["blocks", name, "steps"], "block"),
            "remove": action("remove", ["blocks", name]),
            "rename": action("rename_block", ["blocks", name]),
        })
    envs = []
    seen = set()
    for env in sorted(environments, key=lambda env: env.user_id is None):
        if env.name not in seen:
            envs.append(env)
            seen.add(env.name)
    return {"editor": {
        "source": json.dumps(document, indent=2), "mode": mode,
        "blocks": blocks, "block_names": list(document["blocks"]),
        "pipeline": items_context(document["pipeline"], ["pipeline"], "pipeline"),
        "environments": envs, "environment_names": seen,
        "group": document["samples"].get("group", 1),
        "sample_name": document["samples"].get("name", "rep{{index}}"),
        "sample_field_rows": _pair_rows(document["samples"].get("fields")),
        "sample_fields_path": json.dumps(["samples", "fields"]),
        "preview": preview["steps"],
        "preview_samples": preview_samples,
        "preview_error": preview["error"],
        "preview_error_key": error_key,
        "preview_files": preview["files"],
        "preview_metadata": preview["metadata"],
        "preview_job_name": preview["job_name"],
        "outline": preview["outline"],
        "tokens": _template_tokens(document),
    }}
