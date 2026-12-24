"""数字人口播 B-roll 镜头插图生成（纯文生图，Qwen-Image T2I 模板）。

只负责「镜头 brief → 图片文件」，素材绑定由调用方写入 DigitalShot.image_path。
"""
from __future__ import annotations

import logging
import random
from pathlib import Path

from app.core.config import get_settings
from app.integrations.comfyui import ComfyUIError
from app.mv import workflow as mv_workflow

logger = logging.getLogger(__name__)


def generate_broll_image(
    client,
    *,
    shot_seq: int,
    visual_brief: str,
    aspect_ratio: str,
    out_path: Path,
    script_text: str = "",
    seed: int | None = None,
    client_id: str | None = None,
    timeout_seconds: float | None = None,
) -> Path:
    """用给定 ComfyUI 客户端生成一张 B-roll 图并写入 out_path。"""
    brief = (visual_brief or "").strip()
    if not brief:
        raise ValueError("B-roll 镜头缺少画面说明（visual_brief），无法生成插图")
    used_seed = seed if seed is not None else random.randint(0, 2**31 - 1)
    wf, output_node = mv_workflow.build_broll_workflow(
        visual_brief=brief, aspect_ratio=aspect_ratio, script_text=script_text, seed=used_seed
    )
    timeout = timeout_seconds or get_settings().mv_keyframe_timeout_seconds
    prompt_id = client.submit_prompt(wf, client_id=client_id or f"director-lab:digital:broll:{shot_seq}")
    done, error = client.wait_for_job_http(prompt_id, poll_deadline=timeout)
    if not done:
        raise ComfyUIError("comfy_execution_error", f"B-roll 镜头 {shot_seq} 插图未完成：{error or '超时'}")
    if error:
        raise ComfyUIError("comfy_execution_error", error)
    history = client.get_history(prompt_id)
    if history is None:
        raise ComfyUIError("output_missing", f"B-roll 镜头 {shot_seq} 插图产物缺失（history 为空）")
    items = client.extract_outputs(history).get(output_node) or []
    if not items:
        raise ComfyUIError("output_missing", f"B-roll 镜头 {shot_seq} 输出节点 {output_node} 无产物")
    item = items[0]
    content = client.download_file(
        item["filename"], item.get("subfolder", ""), item.get("type", "output")
    )
    if not content:
        raise ComfyUIError("output_missing", f"B-roll 镜头 {shot_seq} 插图产物为空")
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_bytes(content)
    return out_path
