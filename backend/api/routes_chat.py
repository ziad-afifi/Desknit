"""REST routes for LLM lifecycle management, settings, chat, and pinned memory."""

from __future__ import annotations

import asyncio
from typing import Any, Literal

from fastapi import APIRouter, HTTPException, Request, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from backend.config import MAX_PINNED_MESSAGES
from backend.db import Database, PinLimitExceededError
from backend.llm_manager import LLMError, LLMManager
from backend.secrets_store import SecretsStore

router = APIRouter()

_EXTERNAL_API_KEY_SECRET = "external_api_key"
_MIN_MESSAGES_LIMIT = 1
_MAX_MESSAGES_LIMIT = 500


class LLMToggleRequest(BaseModel):
    enabled: bool


class LLMSettingsUpdate(BaseModel):
    # Non-secret settings stored in SQLite app_settings
    provider_mode: str | None = None
    llm_enabled: bool | None = None
    auto_wake_for_agents: bool | None = None
    ollama_base_url: str | None = None
    ollama_model: str | None = None
    ollama_keep_alive: str | None = None
    ollama_num_ctx: int | None = None
    ollama_temperature: float | None = None
    external_provider_label: str | None = None
    external_base_url: str | None = None
    external_model_name: str | None = None
    allowed_roots: list[str] | None = None

    # Secret fields handled strictly via SecretsStore, never passed to SQLite
    external_api_key: str | None = None
    clear_api_key: bool = False


class LLMModelsProbeRequest(BaseModel):
    provider_mode: Literal["ollama", "external"] | None = None
    base_url: str | None = None
    external_api_key: str | None = None


class ChatSendRequest(BaseModel):
    message: str


def _get_db(request: Request) -> Database:
    return request.app.state.db


def _get_secrets_store(request: Request) -> SecretsStore:
    return request.app.state.secrets_store


def _get_llm_manager(request: Request) -> LLMManager:
    return request.app.state.llm_manager


def _llm_error_response(exc: LLMError) -> JSONResponse:
    return JSONResponse(
        status_code=exc.status_code,
        content={"detail": str(exc), "error_code": exc.error_code},
    )


def _clamp_messages_limit(limit: int) -> int:
    return max(_MIN_MESSAGES_LIMIT, min(_MAX_MESSAGES_LIMIT, limit))


@router.get("/api/llm/status")
async def get_llm_status(request: Request, probe: bool = False) -> dict[str, Any]:
    llm_manager = _get_llm_manager(request)
    return await llm_manager.get_status(probe_ollama=probe)


@router.post("/api/llm/toggle")
async def toggle_llm(payload: LLMToggleRequest, request: Request) -> dict[str, Any]:
    llm_manager = _get_llm_manager(request)
    return await llm_manager.set_enabled(payload.enabled)


@router.post("/api/llm/wake", response_model=None)
async def wake_llm(request: Request) -> dict[str, Any] | JSONResponse:
    llm_manager = _get_llm_manager(request)
    try:
        return await llm_manager.wake()
    except LLMError as exc:
        return _llm_error_response(exc)


@router.patch("/api/llm/settings")
async def update_llm_settings(
    payload: LLMSettingsUpdate,
    request: Request,
) -> dict[str, Any]:
    db = _get_db(request)
    secrets_store = _get_secrets_store(request)
    llm_manager = _get_llm_manager(request)

    raw_updates = payload.model_dump(exclude_unset=True)
    # Strip secret controls before handing non-secret settings to SQLite.
    raw_updates.pop("external_api_key", None)
    raw_updates.pop("clear_api_key", None)

    if raw_updates:
        try:
            db.update_llm_settings(raw_updates)
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=str(exc),
            ) from exc

    if payload.clear_api_key:
        secrets_store.delete_secret(_EXTERNAL_API_KEY_SECRET)
    elif payload.external_api_key is not None and payload.external_api_key.strip():
        secrets_store.set_secret(_EXTERNAL_API_KEY_SECRET, payload.external_api_key)

    # Unload Ollama cleanly when llm_enabled is explicitly turned off.
    if raw_updates.get("llm_enabled") is False:
        await llm_manager.set_enabled(False)

    return await llm_manager.get_status()


@router.post("/api/llm/models", response_model=None)
async def list_llm_models(
    payload: LLMModelsProbeRequest,
    request: Request,
) -> dict[str, Any] | JSONResponse:
    llm_manager = _get_llm_manager(request)
    try:
        return await llm_manager.list_available_models(
            provider_mode=payload.provider_mode,
            base_url=payload.base_url,
            api_key=payload.external_api_key,
        )
    except LLMError as exc:
        return _llm_error_response(exc)


@router.get("/api/chat/messages")
async def list_chat_messages(request: Request, limit: int = 100) -> dict[str, Any]:
    db = _get_db(request)
    clamped = _clamp_messages_limit(limit)
    return {
        "messages": db.list_chat_messages(limit=clamped),
        "pinned_count": db.get_pinned_count(),
        "max_pinned": MAX_PINNED_MESSAGES,
    }


@router.post("/api/chat/send", response_model=None)
async def send_chat_message(
    payload: ChatSendRequest,
    request: Request,
) -> dict[str, Any] | JSONResponse:
    db = _get_db(request)
    llm_manager = _get_llm_manager(request)
    try:
        result = await llm_manager.run_cancellable_chat(payload.message, caller="ui")
    except asyncio.CancelledError:
        return JSONResponse(
            status_code=499,
            content={"detail": "Generation cancelled", "cancelled": True},
        )
    except LLMError as exc:
        return _llm_error_response(exc)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        ) from exc

    pm = getattr(request.app.state, "process_manager", None)
    if pm is not None:
        # Broadcast both messages so other open clients (desktop <-> phone) stay live;
        # the originating client deduplicates by message id.
        for key in ("user_message", "assistant_message"):
            msg = result.get(key)
            if msg is not None:
                try:
                    pm.broadcast_event({"type": "chat_message_added", "message": msg})
                except Exception:
                    pass

    return {
        **result,
        "pinned_count": db.get_pinned_count(),
        "max_pinned": MAX_PINNED_MESSAGES,
    }


@router.post("/api/chat/cancel")
async def cancel_chat_generation(request: Request) -> dict[str, Any]:
    llm_manager = _get_llm_manager(request)
    cancelled = llm_manager.cancel_active_chats()
    return {"ok": True, "cancelled": cancelled}


@router.post("/api/chat/messages/{message_id}/pin")
async def pin_chat_message(message_id: int, request: Request) -> dict[str, Any]:
    db = _get_db(request)
    try:
        msg = db.pin_chat_message(message_id)
    except PinLimitExceededError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(exc),
        ) from exc
    if msg is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Chat message {message_id} not found",
        )
    return {
        "message": msg,
        "pinned_count": db.get_pinned_count(),
        "max_pinned": MAX_PINNED_MESSAGES,
    }


@router.delete("/api/chat/messages/{message_id}/pin")
async def unpin_chat_message(message_id: int, request: Request) -> dict[str, Any]:
    db = _get_db(request)
    msg = db.unpin_chat_message(message_id)
    if msg is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Chat message {message_id} not found",
        )
    return {
        "message": msg,
        "pinned_count": db.get_pinned_count(),
        "max_pinned": MAX_PINNED_MESSAGES,
    }


@router.delete("/api/chat/messages")
async def clear_chat_messages(
    request: Request,
    include_pinned: bool = False,
) -> dict[str, Any]:
    db = _get_db(request)
    deleted = db.clear_chat_messages(include_pinned=include_pinned)
    return {
        "deleted": deleted,
        "pinned_count": db.get_pinned_count(),
        "max_pinned": MAX_PINNED_MESSAGES,
    }
