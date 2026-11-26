"""Local authority and session token management.
Shared by SpaceDeletor API gateways, eliminating reverse dependencies.
"""
from __future__ import annotations

import secrets
from typing import Optional
from fastapi import Header, HTTPException, Request

SESSION_TOKEN = secrets.token_urlsafe(32)

ALLOWED_ORIGINS = {
    "http://localhost:1420",
    "http://127.0.0.1:1420",
    "tauri://localhost",
    "http://tauri.localhost",
    "https://tauri.localhost",
}


def get_session_token() -> str:
    return SESSION_TOKEN


def verify_session_token(token: str) -> bool:
    return bool(token and secrets.compare_digest(token, SESSION_TOKEN))


def verify_origin(origin: Optional[str]) -> bool:
    if not origin:
        return True
    return origin in ALLOWED_ORIGINS


def origin_guard(request: Request) -> None:
    """Bootstrap guard for session issuance. Verifies Origin header without requiring token."""
    origin = request.headers.get("origin")
    if origin and not verify_origin(origin):
        raise HTTPException(status_code=403, detail="不允许的来源")


def guard(
    request: Request,
    x_workspace_session: str = Header(default="", alias="X-Workspace-Session"),
    x_space_session: str = Header(default="", alias="X-Space-Session"),
) -> None:
    """Standard guard for protected routes. Verifies Origin and session token."""
    origin = request.headers.get("origin")
    if origin and not verify_origin(origin):
        raise HTTPException(status_code=403, detail="不允许的来源")

    token = x_space_session or x_workspace_session
    if not verify_session_token(token):
        raise HTTPException(status_code=403, detail="请重新连接本地服务")
