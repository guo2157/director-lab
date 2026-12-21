"""在线更新接口（仅本机桌面进程使用）。

接口只监听本机回环地址；额外拒绝带外部 X-Forwarded-For 的代理请求，
避免公网部署（nginx 反代）把下载地址和更新器启动能力暴露给远程。
"""
from __future__ import annotations

import os

from fastapi import APIRouter, Depends, Request

from app.services import errors
from app.services.update.errors import UpdateError
from app.services.update.manager import get_manager

router = APIRouter(prefix="/api/update", tags=["update"])

_LOCAL_HOSTS = {"127.0.0.1", "::1", "localhost", "testclient"}


def _raise_http(exc: UpdateError):
    raise errors.AppError(exc.code, exc.message, exc.http_status, **exc.extra)


def _is_local_client(host: str, x_forwarded_for: str | None = None) -> bool:
    if os.environ.get("DLAB_UPDATE_ALLOW_REMOTE") == "1":
        return True
    if host not in _LOCAL_HOSTS:
        return False
    if x_forwarded_for:
        first = x_forwarded_for.split(",")[0].strip()
        if first and first not in _LOCAL_HOSTS:
            return False
    return True


def require_local(request: Request) -> None:
    host = request.client.host if request.client else ""
    xff = request.headers.get("x-forwarded-for")
    if not _is_local_client(host, xff):
        raise errors.AppError("update_local_only", "更新接口仅允许本机访问", 403)


@router.get("/info", dependencies=[Depends(require_local)])
def update_info() -> dict:
    try:
        return get_manager().info()
    except UpdateError as exc:
        _raise_http(exc)


@router.post("/check", dependencies=[Depends(require_local)])
def update_check() -> dict:
    try:
        return get_manager().check()
    except UpdateError as exc:
        _raise_http(exc)


@router.post("/download", dependencies=[Depends(require_local)])
def update_download() -> dict:
    try:
        return get_manager().start_download()
    except UpdateError as exc:
        _raise_http(exc)


@router.get("/status", dependencies=[Depends(require_local)])
def update_status() -> dict:
    try:
        return get_manager().status()
    except UpdateError as exc:
        _raise_http(exc)


@router.post("/cancel", dependencies=[Depends(require_local)])
def update_cancel() -> dict:
    try:
        return get_manager().cancel_download()
    except UpdateError as exc:
        _raise_http(exc)


@router.get("/readiness", dependencies=[Depends(require_local)])
def update_readiness() -> dict:
    try:
        return get_manager().readiness()
    except UpdateError as exc:
        _raise_http(exc)


@router.post("/install", dependencies=[Depends(require_local)])
def update_install(payload: dict = None) -> dict:
    try:
        return get_manager().install(payload or {})
    except UpdateError as exc:
        _raise_http(exc)
