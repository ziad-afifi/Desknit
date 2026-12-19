"""OpenAI/Ollama-compatible tool schemas and safe dispatcher for Layer-1 tools."""

from __future__ import annotations

import asyncio
import inspect
import json
from collections.abc import Callable
from typing import Any

from backend.tools.safe_tools import SafeToolExecutor

_PHASE3_APPROVAL_TOOLS = frozenset({"delete_path", "propose_shell_command"})

_HANDLED_ERRORS = (
    PermissionError,
    ValueError,
    FileNotFoundError,
    NotADirectoryError,
    IsADirectoryError,
    OSError,
    TimeoutError,
)


def _fn_schema(
    name: str,
    description: str,
    properties: dict[str, Any],
    required: list[str] | None = None,
) -> dict[str, Any]:
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "parameters": {
                "type": "object",
                "properties": properties,
                "required": required or [],
                "additionalProperties": False,
            },
        },
    }


_TOOL_SCHEMAS: list[dict[str, Any]] = [
    _fn_schema(
        "list_dir",
        "List files and subdirectories inside an allowed directory path (capped at 200 entries).",
        {"path": {"type": "string", "description": "Directory path to list."}},
        required=["path"],
    ),
    _fn_schema(
        "create_dir",
        "Create a directory (including missing parent directories) inside an allowed root.",
        {"path": {"type": "string", "description": "Directory path to create."}},
        required=["path"],
    ),
    _fn_schema(
        "read_file",
        "Read UTF-8 text content from a file inside an allowed root.",
        {
            "path": {"type": "string", "description": "File path to read."},
            "max_bytes": {
                "type": "integer",
                "description": "Maximum bytes to read (clamped to 1..65536).",
                "minimum": 1,
                "maximum": 65536,
            },
        },
        required=["path"],
    ),
    _fn_schema(
        "write_file",
        "Write UTF-8 text content to a file inside an allowed root.",
        {
            "path": {"type": "string", "description": "File path to write."},
            "content": {"type": "string", "description": "UTF-8 text content to write."},
        },
        required=["path", "content"],
    ),
    _fn_schema(
        "get_system_health",
        "Get current CPU, RAM, disk usage, and system temperature metrics.",
        {},
    ),
    _fn_schema(
        "list_sections_and_actions",
        "List all Quick Action sections and actions with their live runtime statuses.",
        {},
    ),
    _fn_schema(
        "run_action",
        "Start a configured Quick Action by its numeric action_id.",
        {"action_id": {"type": "integer", "description": "ID of the Quick Action to start."}},
        required=["action_id"],
    ),
    _fn_schema(
        "stop_action",
        "Stop a running Quick Action by its numeric action_id.",
        {"action_id": {"type": "integer", "description": "ID of the Quick Action to stop."}},
        required=["action_id"],
    ),
    _fn_schema(
        "get_action_logs",
        "Retrieve the most recent buffered log lines for a Quick Action.",
        {
            "action_id": {"type": "integer", "description": "ID of the Quick Action."},
            "tail": {
                "type": "integer",
                "description": "Number of trailing log lines to return (clamped to 1..200).",
                "minimum": 1,
                "maximum": 200,
            },
        },
        required=["action_id"],
    ),
    _fn_schema(
        "docker_list",
        "List all Docker containers (running and stopped) via the local Docker CLI.",
        {},
    ),
    _fn_schema(
        "docker_start",
        "Start a Docker container by its exact container name.",
        {"name": {"type": "string", "description": "Docker container name."}},
        required=["name"],
    ),
    _fn_schema(
        "docker_stop",
        "Stop a Docker container by its exact container name.",
        {"name": {"type": "string", "description": "Docker container name."}},
        required=["name"],
    ),
    _fn_schema(
        "lookup_tldr",
        "Look up concise offline command usage from local tldr-pages cache or CLI.",
        {
            "command_name": {
                "type": "string",
                "description": "Base CLI command name (e.g. 'tar', 'git').",
            }
        },
        required=["command_name"],
    ),
]


class ToolRegistry:
    """Registry exposing OpenAI/Ollama tool schemas and executing Layer-1 tools."""

    def __init__(self, executor: SafeToolExecutor) -> None:
        self.executor = executor
        self._dispatch: dict[str, Callable[..., Any]] = {
            "list_dir": executor.list_dir,
            "create_dir": executor.create_dir,
            "read_file": executor.read_file,
            "write_file": executor.write_file,
            "get_system_health": executor.get_system_health,
            "list_sections_and_actions": executor.list_sections_and_actions,
            "run_action": executor.run_action,
            "stop_action": executor.stop_action,
            "get_action_logs": executor.get_action_logs,
            "docker_list": executor.docker_list,
            "docker_start": executor.docker_start,
            "docker_stop": executor.docker_stop,
            "lookup_tldr": executor.lookup_tldr,
        }
        self._schemas_by_name = {
            schema["function"]["name"]: schema["function"]["parameters"]
            for schema in _TOOL_SCHEMAS
        }

    def get_openai_tool_schemas(self) -> list[dict[str, Any]]:
        """Return a fresh copy of OpenAI/Ollama-compatible schemas for all 13 Layer-1 tools."""
        return json.loads(json.dumps(_TOOL_SCHEMAS))

    def _validate_arguments(self, name: str, parsed_args: dict[str, Any]) -> None:
        params_schema = self._schemas_by_name[name]
        allowed_keys = set(params_schema.get("properties", {}).keys())
        required_keys = set(params_schema.get("required", []))

        unexpected = sorted(set(parsed_args.keys()) - allowed_keys)
        if unexpected:
            raise ValueError(f"Unexpected argument(s) for '{name}': {', '.join(unexpected)}")

        missing = sorted(required_keys - set(parsed_args.keys()))
        if missing:
            raise ValueError(f"Missing required argument(s) for '{name}': {', '.join(missing)}")

    async def execute(
        self,
        name: str,
        arguments: dict[str, Any] | str | None = None,
    ) -> dict[str, Any]:
        """Parse arguments, enforce Phase 2 boundaries, and dispatch to SafeToolExecutor."""
        if arguments is None:
            parsed_args: dict[str, Any] = {}
        elif isinstance(arguments, str):
            try:
                loaded = json.loads(arguments)
            except ValueError:
                return {
                    "ok": False,
                    "tool": name,
                    "error": "Invalid JSON tool arguments",
                }
            if not isinstance(loaded, dict):
                return {
                    "ok": False,
                    "tool": name,
                    "error": "Invalid JSON tool arguments",
                }
            parsed_args = loaded
        elif isinstance(arguments, dict):
            parsed_args = dict(arguments)
        else:
            return {
                "ok": False,
                "tool": name,
                "error": "Invalid JSON tool arguments",
            }

        if name in _PHASE3_APPROVAL_TOOLS:
            return {
                "ok": False,
                "tool": name,
                "error": (
                    f"Tool '{name}' requires the Phase 3 Approval Gate "
                    "and is disabled in Phase 2."
                ),
            }

        handler = self._dispatch.get(name)
        if handler is None:
            return {
                "ok": False,
                "tool": name,
                "error": f"Unknown tool: {name}",
            }

        try:
            self._validate_arguments(name, parsed_args)
            if inspect.iscoroutinefunction(handler):
                result = await handler(**parsed_args)
            else:
                result = await asyncio.to_thread(handler, **parsed_args)
        except _HANDLED_ERRORS as exc:
            return {"ok": False, "tool": name, "error": str(exc)}

        return {"ok": True, "tool": name, "result": result}
