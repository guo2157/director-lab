"""语音口播唱歌整合 Phase 2：全局音色库只读 Adapter。

职责边界（刻意收窄，避免动线上写行为）：
- 只读：列音色库、试听（走真实 TTS Job / 缓存）、能力探测；
- 不加：克隆/设计/编辑/启停/删除等写操作（这些需要用户先拍板「确认卡 vs 现有自动批准」，
  见 docs/agent-media/voice-talking-sing-p0a-capability-matrix.md §7）。

复用原则：直接委托 `app.api.v1.voice_library` 的既有实现（列表 / 试听 / 能力），
不复制 SQL、不重拼供应商请求；用**运行期导入**避免 services → api 的编译期依赖
（与 chat/pre_handlers.py 对 app.api.v1.agent 的处理同口径）。

返回结构统一为 `{"ok": bool, "data": ..., "error_code": str|None, "error": str|None}`，
由 Handler 决定如何组织成对话文案。
"""
from __future__ import annotations

from sqlalchemy.orm import Session


def _wrap_ok(data) -> dict:
    return {"ok": True, "data": data, "error_code": None, "error": None}


def _wrap_err(exc: Exception) -> dict:
    code = getattr(exc, "code", None) or getattr(exc, "error_code", None) or "voice_library_error"
    # biz_error 附带 message
    msg = getattr(exc, "message", None) or str(exc) or code
    return {"ok": False, "data": None, "error_code": code, "error": msg}


def capabilities(db: Session) -> dict:
    """各音色来源（preset/design/clone）后端是否解析到可用工作流。"""
    try:
        from app.api.v1 import voice_library as vl

        return _wrap_ok(vl.capabilities(db))
    except Exception as exc:  # noqa: BLE001 查询失败如实反馈
        return _wrap_err(exc)


def list_voice_library(
    db: Session,
    *,
    search: str | None = None,
    source: str | None = None,
    gender: str | None = None,
    language: str | None = None,
    style: str | None = None,
    enabled: bool | None = None,
) -> dict:
    """列出全局音色库（支持与 /api/voice-library 相同的过滤项）。"""
    try:
        from app.api.v1 import voice_library as vl

        data = vl.list_voices(
            db,
            search=search,
            source=source,
            gender=gender,
            language=language,
            style=style,
            enabled=enabled,
        )
        return _wrap_ok(data)
    except Exception as exc:  # noqa: BLE001
        return _wrap_err(exc)


def preview_voice_library(
    db: Session,
    voice_id: str,
    *,
    text: str | None = None,
    emotion: str | None = None,
    speed: float | None = None,
) -> dict:
    """试听指定音色；走真实 TTS Job 或缓存，绝不伪造 URL。

    返回 data 形如 `{"job_id": ...}`（需轮询）或
    `{"cached": True, "asset_id": ..., "preview_url": ...}`（缓存命中，可直接播放）。
    """
    try:
        from app.api.v1 import voice_library as vl

        payload = vl.PreviewRequest(text=text, emotion=emotion, speed=speed)
        data = vl.preview_voice(voice_id, db, payload)
        return _wrap_ok(data)
    except Exception as exc:  # noqa: BLE001
        return _wrap_err(exc)


__all__ = [
    "capabilities",
    "list_voice_library",
    "preview_voice_library",
]
