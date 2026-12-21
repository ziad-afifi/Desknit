"""Portable, secret-free actions.yaml export, validation, and import for Desknit."""

from __future__ import annotations

from typing import Any

import yaml

from backend.config import VALID_ACTION_CATEGORIES
from backend.db import Database

YAML_SCHEMA_VERSION = 1

_SECRET_KEY_SUBSTRINGS = (
    "api_key",
    "apikey",
    "secret",
    "token",
    "password",
    "passphrase",
    "private_key",
)

_SECRET_ERROR_MESSAGE = (
    "Secrets must not be stored in actions.yaml; use SecretsStore / Settings instead."
)

VALID_IMPORT_MODES = ("merge", "replace")


def _is_secret_key(key: str) -> bool:
    """Return True if a key name looks like a credential or secret."""
    lowered = key.lower()
    return any(marker in lowered for marker in _SECRET_KEY_SUBSTRINGS)


def _reject_secret_keys(mapping: dict[str, Any], context: str) -> None:
    for key in mapping:
        if _is_secret_key(str(key)):
            raise ValueError(f"{_SECRET_ERROR_MESSAGE} (found {context} key {key!r})")


def _sanitize_env_vars_for_export(env_vars: dict[str, Any] | None) -> dict[str, str]:
    """Strip secret-like env_vars keys on export so legacy DB rows never leak secrets."""
    if not isinstance(env_vars, dict):
        return {}
    return {
        str(k): str(v)
        for k, v in env_vars.items()
        if not _is_secret_key(str(k))
    }


def _validate_env_vars_for_import(raw_env: Any, context: str) -> dict[str, str]:
    if raw_env is None:
        return {}
    if not isinstance(raw_env, dict):
        raise ValueError(f"{context} must be a mapping of string keys and values")
    _reject_secret_keys(raw_env, context)
    return {str(k): str(v) for k, v in raw_env.items()}


def _require_non_empty_str(value: Any, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field_name} must be a non-empty string")
    return value.strip()


def _optional_str(value: Any, field_name: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f"{field_name} must be a string or null")
    return value


def _validate_steps_for_import(raw_steps: Any, context: str) -> list[dict[str, Any]]:
    if raw_steps is None:
        return []
    if not isinstance(raw_steps, list):
        raise ValueError(f"{context}.steps must be a list of step objects")

    normalized: list[dict[str, Any]] = []
    for idx, step in enumerate(raw_steps):
        step_ctx = f"{context}.steps[{idx}]"
        if not isinstance(step, dict):
            raise ValueError(f"{step_ctx} must be a mapping")
        step_type = step.get("type")
        if step_type == "command":
            command = _require_non_empty_str(step.get("command"), f"{step_ctx}.command")
            raw_label = step.get("label", "")
            label = "" if raw_label is None else _optional_str(raw_label, f"{step_ctx}.label")
            raw_cwd = step.get("cwd")
            clean_cwd: str | None = None
            if raw_cwd is not None:
                if not isinstance(raw_cwd, str):
                    raise ValueError(f"{step_ctx}.cwd must be a string or null")
                clean_cwd = raw_cwd.strip() or None
            clean_env = _validate_env_vars_for_import(
                step.get("env_vars"), f"{step_ctx}.env_vars"
            )
            normalized.append(
                {
                    "type": "command",
                    "label": label or "",
                    "command": command,
                    "cwd": clean_cwd,
                    "env_vars": clean_env,
                }
            )
        elif step_type == "action":
            has_names = "section_name" in step or "action_name" in step
            if has_names:
                sec_name = _require_non_empty_str(
                    step.get("section_name"), f"{step_ctx}.section_name"
                )
                act_name = _require_non_empty_str(
                    step.get("action_name"), f"{step_ctx}.action_name"
                )
                normalized.append(
                    {
                        "type": "action",
                        "section_name": sec_name,
                        "action_name": act_name,
                    }
                )
            elif "action_id" in step:
                action_id = step.get("action_id")
                # Reject booleans explicitly because isinstance(True, int) is True in Python.
                if (
                    isinstance(action_id, bool)
                    or not isinstance(action_id, int)
                    or action_id <= 0
                ):
                    raise ValueError(f"{step_ctx}.action_id must be a positive integer")
                normalized.append({"type": "action", "action_id": int(action_id)})
            else:
                raise ValueError(
                    f"{step_ctx} must specify section_name + action_name or action_id"
                )
        else:
            raise ValueError(
                f"{step_ctx}.type must be 'command' or 'action', got {step_type!r}"
            )
    return normalized


def export_board_to_yaml(db: Database) -> str:
    """Serialize all sections and actions to portable, secret-free YAML (version 1)."""
    sections = db.list_sections_with_actions()

    # Build action_id -> (section_name, action_name) map so chain references survive
    # re-import onto a fresh DB or another machine where numeric IDs differ.
    id_to_ref: dict[int, tuple[str, str]] = {}
    for section in sections:
        sec_name = section["name"]
        for action in section.get("actions", []):
            id_to_ref[int(action["id"])] = (sec_name, action["name"])

    exported_sections: list[dict[str, Any]] = []
    for section in sections:
        exported_actions: list[dict[str, Any]] = []
        for action in section.get("actions", []):
            steps = action.get("steps")
            is_chain = bool(steps)
            action_entry: dict[str, Any] = {
                "name": action["name"],
                "category": action["category"],
            }
            if not is_chain:
                action_entry["start_cmd"] = action["start_cmd"]
            action_entry["stop_cmd"] = action.get("stop_cmd")
            action_entry["cwd"] = action["cwd"]
            action_entry["env_vars"] = _sanitize_env_vars_for_export(action.get("env_vars"))
            action_entry["status_cmd"] = action.get("status_cmd")
            action_entry["is_one_shot"] = bool(action.get("is_one_shot", False))

            if is_chain:
                exported_steps: list[dict[str, Any]] = []
                for step in steps:
                    if step.get("type") == "action":
                        ref_id = int(step["action_id"])
                        if ref_id in id_to_ref:
                            ref_sec, ref_act = id_to_ref[ref_id]
                            exported_steps.append(
                                {
                                    "type": "action",
                                    "section_name": ref_sec,
                                    "action_name": ref_act,
                                }
                            )
                        else:
                            exported_steps.append({"type": "action", "action_id": ref_id})
                    elif step.get("type") == "command":
                        step_entry: dict[str, Any] = {
                            "type": "command",
                            "label": step.get("label", ""),
                            "command": step["command"],
                            "cwd": step.get("cwd"),
                        }
                        clean_step_env = _sanitize_env_vars_for_export(step.get("env_vars"))
                        if clean_step_env:
                            step_entry["env_vars"] = clean_step_env
                        exported_steps.append(step_entry)
                action_entry["steps"] = exported_steps

            exported_actions.append(action_entry)

        exported_sections.append(
            {
                "name": section["name"],
                "description": section.get("description", ""),
                "actions": exported_actions,
            }
        )

    payload = {
        "version": YAML_SCHEMA_VERSION,
        "sections": exported_sections,
    }
    return yaml.safe_dump(payload, sort_keys=False, allow_unicode=True)


def parse_and_validate_yaml(yaml_text: str) -> dict[str, Any]:
    """Parse and strictly validate actions.yaml text using yaml.safe_load only."""
    if not isinstance(yaml_text, str) or not yaml_text.strip():
        raise ValueError("YAML content must be a non-empty string")

    try:
        data = yaml.safe_load(yaml_text)
    except yaml.YAMLError as exc:
        raise ValueError(f"Invalid YAML syntax: {exc}") from exc

    if not isinstance(data, dict):
        raise ValueError("Top-level YAML document must be a mapping")

    # Reject secret-like top-level keys before inspecting nested fields.
    _reject_secret_keys(data, "top-level")

    if "version" in data and data["version"] is not None:
        version = data["version"]
        if isinstance(version, bool) or version != YAML_SCHEMA_VERSION:
            raise ValueError(
                f"Unsupported actions.yaml version: {version!r} (expected {YAML_SCHEMA_VERSION})"
            )

    raw_sections = data.get("sections")
    if not isinstance(raw_sections, list):
        raise ValueError("sections must be a list")

    normalized_sections: list[dict[str, Any]] = []
    action_count = 0
    chain_count = 0

    for sec_idx, raw_sec in enumerate(raw_sections):
        sec_ctx = f"sections[{sec_idx}]"
        if not isinstance(raw_sec, dict):
            raise ValueError(f"{sec_ctx} must be a mapping")

        sec_name = _require_non_empty_str(raw_sec.get("name"), f"{sec_ctx}.name")
        raw_desc = raw_sec.get("description", "")
        description = "" if raw_desc is None else _optional_str(raw_desc, f"{sec_ctx}.description")
        raw_collapsed = raw_sec.get("is_collapsed", False)
        if not isinstance(raw_collapsed, bool):
            raise ValueError(f"{sec_ctx}.is_collapsed must be a boolean")

        raw_actions = raw_sec.get("actions", [])
        if raw_actions is None:
            raw_actions = []
        if not isinstance(raw_actions, list):
            raise ValueError(f"{sec_ctx}.actions must be a list")

        normalized_actions: list[dict[str, Any]] = []
        for act_idx, raw_act in enumerate(raw_actions):
            act_ctx = f"{sec_ctx}.actions[{act_idx}]"
            if not isinstance(raw_act, dict):
                raise ValueError(f"{act_ctx} must be a mapping")

            act_name = _require_non_empty_str(raw_act.get("name"), f"{act_ctx}.name")
            raw_category = raw_act.get("category", "custom")
            if raw_category is None:
                raw_category = "custom"
            if not isinstance(raw_category, str) or raw_category not in VALID_ACTION_CATEGORIES:
                allowed = ", ".join(VALID_ACTION_CATEGORIES)
                raise ValueError(
                    f"{act_ctx}.category must be one of: {allowed} (got {raw_category!r})"
                )

            cwd = _require_non_empty_str(raw_act.get("cwd"), f"{act_ctx}.cwd")
            stop_cmd = _optional_str(raw_act.get("stop_cmd"), f"{act_ctx}.stop_cmd")
            status_cmd = _optional_str(raw_act.get("status_cmd"), f"{act_ctx}.status_cmd")

            raw_one_shot = raw_act.get("is_one_shot", False)
            if not isinstance(raw_one_shot, bool):
                raise ValueError(f"{act_ctx}.is_one_shot must be a boolean")

            env_vars = _validate_env_vars_for_import(
                raw_act.get("env_vars"), f"{act_ctx}.env_vars"
            )
            steps = _validate_steps_for_import(raw_act.get("steps"), act_ctx)

            raw_start_cmd = raw_act.get("start_cmd")
            if steps:
                if raw_start_cmd is None:
                    start_cmd = ""
                elif isinstance(raw_start_cmd, str):
                    start_cmd = raw_start_cmd.strip()
                else:
                    raise ValueError(f"{act_ctx}.start_cmd must be a string or null")
                chain_count += 1
            else:
                start_cmd = _require_non_empty_str(raw_start_cmd, f"{act_ctx}.start_cmd")

            normalized_actions.append(
                {
                    "name": act_name,
                    "category": raw_category,
                    "start_cmd": start_cmd,
                    "stop_cmd": stop_cmd,
                    "cwd": cwd,
                    "env_vars": env_vars,
                    "status_cmd": status_cmd,
                    "is_one_shot": raw_one_shot,
                    "steps": steps if steps else None,
                }
            )
            action_count += 1

        normalized_sections.append(
            {
                "name": sec_name,
                "description": description or "",
                "is_collapsed": raw_collapsed,
                "actions": normalized_actions,
            }
        )

    return {
        "version": YAML_SCHEMA_VERSION,
        "sections": normalized_sections,
        "section_count": len(normalized_sections),
        "action_count": action_count,
        "chain_count": chain_count,
    }


def _collect_existing_action_lookups(
    db: Database,
) -> tuple[dict[tuple[str, str], int], set[int]]:
    by_name: dict[tuple[str, str], int] = {}
    by_id: set[int] = set()
    for section in db.list_sections_with_actions():
        sec_name = section["name"]
        for action in section.get("actions", []):
            act_id = int(action["id"])
            by_id.add(act_id)
            by_name.setdefault((sec_name, action["name"]), act_id)
    return by_name, by_id


def find_unresolved_action_refs(
    parsed: dict[str, Any],
    db: Database,
    *,
    mode: str = "merge",
) -> list[str]:
    """Return human-readable errors for any chain action references that cannot resolve."""
    if mode not in VALID_IMPORT_MODES:
        raise ValueError(f"mode must be one of {VALID_IMPORT_MODES}, got {mode!r}")

    yaml_refs: set[tuple[str, str]] = set()
    for section in parsed["sections"]:
        for action in section["actions"]:
            yaml_refs.add((section["name"], action["name"]))

    existing_by_name: dict[tuple[str, str], int] = {}
    existing_ids: set[int] = set()
    if mode == "merge":
        existing_by_name, existing_ids = _collect_existing_action_lookups(db)

    errors: list[str] = []
    for section in parsed["sections"]:
        sec_name = section["name"]
        for action in section["actions"]:
            steps = action.get("steps") or []
            for idx, step in enumerate(steps):
                if step["type"] != "action":
                    continue
                if "section_name" in step:
                    target = (step["section_name"], step["action_name"])
                    if target == (sec_name, action["name"]):
                        errors.append(
                            f"Chain '{sec_name} / {action['name']}' step[{idx}] "
                            "cannot reference itself"
                        )
                    elif target not in yaml_refs and target not in existing_by_name:
                        errors.append(
                            f"Chain '{sec_name} / {action['name']}' step[{idx}] "
                            f"references missing action '{target[0]} / {target[1]}'"
                        )
                else:
                    target_id = int(step["action_id"])
                    if mode == "replace" or target_id not in existing_ids:
                        errors.append(
                            f"Chain '{sec_name} / {action['name']}' step[{idx}] "
                            f"references missing action_id={target_id}"
                        )
    return errors


def import_board_from_yaml(
    db: Database,
    yaml_text: str,
    *,
    mode: str = "merge",
) -> dict[str, Any]:
    """Validate and import sections/actions from YAML in 'merge' or 'replace' mode."""
    if mode not in VALID_IMPORT_MODES:
        raise ValueError(f"mode must be one of {VALID_IMPORT_MODES}, got {mode!r}")

    # Validate syntax, schema, secrets, and all chain references BEFORE mutating the DB
    # so a failed 'replace' import never leaves the board wiped or half-imported.
    parsed = parse_and_validate_yaml(yaml_text)
    unresolved = find_unresolved_action_refs(parsed, db, mode=mode)
    if unresolved:
        raise ValueError("; ".join(unresolved))

    existing_by_name: dict[tuple[str, str], int] = {}
    if mode == "merge":
        existing_by_name, _ = _collect_existing_action_lookups(db)
    else:
        for existing_section in db.list_sections_with_actions():
            db.delete_section(int(existing_section["id"]))

    # Pass 1: create all sections and actions, deferring chains with action-ref steps
    # so forward references within the same YAML file resolve cleanly in pass 2.
    created_lookup: dict[tuple[str, str], int] = {}
    deferred_chains: list[tuple[int, str, str, list[dict[str, Any]]]] = []

    for section in parsed["sections"]:
        created_section = db.create_section(
            name=section["name"],
            description=section["description"],
            is_collapsed=section["is_collapsed"],
        )
        section_id = int(created_section["id"])
        sec_name = section["name"]

        for action in section["actions"]:
            steps = action["steps"]
            has_action_ref = bool(steps) and any(s["type"] == "action" for s in steps)

            if has_action_ref:
                placeholder_cmd = action["start_cmd"] or f"Chain ({len(steps)} steps)"
                created_action = db.create_action(
                    section_id=section_id,
                    name=action["name"],
                    start_cmd=placeholder_cmd,
                    cwd=action["cwd"],
                    category=action["category"],
                    stop_cmd=action["stop_cmd"],
                    env_vars=action["env_vars"],
                    status_cmd=action["status_cmd"],
                    is_one_shot=action["is_one_shot"],
                    steps=None,
                )
                deferred_chains.append(
                    (int(created_action["id"]), sec_name, action["name"], steps)
                )
            else:
                created_action = db.create_action(
                    section_id=section_id,
                    name=action["name"],
                    start_cmd=action["start_cmd"],
                    cwd=action["cwd"],
                    category=action["category"],
                    stop_cmd=action["stop_cmd"],
                    env_vars=action["env_vars"],
                    status_cmd=action["status_cmd"],
                    is_one_shot=action["is_one_shot"],
                    steps=steps,
                )

            created_lookup[(sec_name, action["name"])] = int(created_action["id"])

    # Pass 2: resolve portable action references into concrete SQLite action_ids.
    for action_id, sec_name, act_name, steps in deferred_chains:
        resolved_steps: list[dict[str, Any]] = []
        for step in steps:
            if step["type"] == "action":
                if "section_name" in step:
                    ref_key = (step["section_name"], step["action_name"])
                    target_id = created_lookup.get(ref_key) or existing_by_name.get(ref_key)
                    if target_id is None:
                        raise ValueError(
                            f"Chain '{sec_name} / {act_name}' references missing action "
                            f"'{ref_key[0]} / {ref_key[1]}'"
                        )
                    resolved_steps.append({"type": "action", "action_id": int(target_id)})
                else:
                    resolved_steps.append(
                        {"type": "action", "action_id": int(step["action_id"])}
                    )
            else:
                resolved_steps.append(step)
        db.update_action(action_id, steps=resolved_steps)

    return {
        "mode": mode,
        "sections_imported": parsed["section_count"],
        "actions_imported": parsed["action_count"],
        "chains_imported": parsed["chain_count"],
        "sections": db.list_sections_with_actions(),
    }
