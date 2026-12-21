"""REST and WebSocket routes for Desknit sections, actions, logs, telemetry, and repo import."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from contextlib import suppress
from typing import Any, Literal

from fastapi import APIRouter, HTTPException, Request, WebSocket, WebSocketDisconnect, status
from fastapi.responses import Response
from pydantic import BaseModel, Field

from backend.config import APP_NAME
from backend.db import Database
from backend.os_adapters import OSAdapter
from backend.process_manager import ActionAlreadyRunningError, ProcessManager
from backend.repo_scanner import scan_repository
from backend.yaml_io import (
    export_board_to_yaml,
    find_unresolved_action_refs,
    import_board_from_yaml,
    parse_and_validate_yaml,
)

router = APIRouter()


class SectionCreate(BaseModel):
    name: str
    description: str = ""
    is_collapsed: bool = False


class SectionUpdate(BaseModel):
    name: str | None = None
    description: str | None = None
    sort_order: int | None = None
    is_collapsed: bool | None = None


class SectionReorder(BaseModel):
    section_ids: list[int]


class ActionCreate(BaseModel):
    name: str
    start_cmd: str = ""
    cwd: str
    category: str = "custom"
    stop_cmd: str | None = None
    env_vars: dict[str, str] = Field(default_factory=dict)
    status_cmd: str | None = None
    is_one_shot: bool = False
    steps: list[dict[str, Any]] | None = None


class ActionUpdate(BaseModel):
    section_id: int | None = None
    name: str | None = None
    start_cmd: str | None = None
    cwd: str | None = None
    category: str | None = None
    stop_cmd: str | None = None
    env_vars: dict[str, str] | None = None
    status_cmd: str | None = None
    is_one_shot: bool | None = None
    sort_order: int | None = None
    steps: list[dict[str, Any]] | None = None


class RepoScanRequest(BaseModel):
    path: str


class RepoImportRequest(BaseModel):
    name: str
    description: str = ""
    actions: list[dict[str, Any]]


class YamlPreviewRequest(BaseModel):
    yaml_text: str


class YamlImportRequest(BaseModel):
    yaml_text: str
    mode: Literal["merge", "replace"] = "merge"


def _get_db(request: Request) -> Database:
    return request.app.state.db


def _get_pm(request: Request) -> ProcessManager:
    return request.app.state.process_manager


def _get_os_adapter(request: Request) -> OSAdapter:
    return request.app.state.os_adapter


def _enrich_action(action: dict[str, Any], pm: ProcessManager) -> dict[str, Any]:
    return {**action, "runtime": pm.get_status(action["id"])}


def _enrich_section(section: dict[str, Any], pm: ProcessManager) -> dict[str, Any]:
    actions = [_enrich_action(action, pm) for action in section.get("actions", [])]
    return {**section, "actions": actions}


def _require_section(db: Database, section_id: int) -> dict[str, Any]:
    section = db.get_section(section_id)
    if section is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Section {section_id} not found",
        )
    return section


def _require_action(db: Database, action_id: int) -> dict[str, Any]:
    action = db.get_action(action_id)
    if action is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Action {action_id} not found",
        )
    return action


@router.get("/api/health")
async def health() -> dict[str, Any]:
    return {"status": "ok", "app": APP_NAME, "phase": 1}


@router.get("/api/telemetry")
async def telemetry(request: Request) -> dict[str, Any]:
    os_adapter = _get_os_adapter(request)
    return await asyncio.to_thread(lambda: os_adapter.get_telemetry().to_dict())


@router.get("/api/sections")
async def list_sections(request: Request) -> list[dict[str, Any]]:
    db = _get_db(request)
    pm = _get_pm(request)
    return [_enrich_section(section, pm) for section in db.list_sections_with_actions()]


@router.post("/api/sections", status_code=status.HTTP_201_CREATED)
async def create_section(payload: SectionCreate, request: Request) -> dict[str, Any]:
    db = _get_db(request)
    try:
        section = db.create_section(
            name=payload.name,
            description=payload.description,
            is_collapsed=payload.is_collapsed,
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    return {**section, "actions": []}


@router.post("/api/sections/reorder")
async def reorder_sections(payload: SectionReorder, request: Request) -> list[dict[str, Any]]:
    db = _get_db(request)
    pm = _get_pm(request)
    sections = db.reorder_sections(payload.section_ids)
    return [_enrich_section(section, pm) for section in sections]


@router.patch("/api/sections/{section_id}")
async def update_section(
    section_id: int,
    payload: SectionUpdate,
    request: Request,
) -> dict[str, Any]:
    db = _get_db(request)
    pm = _get_pm(request)
    updates = payload.model_dump(exclude_unset=True)
    try:
        updated = db.update_section(section_id, **updates)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    if updated is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Section {section_id} not found",
        )
    return _enrich_section({**updated, "actions": db.list_actions(section_id)}, pm)


@router.delete("/api/sections/{section_id}")
async def delete_section(section_id: int, request: Request) -> dict[str, Any]:
    db = _get_db(request)
    pm = _get_pm(request)
    _require_section(db, section_id)
    # Stop active actions first so child processes are not orphaned when cascade-deleted.
    action_ids = [action["id"] for action in db.list_actions(section_id)]
    if action_ids:
        await pm.stop_many(action_ids)
    db.delete_section(section_id)
    return {"deleted": True, "id": section_id}


@router.post("/api/sections/{section_id}/run-all")
async def run_all_in_section(section_id: int, request: Request) -> dict[str, Any]:
    db = _get_db(request)
    pm = _get_pm(request)
    _require_section(db, section_id)
    results = await pm.start_many(db.list_actions(section_id))
    return {"section_id": section_id, "results": results}


@router.post("/api/sections/{section_id}/stop-all")
async def stop_all_in_section(section_id: int, request: Request) -> dict[str, Any]:
    db = _get_db(request)
    pm = _get_pm(request)
    _require_section(db, section_id)
    action_ids = [action["id"] for action in db.list_actions(section_id)]
    results = await pm.stop_many(action_ids)
    return {"section_id": section_id, "results": results}


@router.get("/api/actions/active")
async def get_active_actions(request: Request) -> dict[str, Any]:
    pm = _get_pm(request)
    return {
        "active_action_ids": pm.get_active_action_ids(),
        "statuses": {str(k): v for k, v in pm.get_all_statuses().items()},
    }


@router.get("/api/actions/export.yaml", response_model=None)
async def export_actions_yaml(
    request: Request,
    format: str | None = None,
) -> Response | dict[str, str]:
    db = _get_db(request)
    yaml_text = export_board_to_yaml(db)
    if format == "json":
        return {"yaml": yaml_text, "filename": "actions.yaml"}
    return Response(
        content=yaml_text,
        media_type="application/x-yaml",
        headers={"Content-Disposition": 'attachment; filename="actions.yaml"'},
    )


@router.post("/api/actions/import-yaml/preview")
async def preview_import_actions_yaml(
    payload: YamlPreviewRequest,
    request: Request,
) -> dict[str, Any]:
    db = _get_db(request)
    try:
        parsed = parse_and_validate_yaml(payload.yaml_text)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    warnings = find_unresolved_action_refs(parsed, db, mode="merge")
    return {**parsed, "warnings": warnings}


@router.post("/api/actions/import-yaml")
async def import_actions_yaml(
    payload: YamlImportRequest,
    request: Request,
) -> dict[str, Any]:
    db = _get_db(request)
    pm = _get_pm(request)
    if payload.mode == "replace":
        # Validate YAML and chain references BEFORE stopping running actions so a
        # rejected import never interrupts live processes.
        try:
            parsed = parse_and_validate_yaml(payload.yaml_text)
            unresolved = find_unresolved_action_refs(parsed, db, mode="replace")
            if unresolved:
                raise ValueError("; ".join(unresolved))
        except ValueError as exc:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
        action_ids = [int(action["id"]) for action in db.list_actions()]
        if action_ids:
            await pm.stop_many(action_ids)
    try:
        return import_board_from_yaml(db, payload.yaml_text, mode=payload.mode)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@router.post("/api/sections/{section_id}/actions", status_code=status.HTTP_201_CREATED)
async def create_action(
    section_id: int,
    payload: ActionCreate,
    request: Request,
) -> dict[str, Any]:
    db = _get_db(request)
    pm = _get_pm(request)
    _require_section(db, section_id)
    try:
        action = db.create_action(
            section_id=section_id,
            name=payload.name,
            start_cmd=payload.start_cmd,
            cwd=payload.cwd,
            category=payload.category,
            stop_cmd=payload.stop_cmd,
            env_vars=payload.env_vars,
            status_cmd=payload.status_cmd,
            is_one_shot=payload.is_one_shot,
            steps=payload.steps,
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    return _enrich_action(action, pm)


@router.patch("/api/actions/{action_id}")
async def update_action(
    action_id: int,
    payload: ActionUpdate,
    request: Request,
) -> dict[str, Any]:
    db = _get_db(request)
    pm = _get_pm(request)
    updates = payload.model_dump(exclude_unset=True)
    try:
        updated = db.update_action(action_id, **updates)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    if updated is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Action {action_id} not found",
        )
    return _enrich_action(updated, pm)


@router.delete("/api/actions/{action_id}")
async def delete_action(action_id: int, request: Request) -> dict[str, Any]:
    db = _get_db(request)
    pm = _get_pm(request)
    _require_action(db, action_id)
    await pm.stop_action(action_id)
    db.delete_action(action_id)
    return {"deleted": True, "id": action_id}


@router.post("/api/actions/{action_id}/start")
async def start_action(action_id: int, request: Request) -> dict[str, Any]:
    db = _get_db(request)
    pm = _get_pm(request)
    action = _require_action(db, action_id)
    try:
        return await pm.start_action(action)
    except ActionAlreadyRunningError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except FileNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@router.post("/api/actions/{action_id}/stop")
async def stop_action(action_id: int, request: Request) -> dict[str, Any]:
    db = _get_db(request)
    pm = _get_pm(request)
    _require_action(db, action_id)
    return await pm.stop_action(action_id)


@router.get("/api/actions/{action_id}/logs")
async def get_action_logs(
    action_id: int,
    request: Request,
    tail: int | None = None,
) -> dict[str, Any]:
    db = _get_db(request)
    pm = _get_pm(request)
    _require_action(db, action_id)
    return {
        "action_id": action_id,
        "status": pm.get_status(action_id),
        "logs": pm.get_logs(action_id, tail=tail),
    }


@router.delete("/api/actions/{action_id}/logs")
async def clear_action_logs(action_id: int, request: Request) -> dict[str, Any]:
    db = _get_db(request)
    pm = _get_pm(request)
    _require_action(db, action_id)
    pm.clear_logs(action_id)
    return {"cleared": True, "action_id": action_id}


@router.post("/api/repo/scan")
async def repo_scan(payload: RepoScanRequest) -> dict[str, Any]:
    try:
        return await asyncio.to_thread(scan_repository, payload.path)
    except (FileNotFoundError, NotADirectoryError, ValueError) as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@router.post("/api/repo/import", status_code=status.HTTP_201_CREATED)
async def repo_import(payload: RepoImportRequest, request: Request) -> dict[str, Any]:
    db = _get_db(request)
    pm = _get_pm(request)
    try:
        section = db.bulk_create_section_with_actions(
            name=payload.name,
            actions=payload.actions,
            description=payload.description,
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    return _enrich_section(section, pm)


async def _pump_websocket(
    websocket: WebSocket,
    queue: asyncio.Queue[dict[str, Any]],
    transform: Callable[[dict[str, Any]], dict[str, Any]],
) -> None:
    async def _sender() -> None:
        try:
            while True:
                event = await queue.get()
                await websocket.send_json(transform(event))
        except (WebSocketDisconnect, RuntimeError, asyncio.CancelledError):
            return

    async def _receiver() -> None:
        try:
            while True:
                await websocket.receive_text()
        except (WebSocketDisconnect, RuntimeError, asyncio.CancelledError):
            return

    sender_task = asyncio.create_task(_sender())
    receiver_task = asyncio.create_task(_receiver())
    try:
        done, pending = await asyncio.wait(
            {sender_task, receiver_task},
            return_when=asyncio.FIRST_COMPLETED,
        )
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
        for task in done:
            with suppress(WebSocketDisconnect, RuntimeError, asyncio.CancelledError):
                task.result()
    finally:
        for task in (sender_task, receiver_task):
            if not task.done():
                task.cancel()


@router.websocket("/ws/logs/{action_id}")
async def ws_logs(websocket: WebSocket, action_id: int) -> None:
    pm: ProcessManager = websocket.app.state.process_manager
    await websocket.accept()
    queue = pm.subscribe_logs(action_id)
    try:
        await websocket.send_json(
            {
                "type": "backlog",
                "action_id": action_id,
                "status": pm.get_status(action_id),
                "logs": pm.get_logs(action_id),
            }
        )
        await _pump_websocket(websocket, queue, lambda entry: {"type": "log", **entry})
    except (WebSocketDisconnect, RuntimeError):
        pass
    finally:
        pm.unsubscribe_logs(action_id, queue)


@router.websocket("/ws/status")
async def ws_status(websocket: WebSocket) -> None:
    pm: ProcessManager = websocket.app.state.process_manager
    await websocket.accept()
    queue = pm.subscribe_status()
    try:
        await websocket.send_json(
            {
                "type": "snapshot",
                "statuses": {str(k): v for k, v in pm.get_all_statuses().items()},
                "active_action_ids": pm.get_active_action_ids(),
                "pending_approvals": websocket.app.state.db.count_pending_approvals(),
            }
        )
        await _pump_websocket(websocket, queue, lambda event: event)
    except (WebSocketDisconnect, RuntimeError):
        pass
    finally:
        pm.unsubscribe_status(queue)
