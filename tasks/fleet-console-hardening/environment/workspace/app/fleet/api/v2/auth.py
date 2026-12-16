"""/api/v2/auth and /api/v2/users/me"""
from __future__ import annotations

import sqlite3

from fastapi import APIRouter, Depends, Request, Response

from ...schemas import models
from ...services import auth_service, users
from ...services.common import Principal
from ..deps import client_ip, get_conn, get_principal

router = APIRouter(tags=["auth"])


@router.post("/auth/login")
def login(body: models.LoginRequest, request: Request, conn: sqlite3.Connection = Depends(get_conn)) -> dict:
    return auth_service.login(conn, body.email, body.password, ip=client_ip(request),
                              user_agent=request.headers.get("user-agent", ""))


@router.post("/auth/refresh")
def refresh(body: models.RefreshRequest, request: Request, conn: sqlite3.Connection = Depends(get_conn)) -> dict:
    return auth_service.refresh(conn, body.refresh_token, ip=client_ip(request),
                                user_agent=request.headers.get("user-agent", ""))


@router.post("/auth/logout", status_code=204)
def logout(body: models.RefreshRequest, conn: sqlite3.Connection = Depends(get_conn)) -> Response:
    auth_service.logout(conn, body.refresh_token)
    return Response(status_code=204)


@router.post("/auth/password", status_code=204)
def change_password(body: models.PasswordChangeRequest, principal: Principal = Depends(get_principal),
                    conn: sqlite3.Connection = Depends(get_conn)) -> Response:
    auth_service.change_password(conn, principal, body.current_password, body.new_password)
    return Response(status_code=204)


@router.post("/auth/password-reset/request", status_code=202)
def request_reset(body: models.PasswordResetRequest, request: Request,
                  conn: sqlite3.Connection = Depends(get_conn)) -> dict:
    auth_service.request_password_reset(conn, body.email, ip=client_ip(request))
    return {"status": "If the address belongs to an account, a reset link has been sent."}


@router.post("/auth/password-reset/confirm", status_code=204)
def confirm_reset(body: models.PasswordResetConfirm, request: Request,
                  conn: sqlite3.Connection = Depends(get_conn)) -> Response:
    auth_service.confirm_password_reset(conn, body.token, body.new_password, ip=client_ip(request))
    return Response(status_code=204)


@router.get("/users/me")
def me(principal: Principal = Depends(get_principal), conn: sqlite3.Connection = Depends(get_conn)) -> dict:
    user = users.present(auth_service.get_user(conn, principal.user_id))
    if principal.actor_id:
        user["impersonated_by"] = principal.actor_id
    return user


@router.patch("/users/me")
def update_me(body: models.ProfileUpdate, principal: Principal = Depends(get_principal),
              conn: sqlite3.Connection = Depends(get_conn)) -> dict:
    return users.update_profile(conn, principal, body.model_dump(exclude_unset=True))
