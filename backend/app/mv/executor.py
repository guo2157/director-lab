"""MV 关键帧执行器（worker 线程入口）。

职责边界：
- 全局同一时刻只有 1 个 MV 工作单元（由 scheduler 保证，见 §7 调度优先级）；
- 单任务内按 `seq` 串行生成全部分段关键帧，不与视频段并行；
- ComfyUI 上传 / 提交 / 轮询 / 下载全部在短事务外执行，状态流转只走
  `mv.service` 的状态机函数；
- `render_mock` 时用占位图替代真实渲染，便于无 GPU 环境联调。

失败口径（文档 §2.5 / §5）：任一段关键帧失败 → 该段与主任务均置 failed，
用户可「重新生成全部关键帧」回到 generating_keyframes。
"""
from __future__ import annotations

import logging
import random
import shutil
import time
from collections.abc import Callable
from pathlib import Path

from app.core.config import get_settings, stored_path
from app.core.database import SessionLocal
from app.integrations import comfyui_pool
from app.integrations.comfyui import ComfyUIError
from app.models import ids
from app.models.mv import MvAsset, MvSegment, MvTask
from app.mv import assets as mv_assets
from app.mv import caption_render
from app.mv import digital_render_service as mv_digital_render
from app.mv import media as mv_media
from app.mv import progress as mv_progress
from app.mv import references as mv_refs
from app.mv import service
from app.mv import singing as mv_singing
from app.mv import workflow as mv_workflow

logger = logging.getLogger(__name__)


class _Cancelled(Exception):
    """任务在生成过程中被取消（不再写失败状态，cancel_task 已落库）。"""


def keyframe_dir(task_id: str) -> Path:
    return service.task_dir(task_id) / "keyframes"


def keyframe_path(task_id: str, seq: int) -> Path:
    return keyframe_dir(task_id) / f"keyframe_{seq:03d}.png"


def video_dir(task_id: str) -> Path:
    return service.task_dir(task_id) / "videos"


def video_path(task_id: str, seq: int) -> Path:
    return video_dir(task_id) / f"segment_{seq:03d}.mp4"


def concat_dir(task_id: str) -> Path:
    return service.task_dir(task_id) / "concat"


def concat_segment_path(task_id: str, seq: int) -> Path:
    return concat_dir(task_id) / f"normalized_{seq:03d}.mp4"


def output_path(task_id: str) -> Path:
    return service.task_dir(task_id) / "mv.mp4"


def asset_dir(task_id: str) -> Path:
    return service.task_dir(task_id) / "assets"


def asset_path(task_id: str, asset_id: str) -> Path:
    return asset_dir(task_id) / f"asset_{asset_id}.png"


def _is_running(task_id: str) -> bool:
    db = SessionLocal()
    try:
        task = db.get(MvTask, task_id)
        return task is not None and task.status == "generating_keyframes"
    finally:
        db.close()


def _assets_running(task_id: str) -> bool:
    """形象资产仍在生成：主任务仍处于 generating_assets（未被取消 / 改写）。"""
    db = SessionLocal()
    try:
        task = db.get(MvTask, task_id)
        return task is not None and task.status == "generating_assets"
    finally:
        db.close()


def _video_running(task_id: str, segment_id: str) -> bool:
    """分段仍在生成：任务仍处于分段阶段且该段状态未被取消 / 改写。"""
    db = SessionLocal()
    try:
        task = db.get(MvTask, task_id)
        seg = db.get(MvSegment, segment_id)
        return (
            task is not None
            and task.status == "generating_segments"
            and seg is not None
            and seg.status == "generating_video"
        )
    finally:
        db.close()


def _concat_running(task_id: str) -> bool:
    """拼接仍在进行：主任务仍处于 concatenating（未被取消 / 改写）。"""
    db = SessionLocal()
    try:
        task = db.get(MvTask, task_id)
        return task is not None and task.status == "concatenating"
    finally:
        db.close()


def _record_remote(task_id: str, segment_id: str, prompt_id: str, instance_url: str) -> None:
    db = SessionLocal()
    try:
        seg = db.get(MvSegment, segment_id)
        if seg is None:
            return
        seg.prompt_id = prompt_id
        seg.instance_url = instance_url
        db.commit()
    finally:
        db.close()


def _fail(task_id: str, segment_id: str, error_code: str, error_message: str) -> None:
    db = SessionLocal()
    try:
        task = db.get(MvTask, task_id)
        seg = db.get(MvSegment, segment_id)
        if task is None:
            return
        service.fail_keyframe(db, task, seg, error_code=error_code, error_message=error_message)
    finally:
        db.close()


def _fail_video(task_id: str, segment_id: str, error_code: str, error_message: str) -> None:
    db = SessionLocal()
    try:
        task = db.get(MvTask, task_id)
        seg = db.get(MvSegment, segment_id)
        if task is None or seg is None:
            return
        service.fail_segment(db, task, seg, error_code=error_code, error_message=error_message)
    finally:
        db.close()


def _record_asset_remote(task_id: str, asset_id: str, prompt_id: str, instance_url: str) -> None:
    db = SessionLocal()
    try:
        asset = db.get(MvAsset, asset_id)
        if asset is None:
            return
        asset.prompt_id = prompt_id
        asset.instance_url = instance_url
        db.commit()
    finally:
        db.close()


def _fail_assets(task_id: str, error_code: str, error_message: str) -> None:
    db = SessionLocal()
    try:
        task = db.get(MvTask, task_id)
        if task is None:
            return
        service.fail_assets(db, task, error_code=error_code, error_message=error_message)
    finally:
        db.close()


def _wait_done(
    client,
    prompt_id: str,
    is_active: Callable[[], bool],
    *,
    timeout_seconds: float,
    timeout_message: str,
) -> None:
    deadline = time.time() + float(timeout_seconds)
    while True:
        if not is_active():
            raise _Cancelled()
        # 窗口 30s：既保证取消能在 30s 内生效，又避免频繁重建 WebSocket 连接
        window_end = min(deadline, time.time() + 30.0)
        try:
            # 优先走 WebSocket：既能实时收到采样步数（progress 事件），
            # 又比 HTTP 轮询更早感知完成；窗口到期或被取消时重新建连，
            # WS 不可用/断线时该方法内部自动降级为 history 轮询。
            done, error = client.wait_for_job_ws(
                prompt_id,
                on_progress=lambda payload: mv_progress.record(prompt_id, payload),
                poll_deadline=window_end,
            )
        except ComfyUIError:
            # 瞬时网络抖动：继续等到截止时间，超时后统一按 comfy_timeout 失败
            done, error = False, None
        if done:
            mv_progress.clear(prompt_id)
            if error:
                raise ComfyUIError("comfy_execution_error", error)
            return
        if time.time() >= deadline:
            raise ComfyUIError("comfy_timeout", timeout_message)


def _generate_asset(
    *,
    task_id: str,
    asset_id: str,
    asset_type: str,
    name: str,
    description: str,
) -> bytes:
    """生成一张形象资产图（角色定妆 / 场景基准 / 道具锚定），走纯文生图工作流。"""
    prompt = mv_assets.build_asset_prompt(asset_type, name, description)
    negative = mv_assets.asset_negative(asset_type)
    if get_settings().render_mock:
        from app.services.mock_render import mock_outputs

        records = mock_outputs({"cover": "1"}, f"mv-asset-{asset_id[-8:]}")
        return records[0]["content"]

    seed = random.randint(0, 2**31 - 1)
    try:
        client, instance = comfyui_pool.acquire_client_by_load()
    except ComfyUIError as exc:
        raise ComfyUIError(
            "comfy_unreachable", f"MV 资产图生成取不到 ComfyUI 实例：{exc.message}"
        ) from exc

    try:
        wf, output_node = mv_workflow.build_asset_workflow(
            prompt=prompt, negative=negative, seed=seed, asset_type=asset_type
        )
        prompt_id = client.submit_prompt(
            wf, client_id=f"director-lab:mv:{task_id}:asset:{asset_id[:8]}"
        )
        _record_asset_remote(task_id, asset_id, prompt_id, str(instance.get("base_url") or ""))
        _wait_done(
            client,
            prompt_id,
            lambda: _assets_running(task_id),
            timeout_seconds=get_settings().mv_keyframe_timeout_seconds,
            timeout_message="资产图生成超时",
        )

        history = client.get_history(prompt_id)
        if history is None:
            raise ComfyUIError("output_missing", "资产图产物缺失（history 为空）")
        done, error = client.is_job_done(history)
        if not done:
            raise ComfyUIError("output_missing", "资产图任务未进入终态")
        if error:
            raise ComfyUIError("comfy_execution_error", error)
        items = client.extract_outputs(history).get(output_node) or []
        if not items:
            raise ComfyUIError("output_missing", f"资产图输出节点 {output_node} 无产物")
        item = items[0]
        return client.download_file(
            item["filename"], item.get("subfolder", ""), item.get("type", "output")
        )
    except _Cancelled:
        raise
    except ComfyUIError:
        raise
    except Exception as exc:
        raise ComfyUIError("mv_asset_failed", f"{type(exc).__name__}: {exc}") from exc


def _generate_keyframe(
    *,
    task_id: str,
    segment_id: str,
    seq: int,
    theme: str,
    description: str,
    slot_values: dict[str, str],
    slot_names: dict[str, str] | None = None,
    task_type: str = "mv",
    aspect_ratio: str = "16:9",
) -> bytes:
    prompt = mv_workflow.build_keyframe_prompt(theme, description, slot_values, slot_names)
    if get_settings().render_mock:
        from app.services.mock_render import mock_outputs

        records = mock_outputs({"cover": "1"}, f"mv-{task_id[-8:]}-{seq:03d}")
        return records[0]["content"]

    seed = random.randint(0, 2**31 - 1)
    try:
        client, instance = comfyui_pool.acquire_client_by_load()
    except ComfyUIError as exc:
        raise ComfyUIError("comfy_unreachable", f"MV 关键帧生成取不到 ComfyUI 实例：{exc.message}") from exc

    try:
        uploaded: dict[str, str] = {}
        for slot, path in slot_values.items():
            uploaded[slot] = client.upload_image(path)
        if task_type in {"digital", "sing"}:
            wf, output_node = mv_workflow.build_digital_keyframe_workflow(
                reference_name=uploaded["ref_identity"], seed=seed, aspect_ratio=aspect_ratio
            )
        else:
            wf, output_node = mv_workflow.build_keyframe_workflow(
                prompt=prompt, seed=seed, slot_values=uploaded
            )
        prompt_id = client.submit_prompt(wf, client_id=f"director-lab:mv:{task_id}:{seq:03d}")
        _record_remote(task_id, segment_id, prompt_id, str(instance.get("base_url") or ""))
        _wait_done(
            client,
            prompt_id,
            lambda: _is_running(task_id),
            timeout_seconds=get_settings().mv_keyframe_timeout_seconds,
            timeout_message="关键帧生成超时",
        )

        history = client.get_history(prompt_id)
        if history is None:
            raise ComfyUIError("output_missing", "关键帧产物缺失（history 为空）")
        done, error = client.is_job_done(history)
        if not done:
            raise ComfyUIError("output_missing", "关键帧任务未进入终态")
        if error:
            raise ComfyUIError("comfy_execution_error", error)
        items = client.extract_outputs(history).get(output_node) or []
        if not items:
            raise ComfyUIError("output_missing", f"关键帧输出节点 {output_node} 无产物")
        item = items[0]
        return client.download_file(
            item["filename"], item.get("subfolder", ""), item.get("type", "output")
        )
    except _Cancelled:
        raise
    except ComfyUIError:
        raise
    except Exception as exc:
        raise ComfyUIError("mv_keyframe_failed", f"{type(exc).__name__}: {exc}") from exc


def execute_task(task_id: str) -> None:
    """worker 线程入口：按主任务状态分发资产 / 关键帧 / 拼接工作单元。"""
    db = SessionLocal()
    try:
        task = db.get(MvTask, task_id)
        status = task.status if task is not None else None
    finally:
        db.close()
    if status == "concatenating":
        _execute_concatenation(task_id)
        return
    if status == "generating_assets":
        db = SessionLocal()
        try:
            task = db.get(MvTask, task_id)
            if task is not None and task.task_type in {"digital", "sing"}:
                service.complete_assets(db, task)
                status = task.status
        finally:
            db.close()
        if status == "generating_assets":
            _execute_assets(task_id)
            return
    if status == "generating_keyframes":
        _execute_keyframes(task_id)


def _execute_assets(task_id: str) -> None:
    """为一个已认领的 MV 任务提取并生成形象资产（角色定妆 / 场景基准 / 道具锚定）。"""
    db = SessionLocal()
    try:
        task = db.get(MvTask, task_id)
        if task is None or task.status != "generating_assets":
            return
        theme = task.theme
        lyrics = task.lyrics or ""
        existing = service.list_assets(db, task_id)
    finally:
        db.close()

    # 已有资产记录（重试场景）复用；否则从主题与歌词 LLM 提取并落库
    if not existing:
        specs = mv_assets.sanitize_asset_specs(mv_assets.generate_asset_specs(theme, lyrics))
        db = SessionLocal()
        try:
            task = db.get(MvTask, task_id)
            if task is None or task.status != "generating_assets":
                return
            seq = 0
            for asset_type, key in (
                ("character", "characters"),
                ("scene", "scenes"),
                ("prop", "props"),
            ):
                for item in specs.get(key) or []:
                    seq += 1
                    db.add(
                        MvAsset(
                            id=ids.mv_asset_id(),
                            task_id=task_id,
                            asset_type=asset_type,
                            name=item["name"],
                            description=item["description"],
                            status="pending",
                            seq=seq,
                        )
                    )
            db.commit()
            existing = service.list_assets(db, task_id)
        finally:
            db.close()

    if not existing:
        # 无资产时直接进入关键帧（退化为无参考图，至少不卡在资产阶段）
        db = SessionLocal()
        try:
            task = db.get(MvTask, task_id)
            if task is not None and task.status == "generating_assets":
                service.complete_assets(db, task)
        finally:
            db.close()
        return

    for asset in existing:
        if not _assets_running(task_id):
            return
        db = SessionLocal()
        try:
            asset = db.get(MvAsset, asset.id)
            task = db.get(MvTask, task_id)
            if task is None or task.status != "generating_assets":
                return
            if asset.status == "succeeded" and asset.image_path:
                continue
            service.start_asset_generation(db, asset)
            asset_type = asset.asset_type
            name = asset.name
            description = asset.description
            asset_id = asset.id
        finally:
            db.close()

        try:
            content = _generate_asset(
                task_id=task_id,
                asset_id=asset_id,
                asset_type=asset_type,
                name=name,
                description=description,
            )
        except _Cancelled:
            return
        except ComfyUIError as exc:
            _fail_assets(task_id, exc.code, f"{name} 资产图生成失败：{exc.message}")
            return

        path = asset_path(task_id, asset_id)
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content)
        except OSError as exc:
            _fail_assets(task_id, "insufficient_storage", f"写入资产图失败：{exc}")
            return

        db = SessionLocal()
        try:
            asset = db.get(MvAsset, asset_id)
            if asset is None:
                return
            service.complete_asset(db, asset, path.as_posix())
        finally:
            db.close()

    # 全部资产生成完成 → 进入关键帧阶段
    db = SessionLocal()
    try:
        task = db.get(MvTask, task_id)
        if task is None or task.status != "generating_assets":
            return
        service.complete_assets(db, task)
    finally:
        db.close()


def _build_keyframe_slots(task_id: str, task: MvTask) -> tuple[dict[str, str], dict[str, str]]:
    """组装关键帧参考图槽位：资产图为主，手动上传参考图补充。

    返回 (slot_values, slot_names)：slot_values 为 {槽位: 本地文件路径}，
    slot_names 为 {槽位: 展示名}。资产图优先占位：场景→ref_scene、
    角色→ref_identity/ref_character_2/ref_character_3、道具→ref_prop；
    手动参考图补充到剩余角色槽位。
    """
    slot_values: dict[str, str] = {}
    slot_names: dict[str, str] = {}

    db = SessionLocal()
    try:
        rows = service.list_assets(db, task_id)
    finally:
        db.close()

    scenes = [a for a in rows if a.asset_type == "scene" and a.image_path and Path(a.image_path).is_file()]
    characters = [a for a in rows if a.asset_type == "character" and a.image_path and Path(a.image_path).is_file()]
    props = [a for a in rows if a.asset_type == "prop" and a.image_path and Path(a.image_path).is_file()]

    if scenes:
        slot_values["ref_scene"] = scenes[0].image_path
        slot_names["ref_scene"] = scenes[0].name
    char_slots = ("ref_identity", "ref_character_2", "ref_character_3")
    for slot, asset in zip(char_slots, characters):
        slot_values[slot] = asset.image_path
        slot_names[slot] = asset.name
    if props:
        slot_values["ref_prop"] = props[0].image_path
        slot_names["ref_prop"] = props[0].name

    # 手动上传参考图补充到剩余角色槽位
    manual = [p for p in service.reference_paths(task) if Path(p).is_file()]
    for path in manual:
        placed = False
        for slot in char_slots:
            if slot not in slot_values:
                slot_values[slot] = path
                slot_names[slot] = "形象参考"
                placed = True
                break
        if not placed:
            break
    return slot_values, slot_names


def _generate_digital_master(
    *,
    task_id: str,
    segment_id: str,
    portrait: str,
    scene: str | None,
    aspect_ratio: str,
    appearance: str = "",
) -> bytes:
    """生成数字人口播母版（人物 + 可选场景融合），画布按 aspect_ratio 决定。"""
    if get_settings().render_mock:
        from app.services.mock_render import mock_outputs

        records = mock_outputs({"cover": "1"}, f"digital-master-{task_id[-8:]}")
        return records[0]["content"]

    seed = random.randint(0, 2**31 - 1)
    try:
        client, instance = comfyui_pool.acquire_client_by_load()
    except ComfyUIError as exc:
        raise ComfyUIError(
            "comfy_unreachable", f"数字人母版生成取不到 ComfyUI 实例：{exc.message}"
        ) from exc

    try:
        portrait_name = client.upload_image(portrait)
        scene_name = client.upload_image(scene) if scene else None
        wf, output_node = mv_workflow.build_digital_master_workflow(
            portrait_name=portrait_name,
            scene_name=scene_name,
            aspect_ratio=aspect_ratio,
            appearance=appearance,
            seed=seed,
        )
        prompt_id = client.submit_prompt(wf, client_id=f"director-lab:mv:{task_id}:master")
        _record_remote(task_id, segment_id, prompt_id, str(instance.get("base_url") or ""))
        _wait_done(
            client,
            prompt_id,
            lambda: _is_running(task_id),
            timeout_seconds=get_settings().mv_keyframe_timeout_seconds,
            timeout_message="数字人母版生成超时",
        )
        history = client.get_history(prompt_id)
        if history is None:
            raise ComfyUIError("output_missing", "数字人母版产物缺失（history 为空）")
        done, error = client.is_job_done(history)
        if not done:
            raise ComfyUIError("output_missing", "数字人母版任务未进入终态")
        if error:
            raise ComfyUIError("comfy_execution_error", error)
        items = client.extract_outputs(history).get(output_node) or []
        if not items:
            raise ComfyUIError("output_missing", f"数字人母版输出节点 {output_node} 无产物")
        item = items[0]
        return client.download_file(
            item["filename"], item.get("subfolder", ""), item.get("type", "output")
        )
    except _Cancelled:
        raise
    except ComfyUIError:
        raise
    except Exception as exc:
        raise ComfyUIError("digital_master_failed", f"{type(exc).__name__}: {exc}") from exc


def _execute_digital_keyframes(task_id: str) -> None:
    """口播与唱歌共用一张母版：单图不重绘，双图仅融合生成一次。"""
    db = SessionLocal()
    try:
        task = db.get(MvTask, task_id)
        if task is None or task.status != "generating_keyframes":
            return
        segments = service.list_segments(db, task_id)
        aspect_ratio = task.aspect_ratio
        appearance = task.appearance_prompt or ""
        manifest = service.task_manifest(task)
    finally:
        db.close()
    if not segments:
        _fail(task_id, "", "mv_reference_required", "口播参考图缺失")
        return

    # 按角色清单取图（与上传顺序无关）：composite 直接当母版；portrait + scene 才融合
    roles = {
        role: path
        for role, path in mv_refs.manifest_paths(manifest).items()
        if path and Path(path).is_file()
    }
    composite = roles.get("composite")
    portrait = roles.get("portrait")
    scene = roles.get("scene")
    if not composite and not portrait:
        _fail(
            task_id,
            segments[0].id,
            "mv_reference_required",
            "口播缺少可用的人物画面（需要 composite 或 portrait）",
        )
        return

    # 母版统一按画幅出图/归一化，避免错尺寸母版静默进入 H3
    width, height = mv_workflow.digital_master_size(aspect_ratio)
    master_path = Path(keyframe_path(task_id, 1).as_posix())
    single_source = composite or (None if scene else portrait)
    if single_source:
        # 单张完整画面 / 仅人物图：直接作为母版，不重绘，只做尺寸归一化
        try:
            content, _changed = mv_media.ensure_image_size(
                Path(single_source).read_bytes(), width, height
            )
        except (OSError, ValueError) as exc:
            _fail(task_id, segments[0].id, "digital_master_invalid", f"口播母版图无法使用：{exc}")
            return
        master_path.parent.mkdir(parents=True, exist_ok=True)
        master_path.write_bytes(content)
    else:
        need_render = not all(
            seg.status == "keyframe_ready" and seg.keyframe_path for seg in segments
        )
        if need_render:
            assert portrait
            first = segments[0]
            db = SessionLocal()
            try:
                seg = db.get(MvSegment, first.id)
                if seg is not None:
                    service.start_segment_keyframe(db, seg)
            finally:
                db.close()
            try:
                content = _generate_digital_master(
                    task_id=task_id,
                    segment_id=first.id,
                    portrait=portrait,
                    scene=scene,
                    aspect_ratio=aspect_ratio,
                    appearance=appearance,
                )
            except (_Cancelled, ComfyUIError) as exc:
                if isinstance(exc, ComfyUIError):
                    _fail(task_id, first.id, exc.code, f"口播分镜母版生成失败：{exc.message}")
                return
            try:
                content, _changed = mv_media.ensure_image_size(content, width, height)
            except ValueError as exc:
                _fail(task_id, first.id, "digital_master_invalid", f"口播母版尺寸异常：{exc}")
                return
            master_path.parent.mkdir(parents=True, exist_ok=True)
            master_path.write_bytes(content)

    db = SessionLocal()
    try:
        task = db.get(MvTask, task_id)
        if task is None or task.status != "generating_keyframes":
            return
        for seg in service.list_segments(db, task_id):
            if seg.status == "pending":
                service.start_segment_keyframe(db, seg)
            if seg.status == "generating_keyframe":
                service.complete_segment_keyframe(db, seg, master_path.as_posix())
        task.progress = 0.3
        db.commit()
        service.complete_keyframes(db, task)
        _auto_plan_digital_storyboard(db, task)
    finally:
        db.close()


def _auto_plan_digital_storyboard(db, task) -> None:
    """母版就绪后自动生成口播字幕（有文案 + 有时长 + 尚无字幕时）。

    口播不需要分镜镜头：只按口播原文短句切分并按音频停顿对齐字幕；任何失败只记日志，不影响主流程。
    """
    if task.task_type != "digital":
        return
    try:
        plan = mv_digital_render.ensure_task_captions(db, task)
        if plan.get("captions"):
            logger.info("任务 %s 自动生成口播字幕 %s 条", task.id, len(plan["captions"]))
    except Exception as exc:  # noqa: BLE001 - 自动字幕失败不阻断任务
        logger.warning("任务 %s 自动生成口播字幕失败（忽略）：%s", task.id, exc)


def _execute_keyframes(task_id: str) -> None:
    """为一个已认领的 MV 任务串行生成全部关键帧。"""
    db = SessionLocal()
    try:
        task = db.get(MvTask, task_id)
        if task is None or task.status != "generating_keyframes":
            return
        theme = task.theme
        is_digital = task.task_type in {"digital", "sing"}
        slot_values, slot_names = ({}, {}) if is_digital else _build_keyframe_slots(task_id, task)
        segments = [
            (seg.id, seg.seq, seg.status, bool(seg.keyframe_path))
            for seg in service.list_segments(db, task_id)
        ]
    finally:
        db.close()

    if is_digital:
        _execute_digital_keyframes(task_id)
        return
    if not segments:
        return
    total = len(segments)

    for segment_id, seq, status, has_keyframe in segments:
        if status == "keyframe_ready" and has_keyframe:
            continue
        if not _is_running(task_id):
            return
        db = SessionLocal()
        try:
            task = db.get(MvTask, task_id)
            seg = db.get(MvSegment, segment_id)
            if task is None or seg is None or task.status != "generating_keyframes":
                return
            service.start_segment_keyframe(db, seg)
            description = seg.description
        finally:
            db.close()

        try:
            content = _generate_keyframe(
                task_id=task_id,
                segment_id=segment_id,
                seq=seq,
                theme=theme,
                description=description,
                slot_values=slot_values,
                slot_names=slot_names,
                task_type=task.task_type,
                aspect_ratio=task.aspect_ratio,
            )
        except _Cancelled:
            return
        except ComfyUIError as exc:
            _fail(task_id, segment_id, exc.code, f"第 {seq} 段关键帧生成失败：{exc.message}")
            return

        path = keyframe_path(task_id, seq)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)

        db = SessionLocal()
        try:
            task = db.get(MvTask, task_id)
            seg = db.get(MvSegment, segment_id)
            if task is None or seg is None or task.status != "generating_keyframes":
                return
            service.complete_segment_keyframe(db, seg, path.as_posix())
            done = sum(
                1
                for s in service.list_segments(db, task_id)
                if s.status == "keyframe_ready" and s.keyframe_path
            )
            task.progress = 0.05 + 0.25 * done / total
            db.commit()
            if done == total:
                service.complete_keyframes(db, task)
        finally:
            db.close()


def _fail_concatenation(task_id: str, error_code: str, error_message: str) -> None:
    db = SessionLocal()
    try:
        task = db.get(MvTask, task_id)
        if task is None:
            return
        service.fail_concatenation(
            db, task, error_code=error_code, error_message=error_message
        )
    finally:
        db.close()


def _finish_concatenation_from_timeline(task_id: str, result: dict) -> None:
    """时间线装配完成：与旧拼接路径共用 complete_concatenation 收尾。"""
    db = SessionLocal()
    try:
        task = db.get(MvTask, task_id)
        if task is None or task.status != "concatenating":
            return
        service.complete_concatenation(
            db,
            task,
            output_path=result["output_path"],
            output_duration_ms=int(result["duration_ms"]),
        )
    finally:
        db.close()


def _singing_captions(segments: list[tuple]) -> list[dict]:
    """把唱歌分段歌词转成字幕轨道：每行按字符数比例分摊该分段时长。"""
    captions: list[dict] = []
    entries = sorted(
        (
            (int(seg[0]), str(seg[-1] or "").strip(), int(seg[3]), int(seg[4]))
            for seg in segments
        ),
        key=lambda item: item[0],
    )
    for _seq, lyric, start_ms, end_ms in entries:
        lines = [line.strip() for line in lyric.splitlines() if line.strip()]
        if not lines or end_ms <= start_ms:
            continue
        total = sum(len(line) for line in lines)
        cursor = max(0, start_ms)
        for index, line in enumerate(lines):
            if index == len(lines) - 1:
                line_end = end_ms
            else:
                line_end = cursor + max(1, int((end_ms - start_ms) * len(line) / total))
            if line_end > cursor:
                captions.append(
                    {
                        "text": line,
                        "start_ms": cursor,
                        "end_ms": min(line_end, end_ms),
                        "enabled": True,
                    }
                )
            cursor = line_end
    return captions


def _execute_concatenation(task_id: str) -> None:
    """拼接工作单元：逐段剥音轨裁剪 → 顺序拼接 → mux 用户完整音轨 → 高质量成片。"""
    db = SessionLocal()
    try:
        task = db.get(MvTask, task_id)
        if task is None or task.status != "concatenating":
            return
        audio_path = task.audio_path
        audio_duration_ms = int(task.audio_duration_ms or 0)
        aspect_ratio = task.aspect_ratio
        task_type = task.task_type
        segments = [
            (seg.seq, seg.status, seg.video_path, seg.start_ms, seg.end_ms, seg.lyric_text)
            for seg in service.list_segments(db, task_id)
        ]
        use_storyboard_timeline = False
        timeline_result = None
        timeline_error: str | None = None
        digital_captions: list[dict] = []
        if task_type == "digital":
            from app.mv import storyboard_store

            task_obj = db.get(MvTask, task_id)
            plan = mv_digital_render.ensure_task_captions(
                db, task_obj, storyboard_store.get_plan(db, task_id)
            )
            digital_captions = [
                {
                    "text": caption["text"],
                    "start_ms": caption["start_ms"],
                    "end_ms": caption["end_ms"],
                    "enabled": caption["enabled"],
                }
                for caption in plan.get("captions") or []
            ]
            use_storyboard_timeline = bool(plan["shots"]) and any(
                shot["shot_type"] != "presenter" for shot in plan["shots"]
            )
            if use_storyboard_timeline:
                if _disk_low():
                    use_storyboard_timeline = False
                    timeline_error = "insufficient_storage:磁盘剩余空间不足，无法合成成片"
                else:
                    try:
                        timeline_result = mv_digital_render.render_task_timeline(
                            db, task, burn_captions=True
                        )
                    except Exception as exc:  # noqa: BLE001 - 统一走失败态，不让工作单元崩
                        use_storyboard_timeline = False
                        timeline_error = f"{getattr(exc, 'code', None) or 'digital_render_invalid'}:{exc}"
    finally:
        db.close()

    if task_type == "digital" and timeline_error:
        code, _, message = timeline_error.partition(":")
        _fail_concatenation(task_id, code or "mv_processing_failed", message or "分镜成片合成失败")
        return
    if task_type == "digital" and use_storyboard_timeline and timeline_result:
        # 分镜含 B-roll / 标题卡：走时间线装配（已写回 task.output_path），
        # 之后与旧路径一样由 complete_concatenation 收尾状态。
        _finish_concatenation_from_timeline(task_id, timeline_result)
        return

    if not segments:
        _fail_concatenation(task_id, "mv_processing_failed", "没有可拼接的分段")
        return
    segments.sort(key=lambda item: item[0])
    missing = [seq for seq, status, video, _s, _e, _lyric in segments if status != "succeeded" or not video]
    if missing:
        _fail_concatenation(
            task_id,
            "mv_segments_incomplete",
            f"分段 {missing} 尚未成功，无法拼接",
        )
        return
    if not audio_path or not stored_path(audio_path).is_file():
        _fail_concatenation(task_id, "mv_processing_failed", "任务音轨缺失，无法拼接")
        return
    if audio_duration_ms <= 0:
        _fail_concatenation(task_id, "mv_processing_failed", "任务音轨时长缺失，无法拼接")
        return
    if _disk_low():
        _fail_concatenation(task_id, "insufficient_storage", "磁盘剩余空间不足，无法拼接成片")
        return

    try:
        normalized: list[Path] = []
        for seq, _status, video, start_ms, end_ms, _lyric in segments:
            if not _concat_running(task_id):
                raise _Cancelled()
            duration_seconds = max(0.001, (int(end_ms) - int(start_ms)) / 1000.0)
            part = concat_segment_path(task_id, seq)
            mv_media.normalize_segment_video(
                stored_path(video),
                part,
                duration_seconds=duration_seconds,
                width=service.video_size(aspect_ratio)[0],
                height=service.video_size(aspect_ratio)[1],
            )
            normalized.append(part)

        if not _concat_running(task_id):
            raise _Cancelled()
        merged = concat_dir(task_id) / "merged.mp4"
        mv_media.concat_videos(normalized, merged)

        if not _concat_running(task_id):
            raise _Cancelled()
        final = output_path(task_id)
        mv_media.mux_audio(
            merged,
            stored_path(audio_path),
            final,
            duration_seconds=audio_duration_ms / 1000.0,
        )
        caption_track = digital_captions
        if task_type == "sing":
            caption_track = singing.parse_lrc_captions(task.lyrics, audio_duration_ms)
            if not caption_track:
                caption_track = _singing_captions(segments)
        if caption_track:
            width, height = service.video_size(aspect_ratio)
            captioned = concat_dir(task_id) / "captioned.mp4"
            caption_render.burn_captions(
                final,
                captioned,
                caption_track,
                width=width,
                height=height,
                work_dir=concat_dir(task_id),
            )
            captioned.replace(final)
        actual_ms = mv_media.probe_duration_ms(final)
        if abs(actual_ms - audio_duration_ms) > 200:
            raise RuntimeError(
                f"成片时长 {actual_ms}ms 与音频时长 {audio_duration_ms}ms 误差超过 0.2 秒"
            )
    except _Cancelled:
        return
    except Exception as exc:  # noqa: BLE001
        _fail_concatenation(task_id, "mv_processing_failed", f"拼接成片失败：{exc}")
        return

    db = SessionLocal()
    try:
        task = db.get(MvTask, task_id)
        if task is None or task.status != "concatenating":
            return
        service.complete_concatenation(
            db, task, output_path=final.as_posix(), output_duration_ms=actual_ms
        )
    finally:
        db.close()

    # 成片成功后清理拼接中间文件，保留分段视频供失败排查 / 重试复用
    shutil.rmtree(concat_dir(task_id), ignore_errors=True)


def _disk_low() -> bool:
    settings = get_settings()
    try:
        free = shutil.disk_usage(Path(settings.media_dir)).free
    except OSError:
        return False
    return free < int(settings.mv_min_free_bytes)


def _generate_segment(
    *,
    task_id: str,
    segment_id: str,
    seq: int,
    theme: str,
    description: str,
    keyframe: str,
    reference_paths: list[str],
    target_frames: int,
    character_names: list[str] | None = None,
    audio_path: str | None = None,
    aspect_ratio: str = "16:9",
    task_type: str = "mv",
    expression_style: str = "natural",
    is_last_segment: bool = False,
    lyric_text: str | None = None,
    appearance: str = "",
    has_vocal: bool = True,
) -> bytes:
    """生成单个视频段：首帧 → ref_image，形象参考图 → ref_identity / character_2 / 3。"""
    active_slots = ["ref_image", *mv_workflow.REFERENCE_SLOTS[: len(reference_paths)]]
    prompt = mv_workflow.build_segment_prompt(
        theme, description, active_slots, character_names=character_names
    )
    if task_type == "digital":
        prompt = mv_workflow.build_digital_segment_prompt(
            appearance=appearance,
            expression_style=expression_style,
            is_last_segment=is_last_segment,
        )
    elif task_type == "sing":
        # 结构化唱歌提示词（人物 / 音频职责 / 镜头 / 演唱 / 情绪能量 / 动作 / 连续 / 禁止）；
        # 乐段、BPM 等由创建阶段 analyze_song 写入 description，这里作为「估算提示」并入，
        # 不写成逐字时间轴；歌词片段也只作上下文。
        style, mood, motion = mv_singing.parse_singing_theme(theme)
        audio_role = str(getattr(get_settings(), "mv_sing_audio_role", "fully_copy") or "fully_copy")
        if audio_role not in mv_singing.AUDIO_ROLES:
            audio_role = mv_singing.DEFAULT_AUDIO_ROLE
        prompt = mv_singing.build_singing_prompt(
            style=style,
            mood=mood,
            motion=motion,
            item={"lyric_text": lyric_text or ""},
            bpm=0,
            audio_role=audio_role,
            performance_hint=description,
            aspect_ratio=aspect_ratio,
            has_vocal=has_vocal,
        ) + "\n<lang>Chinese</lang>"
        # 唱歌提示词按逻辑编号写 <Picture 1>；模板静态声明里 ref_image 不是 1 号槽，
        # 提交前对齐模板编号，由 build_segment_workflow 统一重排回压缩后的 <Picture 1>
        picture_no = mv_workflow.picture_number("ref_image")
        if picture_no != 1:
            prompt = prompt.replace("<Picture 1>", f"<Picture {picture_no}>")
    if get_settings().render_mock:
        from app.services.mock_render import mock_outputs

        records = mock_outputs({"clip": "1"}, f"mv-{task_id[-8:]}-seg{seq:03d}")
        return records[0]["content"]

    seed = random.randint(0, 2**31 - 1)
    try:
        client, instance = comfyui_pool.acquire_client_by_load()
    except ComfyUIError as exc:
        raise ComfyUIError(
            "comfy_unreachable", f"MV 视频段生成取不到 ComfyUI 实例：{exc.message}"
        ) from exc

    try:
        template = mv_workflow.validate_segment_template(client)
        width, height = service.video_size(aspect_ratio)
        width, height = mv_workflow.fit_segment_size(client, width, height)
        names = [client.upload_image(path) for path in [keyframe, *reference_paths]]
        audio_name = client.upload_audio(audio_path) if audio_path else None
        logger.info("mv segment %s canvas %sx%s template %s", segment_id, width, height, template)
        if width * height > 1344 * 768:
            logger.warning(
                "mv segment %s 画布 %sx%s 超出 768p 训练分布（可能 OOM 或画质下降）",
                segment_id,
                width,
                height,
            )
        if task_type == "sing":
            logger.info(
                "MV 唱歌分段工作流 template=%s params=%s",
                template,
                mv_workflow.describe_segment_template(template),
            )
        wf, output_node, _prompt = mv_workflow.build_segment_workflow(
            prompt=prompt,
            seed=seed,
            target_frames=target_frames,
            keyframe_name=names[0],
            reference_names=names[1:],
            audio_name=audio_name,
            width=width,
            height=height,
            template=template,
        )
        prompt_id = client.submit_prompt(wf, client_id=f"director-lab:mv:{task_id}:{seq:03d}:video")
        _record_remote(task_id, segment_id, prompt_id, str(instance.get("base_url") or ""))
        _wait_done(
            client,
            prompt_id,
            lambda: _video_running(task_id, segment_id),
            timeout_seconds=get_settings().mv_segment_timeout_seconds,
            timeout_message=f"第 {seq} 段视频生成超时",
        )

        history = client.get_history(prompt_id)
        if history is None:
            raise ComfyUIError("output_missing", "视频段产物缺失（history 为空）")
        done, error = client.is_job_done(history)
        if not done:
            raise ComfyUIError("output_missing", "视频段任务未进入终态")
        if error:
            raise ComfyUIError("comfy_execution_error", error)
        items = client.extract_outputs(history).get(output_node) or []
        if not items:
            raise ComfyUIError("output_missing", f"视频输出节点 {output_node} 无产物")
        item = items[0]
        return client.download_file(
            item["filename"], item.get("subfolder", ""), item.get("type", "output")
        )
    except _Cancelled:
        raise
    except ComfyUIError:
        raise
    except Exception as exc:
        raise ComfyUIError("mv_processing_failed", f"{type(exc).__name__}: {exc}") from exc


def execute_subtask(task_id: str, segment_id: str) -> None:
    """worker 线程入口：为一个已认领的分段生成视频。"""
    db = SessionLocal()
    try:
        task = db.get(MvTask, task_id)
        seg = db.get(MvSegment, segment_id)
        if task is None or seg is None:
            return
        if task.status != "generating_segments" or seg.status != "generating_video":
            return
        theme = task.theme
        description = seg.description or ""
        seq = seg.seq
        duration_seconds = max(0.001, (int(seg.end_ms) - int(seg.start_ms)) / 1000.0)
        target_frames = seg.target_frames
        keyframe = seg.keyframe_path
        lyric_text = seg.lyric_text or ""
        has_vocal = True
        if task.task_type == "sing":
            from app.mv import singing as mv_singing_mod

            vocal_captions = mv_singing_mod.parse_lrc_captions(task.lyrics, int(task.audio_duration_ms or 0))
            if vocal_captions:
                has_vocal = any(
                    caption["start_ms"] < seg.end_ms and caption["end_ms"] > seg.start_ms
                    for caption in vocal_captions
                )
            else:
                has_vocal = bool(lyric_text)
        references = (
            [] if task.task_type in {"digital", "sing"}
            else [p for p in service.reference_paths(task) if Path(p).is_file()]
        )
        # 数字人口播与唱歌只使用人物照片作为 ref_image，不重复注入身份图。
        audio_path = (
            str(service.task_dir(task.id) / "audio" / f"slice_{seq:03d}.wav")
            if task.audio_ref_enabled else None
        )
        aspect_ratio = task.aspect_ratio
        task_type = task.task_type
        expression_style = task.expression_style
        appearance = task.appearance_prompt or ""
        is_last_segment = seq == task.segment_count
        character_names = [
            asset.name
            for asset in service.list_assets(db, task_id)
            if asset.asset_type == "character" and asset.image_path
        ][: mv_workflow.MAX_REFERENCE_IMAGES]
    finally:
        db.close()

    if not keyframe or not Path(keyframe).is_file():
        _fail_video(task_id, segment_id, "mv_keyframe_failed", f"第 {seq} 段关键帧缺失，无法生成视频")
        return
    if _disk_low():
        _fail_video(task_id, segment_id, "insufficient_storage", "磁盘剩余空间不足，已停止生成")
        return

    try:
        content = _generate_segment(
            task_id=task_id,
            segment_id=segment_id,
            seq=seq,
            theme=theme,
            description=description,
            keyframe=keyframe,
            reference_paths=references,
            target_frames=target_frames,
            character_names=character_names,
            audio_path=audio_path,
            aspect_ratio=aspect_ratio,
            task_type=task_type,
            expression_style=expression_style,
            is_last_segment=is_last_segment,
            lyric_text=lyric_text,
            appearance=appearance,
            has_vocal=has_vocal,
        )
    except _Cancelled:
        return
    except ComfyUIError as exc:
        _fail_video(task_id, segment_id, exc.code, f"第 {seq} 段视频生成失败：{exc.message}")
        return

    path = video_path(task_id, seq)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
    except OSError as exc:
        _fail_video(task_id, segment_id, "insufficient_storage", f"写入分段视频失败：{exc}")
        return
    if task_type == "sing":
        if not audio_path or not Path(audio_path).is_file():
            path.unlink(missing_ok=True)
            _fail_video(
                task_id, segment_id, "mv_processing_failed",
                f"第 {seq} 段原曲音频切片缺失，无法替换 H3 音轨",
            )
            return
        try:
            replaced = path.with_name(f"{path.stem}_orig_audio{path.suffix or '.mp4'}")
            mv_media.replace_video_audio(
                path, Path(audio_path), replaced, duration_seconds=duration_seconds
            )
            replaced.replace(path)
        except Exception as exc:  # noqa: BLE001 - 统一走分段失败态
            path.unlink(missing_ok=True)
            _fail_video(
                task_id, segment_id, "mv_processing_failed",
                f"第 {seq} 段替换原曲音轨失败：{exc}",
            )
            return

    db = SessionLocal()
    try:
        task = db.get(MvTask, task_id)
        seg = db.get(MvSegment, segment_id)
        if task is None or task.status != "generating_segments":
            return
        if seg is None or seg.status != "generating_video":
            return
        service.complete_segment_video(db, task, seg, path.as_posix())
    finally:
        db.close()
