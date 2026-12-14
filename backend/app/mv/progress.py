"""MV 段内采样进度：内存级实时进度表。

MV 执行器此前用纯 HTTP 轮询等待 ComfyUI，拿不到采样步数进度，任务只有
0.05/0.3/0.9 这类阶段值。这里保存 WebSocket ``progress`` 事件的最近一次值，
按 ComfyUI ``prompt_id`` 索引（``mv_segment.prompt_id`` 已经落库，序列化时
直接按它回查，不需要新增表字段）。

进程内存储即可：MV 任务由本进程的 worker 线程执行，进度本身是易失数据，
后端重启会把未完成任务置为 failed，不存在跨进程读取需求。
"""
from __future__ import annotations

import threading
import time

_LOCK = threading.Lock()
# prompt_id -> {"value": int, "max": int, "node": str, "ts": float}
_PROGRESS: dict[str, dict] = {}


def record(prompt_id: str | None, payload: dict | None) -> None:
    """记录一次采样进度事件（ComfyUI progress 事件）。"""
    if not prompt_id or not isinstance(payload, dict):
        return
    try:
        value = int(payload.get("value") or 0)
        maximum = int(payload.get("max") or 0)
    except (TypeError, ValueError):
        return
    if maximum <= 0:
        return
    with _LOCK:
        _PROGRESS[prompt_id] = {
            "value": value,
            "max": maximum,
            "node": str(payload.get("node") or ""),
            "ts": time.time(),
        }


def percent(prompt_id: str | None) -> int | None:
    """返回 0-100 的采样进度；没有进度数据时返回 None。"""
    if not prompt_id:
        return None
    with _LOCK:
        item = _PROGRESS.get(prompt_id)
    if not item:
        return None
    maximum = item["max"] or 0
    if maximum <= 0:
        return None
    return max(0, min(100, int(round(item["value"] * 100 / maximum))))


def clear(prompt_id: str | None) -> None:
    """任务进入终态后清理，避免内存常驻。"""
    if not prompt_id:
        return
    with _LOCK:
        _PROGRESS.pop(prompt_id, None)
