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


def generate_shot_broll_image(db, task, shot, *, client_factory=None) -> None:
    """镜头级重绘：为单个 broll_image 镜头生成/重新生成插图并绑定到镜头。

    先写临时文件再原子替换，生成失败时保留旧图，只把失败信息写进镜头 error_*。
    """
    from app.integrations import comfyui_pool as pool_module
    from app.mv import service
    from app.services.errors import biz_error

    if shot.shot_type != "broll_image":
        raise biz_error(
            code="digital_shot_material_invalid", http=422, message="只有插图（broll_image）镜头可以生成配图"
        )
    if not (shot.visual_brief or "").strip():
        raise biz_error(
            code="digital_broll_brief_required", http=422, message="该镜头缺少画面说明（visual_brief），无法生成配图"
        )
    out_dir = service.task_dir(task.id) / "shots"
    out_dir.mkdir(parents=True, exist_ok=True)
    final_path = out_dir / f"{shot.id}.png"
    tmp_path = out_dir / f"{shot.id}.tmp.png"
    factory = client_factory or pool_module.acquire_client_by_load
    try:
        client, _instance = factory()
        generate_broll_image(
            client,
            shot_seq=shot.seq,
            visual_brief=shot.visual_brief,
            aspect_ratio=task.aspect_ratio or "9:16",
            out_path=tmp_path,
            script_text=shot.script_text or "",
            client_id=f"director-lab:digital:broll:{task.id}:{shot.seq}:{shot.id}",
        )
        tmp_path.replace(final_path)
    except Exception as exc:
        tmp_path.unlink(missing_ok=True)
        shot.error_code = "broll_generation_failed"
        shot.error_message = str(exc)[:500]
        db.commit()
        logger.warning("B-roll 镜头 %s 单镜重绘失败：%s", shot.seq, exc)
        raise
    shot.image_path = final_path.as_posix()
    shot.error_code = None
    shot.error_message = None
    db.commit()


def fill_task_broll_images(db, task, *, client_factory=None) -> list[int]:
    """给缺少图片的 broll_image 镜头批量补图，返回已补图的镜头序号。

    只处理 shot_type == 'broll_image' 且 image_path 为空、visual_brief 非空的镜头；
    单个镜头失败不中断其余镜头，失败信息写入镜头 error_code/error_message。
    """
    from app.integrations import comfyui_pool as pool_module
    from app.mv import service, storyboard_store

    shots = storyboard_store._shots_of(db, task.id)
    pending = [
        shot for shot in shots
        if shot.shot_type == "broll_image" and not shot.image_path and (shot.visual_brief or "").strip()
    ]
    if not pending:
        return []
    factory = client_factory or pool_module.acquire_client_by_load
    client, _instance = factory()
    filled: list[int] = []
    out_dir = service.task_dir(task.id) / "shots"
    for shot in pending:
        out_path = out_dir / f"{shot.id}.png"
        try:
            generate_broll_image(
                client,
                shot_seq=shot.seq,
                visual_brief=shot.visual_brief,
                aspect_ratio=task.aspect_ratio or "9:16",
                out_path=out_path,
                script_text=shot.script_text or "",
                client_id=f"director-lab:digital:broll:{task.id}:{shot.seq}",
            )
            shot.image_path = out_path.as_posix()
            shot.error_code = None
            shot.error_message = None
            filled.append(shot.seq)
        except Exception as exc:  # noqa: BLE001 - 单镜头失败不阻断批量补图
            shot.error_code = "broll_generation_failed"
            shot.error_message = str(exc)[:500]
            logger.warning("B-roll 镜头 %s 补图失败：%s", shot.seq, exc)
    db.commit()
    return filled
