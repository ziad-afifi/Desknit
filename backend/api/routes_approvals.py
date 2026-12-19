"""REST routes for the Layer-2 Approval Queue."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException, Request, status

from backend.db import Database
from backend.tools.approval_queue import (
    ApprovalNotFoundError,
    ApprovalQueue,
    ApprovalStateError,
)

router = APIRouter()

_MIN_APPROVALS_LIMIT = 1
_MAX_APPROVALS_LIMIT = 500


def _get_db(request: Request) -> Database:
    return request.app.state.db


def _get_approval_queue(request: Request) -> ApprovalQueue:
    return request.app.state.approval_queue


def _clamp_limit(limit: int) -> int:
    return max(_MIN_APPROVALS_LIMIT, min(_MAX_APPROVALS_LIMIT, limit))


@router.get("/api/approvals")
async def list_approvals(
    request: Request,
    status: str | None = None,
    limit: int = 100,
) -> dict[str, Any]:
    """List approval requests, optionally filtered by lifecycle status."""
    db = _get_db(request)
    clamped = _clamp_limit(limit)
    try:
        approvals = db.list_approval_requests(status=status, limit=clamped)
    except ValueError as exc:
        raise HTTPException(
            status_code=400,
            detail=str(exc),
        ) from exc
    return {
        "approvals": approvals,
        "pending_count": db.count_pending_approvals(),
    }


@router.get("/api/approvals/{approval_id}")
async def get_approval(approval_id: int, request: Request) -> dict[str, Any]:
    """Fetch a single approval request by ID."""
    db = _get_db(request)
    row = db.get_approval_request(approval_id)
    if row is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Approval request {approval_id} not found",
        )
    return {
        "approval": row,
        "pending_count": db.count_pending_approvals(),
    }


@router.post("/api/approvals/{approval_id}/approve")
async def approve_request(approval_id: int, request: Request) -> dict[str, Any]:
    """Atomically approve and synchronously execute a PENDING approval request."""
    db = _get_db(request)
    approval_queue = _get_approval_queue(request)
    try:
        finalized_row = await approval_queue.approve_and_execute(approval_id)
    except ApprovalNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(exc),
        ) from exc
    except ApprovalStateError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(exc),
        ) from exc
    return {
        "approval": finalized_row,
        "pending_count": db.count_pending_approvals(),
    }


@router.post("/api/approvals/{approval_id}/reject")
async def reject_request(approval_id: int, request: Request) -> dict[str, Any]:
    """Reject a PENDING approval request without executing it."""
    db = _get_db(request)
    approval_queue = _get_approval_queue(request)
    try:
        rejected_row = approval_queue.reject(approval_id)
    except ApprovalNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(exc),
        ) from exc
    except ApprovalStateError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(exc),
        ) from exc
    return {
        "approval": rejected_row,
        "pending_count": db.count_pending_approvals(),
    }
