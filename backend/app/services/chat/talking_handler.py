'''数字人口播（talking → task_type="digital"）的对话处理器（Phase 3）。

流程（会话 workflow_state 的 talking 分区）：
    collect：音频来源 + 文案 script + 音色 + 数字人档案/参考图 + 画幅 + 审核模式
    talking_params 卡（音频来源、文案、音色、档案/参考图、画幅、审核模式）
        可以 -> 生成/确认音频 -> create_task_from_paths(task_type="digital", commit=False)
                 -> 统一任务 + 任务卡 -> 停在母版/关键帧确认
    母版审核 / 关键帧审核：talking_review 卡
        可以 -> confirm_master / confirm_keyframes（复用既有 service，不另造状态机）

约束：
- 只复用现有 TTS 与数字人任务服务；不新建平行任务表/状态机；
- 处理器只产出 HandlerResult，不写助手消息、不提交事务（由 chat() 统一提交，P26）；
- 音频来源 source=tts 时先真实合成 TTS 音频再建任务；source=upload 直接用上传音频，不额外 TTS。
'''
from __future__ import annotations

import logging
import re
from datetime import datetime
from pathlib import Path

from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.services.chat import talking_adapter as ta
from app.services.chat.context import ChatContext, HandlerResult
from app.services.chat.domain_router import DOMAIN_TALKING

logger = logging.getLogger(__name__)

_STATE_VERSION = 2
STAGE_IDLE = "idle"
STAGE_COLLECT = "collect"
STAGE_PARAMS = "params"
STAGE_SUBMITTED = "submitted"

TARGET_PARAMS = "talking_params"
TARGET_REVIEW = "talking_review"
TYPE_PARAMS_REVIEW = "talking_params_review"
TYPE_MASTER_REVIEW = "talking_master_review"

AUDIO_EXTS = {".mp3", ".wav", ".m4a", ".aac", ".flac", ".ogg"}
IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".gif"}

ACTIVE_TASK_STATUSES = (
    "queued",
    "generating_keyframes",
    "awaiting_master_confirmation",
    "awaiting_keyframe_confirmation",
    "generating_segments",
    "concatenating",
)


# --- 会话状态（talking 分区）------------------------------------------------

def get_talking_state(session) -> dict:
    raw = dict(getattr(session, "workflow_state", None) or {})
    if raw.get("v") == _STATE_VERSION:
        return dict(raw.get("talking") or {})
    return {}


def set_talking_state(db: Session, session, state: dict) -> None:
    raw = dict(getattr(session, "workflow_state", None) or {})
    if raw.get("v") != _STATE_VERSION:
        legacy = dict(raw)
        raw = {"v": _STATE_VERSION, "focus_domain": "drama", "drama": legacy,
               "music": {}, "mv": {}, "talking": {}, "sing": {}}
        raw.update(legacy)
    raw["talking"] = dict(state or {})
    session.workflow_state = raw
    session.updated_at = datetime.now()
    db.flush()


# --- 输入识别 ---------------------------------------------------------------

def _suffix(item: dict) -> str:
    name = str(item.get("id") or item.get("name") or "")
    return Path(name).suffix.lower()


def _audio_attachments(attachments) -> list[dict]:
    return [
        a for a in (attachments or [])
        if str(a.get("mime") or "").startswith("audio/") or _suffix(a) in AUDIO_EXTS
    ]


def _image_attachments(attachments) -> list[dict]:
    return [
        a for a in (attachments or [])
        if str(a.get("mime") or "").startswith("image/") or _suffix(a) in IMAGE_EXTS
    ]


def _attachment_root(session_id: str) -> Path:
    return Path(get_settings().media_dir) / "agent_attachments" / session_id


def _attachment_path(session_id: str, ref_id: str) -> Path:
    return _attachment_root(session_id) / str(ref_id)


_SCRIPT_MARKERS = ("文案：", "文案:", "文案是", "文案为", "口播稿：", "口播稿:",
                   "文稿：", "文稿:", "内容是", "内容为", "念：")


def extract_script(text: str) -> str:
    '''从用户原话提取口播文案：优先『文案：』等标记之后的内容，否则去指令词后的剩余。'''
    raw = (text or "").strip()
    if not raw:
        return ""
    for marker in _SCRIPT_MARKERS:
        idx = raw.find(marker)
        if idx >= 0:
            body = raw[idx + len(marker):].strip(" ：:，,")
            if body:
                return body[:5000]
    cleaned = raw
    for noise in (
        "帮我", "请", "麻烦", "生成", "做", "制作", "一个", "一段", "数字人", "口播",
        "视频", "念稿", "播报", "念", "读", "一下", "吧", "呀", "。", "！", "!",
        "用", "的", "给", "让", "角色", "写",
    ):
        cleaned = cleaned.replace(noise, " ")
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" ，,。；;、:：")
    return cleaned[:5000]


_SOURCE_UPLOAD_RE = re.compile(r"上传(?:的|这段|了)?(?:录[音音]|音频|声音|原声)|按(?:这段|原声|录音)|用(?:这段|上传的)?(?:录[音音]|音频|原声)")
_SOURCE_TTS_RE = re.compile(r"tts|TTS|合成音|用文字生成|文字转语音|由(?:文字|文案)生成音")


def extract_source(text: str, has_audio: bool) -> str | None:
    '''判定音频来源：显式『上传/原声/按录音』→ upload；显式『TTS/合成』→ tts；
    否则有音频附件倾向 upload、无则倾向 tts；仍无法判定返回 None。'''
    raw = text or ""
    if _SOURCE_UPLOAD_RE.search(raw):
        return "upload"
    if _SOURCE_TTS_RE.search(raw):
        return "tts"
    if has_audio:
        return "upload"
    return "tts"


# --- 确认卡 -----------------------------------------------------------------

def _to_card(confirmation) -> dict:
    from app.services import review_confirmation as rc

    return rc.to_card(confirmation)


def create_talking_confirmation(
    db: Session,
    session_id: str,
    *,
    target_type: str,
    confirmation_type: str,
    question: str,
    args: dict,
    version: int = 1,
    round_no: int = 1,
):
    from app.models import AgentConfirmation
    from app.models.ids import agent_confirmation_id
    from app.services import review_confirmation as rc

    key = rc.build_idempotency_key(
        session_id=session_id, project_id=None, target_type=target_type,
        target_version=version, round_no=round_no, confirmation_type=confirmation_type,
    )
    existing = (
        db.query(AgentConfirmation)
        .filter(AgentConfirmation.idempotency_key == key,
                AgentConfirmation.status == rc.STATUS_PENDING)
        .first()
    )
    if existing is not None:
        return existing
    confirmation = AgentConfirmation(
        id=agent_confirmation_id(), kind=rc.KIND_ARTIFACT_REVIEW, task_id=None,
        tool_name="", args=args, status=rc.STATUS_PENDING, session_id=session_id,
        project_id=None, target_type=target_type,
        target_id=str(args.get("task_id") or ""), target_version=version,
        round=round_no, confirmation_type=confirmation_type, question=question,
        allowed_responses=rc.EXTENDED_ALLOWED_RESPONSES, idempotency_key=key,
    )
    db.add(confirmation)
    db.flush()
    return confirmation


def params_summary(params: dict) -> str:
    audio = dict(params.get("audio") or {})
    source = audio.get("source") or "tts"
    source_label = "上传音频" if source == "upload" else "TTS 合成"
    script = str(params.get("script") or "").strip()
    script_text = f"共 {len(script)} 字" if script else "（未填）"
    voice = str(params.get("voice_name") or params.get("voice_library_id") or "（默认/档案音色）")
    avatar = str(params.get("avatar_name") or "（不用档案，按参考图）")
    aspect = params.get("aspect_ratio") or "9:16"
    review = "手动审核" if (params.get("review_mode") or "manual") == "manual" else "自动继续"
    return (
        "音频来源 " + source_label + "；文案 " + script_text + "；音色 " + voice
        + "；数字人 " + avatar + "；画幅 " + str(aspect) + "；审核 " + review + "。"
    )


# --- 提交生成 ---------------------------------------------------------------

class _UploadShim:
    def __init__(self, path: Path):
        self.filename = path.name
        self.file = path.open("rb")

    def close(self) -> None:
        try:
            self.file.close()
        except Exception:
            logger.debug("关闭上传临时文件失败", exc_info=True)


def _save_reference(path: Path):
    from app.mv import media as mv_media

    shim = _UploadShim(path)
    try:
        return mv_media.save_reference_upload(shim)
    finally:
        shim.close()


def _save_audio(path: Path):
    from app.mv import media as mv_media

    shim = _UploadShim(path)
    try:
        return mv_media.save_audio_upload(shim)
    finally:
        shim.close()


def submit_talking(db: Session, session, params: dict, base_payload: dict) -> tuple[str, dict]:
    '''提交口播视频：先确定音频（TTS 合成或上传），再建 digital 任务。'''
    from app.services import media_task_bridge as bridge
    from app.services import task_orchestrator as orch

    audio = dict(params.get("audio") or {})
    source = str(audio.get("source") or "tts")
    script = str(params.get("script") or "").strip()

    audio_tmp = None
    ref_tmps: list = []
    task = None
    try:
        # 1) 音频：TTS 合成 或 上传文件
        if source == "tts":
            if not script:
                set_talking_state(db, session, {"stage": STAGE_COLLECT, "params": params})
                return ("口播需要文案。请把要念的稿子发给我（或说『帮我写一段』）。",
                        {**base_payload, "talking_stage": STAGE_COLLECT, "talking_error": "script_missing"})
            try:
                result = ta.synthesize_tts_audio(
                    db, text=script,
                    voice_library_id=params.get("voice_library_id"),
                    speaker=params.get("speaker"),
                    emotion=params.get("emotion") or "neutral",
                    speed=float(params.get("speed") or 1.0),
                )
            except ta.AdapterError as exc:
                set_talking_state(db, session, {"stage": STAGE_PARAMS, "params": params})
                return (f"口播音频生成失败：{exc.message}", {
                    **base_payload, "talking_stage": STAGE_PARAMS,
                    "talking_error": exc.code,
                })
            tts_path = Path(get_settings().media_dir) / "uploads" / f"{result['audio_id']}.wav"
            # 直接引用已落盘的 wav
            from app.mv import media as mv_media
            tts_path = mv_media.uploads_dir() / f"{result['audio_id']}.wav"
            if not tts_path.is_file():
                return ("口播音频产物丢失，请重试。",
                        {**base_payload, "talking_stage": STAGE_PARAMS, "talking_error": "audio_missing"})
            audio_tmp, _h, _s = _save_audio(tts_path)
        else:
            src_path = Path(str(audio.get("path") or ""))
            if not src_path.is_file():
                set_talking_state(db, session, {"stage": STAGE_COLLECT, "params": params})
                return ("这段上传音频已经不在了，请重新上传。",
                        {**base_payload, "talking_stage": STAGE_COLLECT, "talking_error": "audio_missing"})
            audio_tmp, _h, _s = _save_audio(src_path)

        # 2) 参考素材：数字人档案 或 上传参考图
        avatar_profile_id = str(params.get("avatar_profile_id") or "").strip()
        appearance_prompt = ""
        ref_tmps = []
        if avatar_profile_id:
            try:
                specs = ta.resolve_avatar_reference_specs(avatar_profile_id, db)
            except ta.AdapterError as exc:
                return (f"数字人档案不可用：{exc.message}", {
                    **base_payload, "talking_stage": STAGE_PARAMS, "talking_error": exc.code})
            from app.mv import media as mv_media
            for _role, path in specs:
                ref_tmps.append(mv_media.save_reference_file(path))
            # 档案视觉提示作为 appearance
            from app.models import DigitalAvatarProfile
            avatar_row = db.get(DigitalAvatarProfile, avatar_profile_id)
            appearance_prompt = ((avatar_row.visual_prompt or "").strip()[:2000]
                                 if avatar_row is not None else "")
            from app.mv import references as mv_refs
            role_list = [role for role, _p in specs]
            placeholder = mv_refs.build_manifest(role_list, [f"ref-{i}" for i in range(len(role_list))])
            try:
                mv_refs.validate_manifest(placeholder, task_type="digital")
            except Exception as exc:  # noqa: BLE001
                detail = getattr(exc, "detail", None)
                msg = detail.get("message") if isinstance(detail, dict) else str(exc)
                return (f"数字人档案参考组合不合法：{msg}", {
                    **base_payload, "talking_stage": STAGE_PARAMS, "talking_error": "avatar_reference_invalid"})
        else:
            image_ids = list(params.get("reference_ids") or [])
            if not image_ids:
                set_talking_state(db, session, {"stage": STAGE_COLLECT, "params": params})
                return ("做口播需要人物形象：请选一个数字人档案，或上传 1–3 张参考图（至少一张人物图）。",
                        {**base_payload, "talking_stage": STAGE_COLLECT, "talking_error": "reference_missing"})
            for ref_id in image_ids:
                path = _attachment_path(session.id, ref_id)
                if not path.is_file():
                    continue
                ref_tmps.append(_save_reference(path))
            from app.mv import references as mv_refs
            placeholder = mv_refs.build_manifest(None, [f"ref-{i}" for i in range(len(ref_tmps))])
            try:
                mv_refs.validate_manifest(placeholder, task_type="digital")
            except Exception as exc:  # noqa: BLE001
                detail = getattr(exc, "detail", None)
                msg = detail.get("message") if isinstance(detail, dict) else str(exc)
                return (f"参考图组合不合法：{msg}", {
                    **base_payload, "talking_stage": STAGE_PARAMS, "talking_error": "reference_invalid"})

        # 3) 建任务（task_type=digital，commit=False）
        try:
            task = ta.submit_digital_task(
                db,
                audio_path=audio_tmp,
                audio_source="tts" if source == "tts" else "upload",
                script=script,
                reference_tmp_paths=ref_tmps,
                aspect_ratio=params.get("aspect_ratio") or "9:16",
                review_mode=params.get("review_mode") or "manual",
                expression_style=params.get("expression_style") or "natural",
                appearance_prompt=appearance_prompt,
            )
        except ta.AdapterError as exc:
            set_talking_state(db, session, {"stage": STAGE_PARAMS, "params": params})
            return (f"口播任务提交失败：{exc.message}", {
                **base_payload, "talking_stage": STAGE_PARAMS, "talking_error": exc.code})
    except Exception as exc:  # noqa: BLE001
        # 兜住落盘/探测阶段的 biz_error（参考图过小/格式、音频损坏等），
        # 否则会以 HTTP 422 冒到对话接口。
        detail = getattr(exc, "detail", None)
        msg = getattr(exc, "message", None) or (
            detail.get("message") if isinstance(detail, dict) else str(exc))
        code = detail.get("code") if isinstance(detail, dict) else None
        logger.info("口播提交前置校验未通过：%s", msg)
        set_talking_state(db, session, {"stage": STAGE_PARAMS, "params": params})
        return (f"素材或参数不合规：{msg}。请更换更清晰的参考图（短边≥256px）或重新上传音频后重试。",
                {**base_payload, "talking_stage": STAGE_PARAMS, "talking_error": code or "invalid_material"})
    finally:
        for path in [audio_tmp, *(p for p, _ in ref_tmps)]:
            if path is None:
                continue
            try:
                Path(path).unlink(missing_ok=True)
            except OSError:
                pass

    unified = bridge.ensure_media_task(
        db, session_id=session.id, task_type="digital",
        title="生成数字人口播", ref_type="mv_task", ref_id=task.id,
        stage_key="digital_generate", stage_name="生成数字人口播",
    )
    set_talking_state(db, session, {
        "stage": STAGE_SUBMITTED, "mv_task_id": task.id,
        "task_id": unified.id if unified is not None else None,
    })
    task_card = orch.task_payload(db, unified) if unified is not None else None
    seg_count = int(getattr(task, "segment_count", 0) or 0)
    reply = (
        "已提交数字人口播生成（" + str(seg_count) + " 段）。"
        "我会先生成口播母版，出来后等你看一眼再继续生成视频；进度可在任务卡里查看。"
    )
    return (reply, {
        **base_payload, "route_action": "talking_submitted", "talking_stage": STAGE_SUBMITTED,
        "mv_task_id": task.id, "task_card": task_card,
    })


# --- 审核推进（母版 / 关键帧）----------------------------------------------

def load_task(db: Session, task_id: str):
    from app.models.mv import MvTask

    if not task_id:
        return None
    return db.get(MvTask, task_id)


def advance_after_resolution(db, session, confirmation, action, comment, label, base_payload) -> tuple[str, dict]:
    '''talking 确认卡裁决后的确定性推进（按钮与文字路径共用）。'''
    from app.mv import service as mv_service

    target = (confirmation.target_type or "").strip()
    args = dict(confirmation.args or {})

    if target == TARGET_PARAMS:
        params = dict(args.get("params") or args)
        if action in ("approve", "overwrite"):
            return submit_talking(db, session, params, base_payload)
        if action == "cancel":
            set_talking_state(db, session, {"stage": STAGE_IDLE})
            return ("好的，已取消这次口播提交，没有生成任何内容。", {**base_payload, "talking_stage": STAGE_IDLE})
        return ("当前" + label + "继续保持待确认。告诉我需要改哪一项（文案、音色、数字人档案或参考图），我改后再确认。",
                {**base_payload, "talking_stage": STAGE_PARAMS})

    if target == TARGET_REVIEW:
        task_id = str(args.get("task_id") or confirmation.target_id or "")
        task = load_task(db, task_id)
        if task is None:
            set_talking_state(db, session, {"stage": STAGE_IDLE})
            return ("这个口播任务已经不存在了，请重新提交。", {**base_payload, "talking_stage": STAGE_IDLE})
        if action == "cancel":
            try:
                task, _ = mv_service.cancel_task(db, task.id)
            except Exception as exc:  # noqa: BLE001
                detail = getattr(exc, "detail", None)
                msg = detail.get("message") if isinstance(detail, dict) else str(exc)
                return ("取消失败：" + str(msg) + "。", {**base_payload, "talking_stage": STAGE_SUBMITTED, "mv_task_id": task.id})
            set_talking_state(db, session, {"stage": STAGE_IDLE})
            return ("已取消这个口播任务。", {**base_payload, "talking_stage": STAGE_IDLE, "mv_task_id": task.id})
        if action in ("approve", "overwrite"):
            try:
                if task.status == "awaiting_master_confirmation":
                    task = mv_service.confirm_master(db, task.id)
                    msg = "母版已确认，开始逐段生成视频。全部生成后我会把成片发到对话里。"
                elif task.status == "awaiting_keyframe_confirmation":
                    task = mv_service.confirm_keyframes(db, task.id)
                    msg = "关键帧已确认，开始逐段生成视频。"
                else:
                    msg = ("当前任务状态为「" + mv_service.status_label(task.status) + "」，暂无需审核。")
            except Exception as exc:  # noqa: BLE001
                detail = getattr(exc, "detail", None)
                m = detail.get("message") if isinstance(detail, dict) else str(exc)
                return ("审核推进失败：" + str(m) + "。稍后重试。", {**base_payload, "talking_stage": STAGE_SUBMITTED, "mv_task_id": task.id})
            set_talking_state(db, session, {"stage": STAGE_SUBMITTED, "mv_task_id": task.id})
            return (msg, {**base_payload, "talking_stage": STAGE_SUBMITTED, "mv_task_id": task.id})
        # regenerate / revise / reject → 重生成母版
        try:
            task = mv_service.regenerate_master(db, task.id)
        except Exception as exc:  # noqa: BLE001
            detail = getattr(exc, "detail", None)
            m = detail.get("message") if isinstance(detail, dict) else str(exc)
            return ("暂时不能重新生成母版：" + str(m) + "。", {**base_payload, "talking_stage": STAGE_SUBMITTED, "mv_task_id": task.id})
        set_talking_state(db, session, {"stage": STAGE_SUBMITTED, "mv_task_id": task.id})
        return ("已重新生成口播母版，生成好后会再发确认卡。", {**base_payload, "talking_stage": STAGE_SUBMITTED, "mv_task_id": task.id})

    set_talking_state(db, session, {"stage": STAGE_IDLE})
    return ("收到，" + label + "已按您的答复记录。", {**base_payload, "talking_stage": STAGE_IDLE})


# --- 对话处理器 -------------------------------------------------------------

class TalkingChatHandler:
    '''数字人口播对话：文案/音频来源/音色/档案或参考图 → 参数卡 → digital 任务 → 母版审核。'''

    name = "talking.chat"
    domain = DOMAIN_TALKING
    priority = 10

    def match(self, ctx: ChatContext) -> bool:
        return ctx.domain == DOMAIN_TALKING

    def handle(self, ctx: ChatContext) -> HandlerResult | None:
        from app.services import review_confirmation as rc

        settings = get_settings()
        if not bool(getattr(settings, "agent_talking_chat_enabled", False)):
            return HandlerResult(
                "数字人口播的对话功能还没开启（DLAB_AGENT_TALKING_CHAT_ENABLED 关闭）。"
                "现阶段可以先去「数字人」页面单独使用，或请管理员打开这个开关。",
                {"route_action": "talking_disabled", "domain": DOMAIN_TALKING},
            )

        state = get_talking_state(ctx.session)
        content = (ctx.content or "").strip()

        # 1) 有 talking 待确认卡：本条优先按对该卡的答复解释
        pendings = rc.list_pending_all(ctx.db, ctx.session_id, domain="talking")
        if pendings:
            target = pendings[-1]
            from app.services.chat.pending_resolver import pending_resolver, strip_target_reference

            parsed = rc.parse_confirmation_response(strip_target_reference(content, target))
            resolution = parsed.get("resolution") or "unclear"
            if resolution == "unclear" and rc.CANCEL_RE.search(content) and "改" not in content:
                resolution = "cancel"
            if resolution != "unclear":
                resolved = pending_resolver.apply(
                    ctx.db, ctx.session, target, action=resolution,
                    comment=parsed.get("revision_request"), user_response=content, matched_by="talking_chat",
                )
                return HandlerResult(resolved.reply, dict(resolved.payload or {}))
            return HandlerResult(
                "还有一张数字人口播待确认卡在上面，请先回复它。要做新的口播，先说『取消当前的』。",
                {"route_action": "talking_pending_clarify", "confirmation": rc.to_card(target)},
            )

        # 2) 已有任务：按任务实际状态推进或报告
        task = load_task(ctx.db, str(state.get("mv_task_id") or ""))
        if task is not None and task.status in ACTIVE_TASK_STATUSES:
            from app.mv import service as mv_service

            if task.status in ("awaiting_master_confirmation", "awaiting_keyframe_confirmation"):
                confirmation = create_talking_confirmation(
                    ctx.db, ctx.session_id, target_type=TARGET_REVIEW,
                    confirmation_type=TYPE_MASTER_REVIEW,
                    question="口播母版已生成，确认后开始生成视频。回复『可以』继续；『重新生成』重做；『取消』终止。",
                    args={"task_id": task.id}, version=int(getattr(task, "keyframe_regenerate_count", 0) or 0) + 1,
                )
                return HandlerResult(
                    "口播母版已生成，请确认后继续。",
                    {"route_action": "talking_master_review", "talking_stage": STAGE_SUBMITTED,
                     "mv_task_id": task.id, "confirmation": rc.to_card(confirmation)},
                )
            return HandlerResult(
                "当前口播任务还在进行：" + mv_service.status_label(task.status) + "。完成后会把成片发到对话里。",
                {"route_action": "talking_progress", "talking_stage": STAGE_SUBMITTED, "mv_task_id": task.id},
            )
        if task is not None and task.status in ("succeeded", "failed"):
            set_talking_state(ctx.db, ctx.session, {"stage": STAGE_IDLE})
            state = get_talking_state(ctx.session)

        # 3) 收集：文案 + 音频来源 + 音色 + 档案/参考图 + 画幅 + 审核模式
        collect = dict(state.get("collect") or {})
        audios = _audio_attachments(ctx.attachments)
        images = _image_attachments(ctx.attachments)
        if images:
            collect["reference_ids"] = [str(a.get("id") or "") for a in images][:3]
        if audios:
            up = audios[0]
            collect["audio_path"] = str(_attachment_path(ctx.session_id, str(up.get("id") or "")))
        script = extract_script(content)
        if script:
            collect["script"] = script
        source = extract_source(content, has_audio=bool(audios or collect.get("audio_path")))
        if source:
            collect["source"] = source

        # 数字人档案：文本点名 或 会话唯一档案
        avatar_profile_id = collect.get("avatar_profile_id")
        try:
            avatars = ta.list_avatar_profiles(ctx.db).get("items") or []
        except Exception:  # noqa: BLE001
            avatars = []
        named_avatar = None
        for a in avatars:
            name = str(a.get("name") or "")
            if name and len(name) >= 2 and name in content:
                named_avatar = a
                break
        if named_avatar is not None:
            avatar_profile_id = named_avatar["id"]
            collect["avatar_name"] = named_avatar.get("name")
            collect["avatar_profile_id"] = avatar_profile_id

        if not avatar_profile_id and not collect.get("reference_ids") and len(avatars) == 1:
            a = avatars[0]
            avatar_profile_id = a["id"]
            collect["avatar_profile_id"] = avatar_profile_id
            collect["avatar_name"] = a.get("name")

        # 音色：档案默认音色 优先
        voice_library_id = collect.get("voice_library_id")
        if avatar_profile_id and not voice_library_id:
            for a in avatars:
                if a.get("id") == avatar_profile_id and a.get("voice_library_id"):
                    voice_library_id = a["voice_library_id"]
                    collect["voice_library_id"] = voice_library_id
                    collect["voice_name"] = a.get("name")

        set_talking_state(ctx.db, ctx.session, {"stage": STAGE_COLLECT, "collect": collect})

        # 缺文案（tts）或 缺形象 → 追问
        eff_source = collect.get("source") or "tts"
        if eff_source == "tts" and not str(collect.get("script") or "").strip():
            return HandlerResult(
                "做数字人口播需要一段文案。请把要念的稿子发给我（用‘文案：…’），"
                "或告诉我要用上传的录音原声。",
                {"route_action": "talking_need_script", "domain": DOMAIN_TALKING,
                 "talking_stage": STAGE_COLLECT},
            )
        if not avatar_profile_id and not collect.get("reference_ids"):
            names = "、".join(a.get("name") or "" for a in avatars[:6]) or "暂无"
            return HandlerResult(
                "请告诉我用哪个数字人形象：可选数字人档案（" + names + "），或直接上传 1–3 张参考图"
                "（至少一张人物图）。",
                {"route_action": "talking_need_avatar", "domain": DOMAIN_TALKING,
                 "talking_stage": STAGE_COLLECT, "avatars": avatars},
            )
        if eff_source == "upload" and not collect.get("audio_path"):
            return HandlerResult(
                "请上传用于口播的音频，或改用 TTS（发我文案由我合成）。",
                {"route_action": "talking_need_audio", "domain": DOMAIN_TALKING,
                 "talking_stage": STAGE_COLLECT},
            )

        params = {
            "script": str(collect.get("script") or ""),
            "audio": {"source": eff_source, "path": collect.get("audio_path")},
            "voice_library_id": collect.get("voice_library_id"),
            "voice_name": collect.get("voice_name"),
            "avatar_profile_id": avatar_profile_id,
            "avatar_name": collect.get("avatar_name"),
            "reference_ids": list(collect.get("reference_ids") or []),
            "aspect_ratio": collect.get("aspect_ratio") or "9:16",
            "review_mode": collect.get("review_mode") or "manual",
            "expression_style": collect.get("expression_style") or "natural",
        }
        summary = params_summary(params)
        question = "确认按以下参数生成数字人口播吗？" + summary + " 回复『可以』我就开始生成；要改直接说改哪里。"
        confirmation = create_talking_confirmation(
            ctx.db, ctx.session_id, target_type=TARGET_PARAMS,
            confirmation_type=TYPE_PARAMS_REVIEW, question=question, args={"params": params},
        )
        set_talking_state(ctx.db, ctx.session, {"stage": STAGE_PARAMS, "params": params})
        return HandlerResult(question, {
            "route_action": "talking_params_review", "talking_stage": STAGE_PARAMS,
            "talking_params": params, "confirmation": rc.to_card(confirmation),
        })


__all__ = [
    "TARGET_PARAMS",
    "TARGET_REVIEW",
    "TalkingChatHandler",
    "advance_after_resolution",
    "create_talking_confirmation",
    "get_talking_state",
    "set_talking_state",
    "submit_talking",
]
