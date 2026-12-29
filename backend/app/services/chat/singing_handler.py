'''数字人唱歌（sing → task_type="sing"）的对话处理器（Phase 4）。

流程（会话 workflow_state 的 sing 分区）：
    collect：音频来源（上传音频 > 本会话最近成功歌曲 > 点名历史歌曲）+ 1–2 参考图
             + 演唱风格/情绪/动作幅度（缺则用默认 pop/gentle/subtle）
    sing_params 卡（音频、参考图数量、风格、情绪、动作幅度、画幅）
        可以 -> 落盘音频与参考图 -> create_task_from_paths(task_type="sing", commit=False)
                 -> 统一任务 + 任务卡 -> 停在关键帧确认
    关键帧审核：sing_review 卡 -> keyframes/confirm（复用既有 service，不另造状态机）

约束：
- 复用现有 MV 任务主路径；不新建平行任务表/状态机；
- 处理器只产出 HandlerResult，不写助手消息、不提交事务（由 chat() 统一提交，P26）；
- sing 音频只能来自上传或音乐历史，绝不用 TTS；不宣称改原唱人声。
'''
from __future__ import annotations

import logging
import re
from datetime import datetime
from pathlib import Path

from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.services.chat import singing_adapter as sa
from app.services.chat.context import ChatContext, HandlerResult
from app.services.chat.domain_router import DOMAIN_SING

logger = logging.getLogger(__name__)

_STATE_VERSION = 2
STAGE_IDLE = "idle"
STAGE_COLLECT = "collect"
STAGE_PARAMS = "params"
STAGE_SUBMITTED = "submitted"

TARGET_PARAMS = "sing_params"
TARGET_REVIEW = "sing_review"
TYPE_PARAMS_REVIEW = "sing_params_review"
TYPE_KEYFRAMES_REVIEW = "sing_keyframes_review"

AUDIO_EXTS = {".mp3", ".wav", ".m4a", ".aac", ".flac", ".ogg"}
IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".gif"}

_STYLE_LABELS = {"pop": "流行", "folk": "民谣", "rock": "摇滚", "rnb": "R&B", "bel_canto": "美声"}
_MOOD_LABELS = {"gentle": "温柔", "happy": "欢快", "sad": "伤感", "passionate": "激情"}
_MOTION_LABELS = {"subtle": "小幅", "moderate": "适中", "large": "大幅"}


def get_sing_state(session) -> dict:
    raw = dict(getattr(session, "workflow_state", None) or {})
    if raw.get("v") == _STATE_VERSION:
        return dict(raw.get("sing") or {})
    return {}


def set_sing_state(db: Session, session, state: dict) -> None:
    raw = dict(getattr(session, "workflow_state", None) or {})
    if raw.get("v") != _STATE_VERSION:
        legacy = dict(raw)
        raw = {"v": _STATE_VERSION, "focus_domain": "drama", "drama": legacy,
               "music": {}, "mv": {}, "talking": {}, "sing": {}}
        raw.update(legacy)
    raw["sing"] = dict(state or {})
    session.workflow_state = raw
    session.updated_at = datetime.now()
    db.flush()


def _suffix(item: dict) -> str:
    return Path(str(item.get("id") or item.get("name") or "")).suffix.lower()


def _audio_attachments(attachments) -> list[dict]:
    return [a for a in (attachments or [])
            if str(a.get("mime") or "").startswith("audio/") or _suffix(a) in AUDIO_EXTS]


def _image_attachments(attachments) -> list[dict]:
    return [a for a in (attachments or [])
            if str(a.get("mime") or "").startswith("image/") or _suffix(a) in IMAGE_EXTS]


def _attachment_root(session_id: str) -> Path:
    return Path(get_settings().media_dir) / "agent_attachments" / session_id


def _attachment_path(session_id: str, ref_id: str) -> Path:
    return _attachment_root(session_id) / str(ref_id)


# --- 参数抽取 ---------------------------------------------------------------

def extract_style(text: str) -> str | None:
    t = text or ""
    if re.search(r"摇滚|rock", t, re.IGNORECASE):
        return "rock"
    if re.search(r"民谣|folk", t, re.IGNORECASE):
        return "folk"
    if re.search(r"r\s*&\s*b|rnb|节奏布鲁斯", t, re.IGNORECASE):
        return "rnb"
    if re.search(r"美声|bel_?canto|抒情", t, re.IGNORECASE):
        return "bel_canto"
    if re.search(r"流行|pop", t, re.IGNORECASE):
        return "pop"
    return None


def extract_mood(text: str) -> str | None:
    t = text or ""
    if re.search(r"欢快|开心|happy|活泼", t, re.IGNORECASE):
        return "happy"
    if re.search(r"伤感|悲伤|难过|sad", t, re.IGNORECASE):
        return "sad"
    if re.search(r"激情|passionate|热烈|高亢", t, re.IGNORECASE):
        return "passionate"
    if re.search(r"温柔|gentle", t, re.IGNORECASE):
        return "gentle"
    return None


def extract_motion(text: str) -> str | None:
    t = text or ""
    if re.search(r"大幅|动作大|幅度大|夸张|大一点|大一些|large", t, re.IGNORECASE):
        return "large"
    if re.search(r"适中|中等|幅度适中|自然|moderate", t, re.IGNORECASE):
        return "moderate"
    if re.search(r"小幅|轻微|幅度小|subtle|安静", t, re.IGNORECASE):
        return "subtle"
    return None


# --- 确认卡 -----------------------------------------------------------------

def _to_card(confirmation) -> dict:
    from app.services import review_confirmation as rc

    return rc.to_card(confirmation)


def create_sing_confirmation(db: Session, session_id: str, *, target_type, confirmation_type,
                             question, args, version: int = 1, round_no: int = 1):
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
    if audio.get("kind") == "music":
        audio_label = f"音乐历史《{audio.get('name') or '歌曲'}》"
    else:
        audio_label = "上传音频"
    refs = list(params.get("reference_ids") or [])
    style_key = str(params.get("singing_style") or "")
    mood_key = str(params.get("singing_mood") or "")
    motion_key = str(params.get("motion_level") or "")
    style = _STYLE_LABELS.get(style_key, style_key)
    mood = _MOOD_LABELS.get(mood_key, mood_key)
    motion = _MOTION_LABELS.get(motion_key, motion_key)
    return (
        f"音频 {audio_label}；参考图 {len(refs)} 张；"
        f"演唱风格 {style}；情绪 {mood}；动作幅度 {motion}；画幅 {params.get('aspect_ratio') or '16:9'}。"
    )


# --- 提交 -------------------------------------------------------------------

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


def submit_singing(db: Session, session, params: dict, base_payload: dict) -> tuple[str, dict]:
    from app.services import media_task_bridge as bridge
    from app.services import task_orchestrator as orch

    audio = dict(params.get("audio") or {})
    kind = str(audio.get("kind") or "upload")
    image_ids = list(params.get("reference_ids") or [])
    style = params.get("singing_style") or "pop"
    mood = params.get("singing_mood") or "gentle"
    motion = params.get("motion_level") or "subtle"

    audio_tmp = None
    ref_tmps: list = []
    task = None
    music_task_id = None
    music_title = None
    lyrics = str(params.get("lyrics") or "").strip() or None
    try:
        # 1) 音频
        if kind == "music":
            music_task_id = str(audio.get("music_task_id") or "")
            try:
                src_path, music_title = sa.resolve_music_audio_path(db, music_task_id)
            except sa.AdapterError as exc:
                return (f"所选音乐不可用：{exc.message}",
                        {**base_payload, "sing_stage": STAGE_PARAMS, "sing_error": exc.code})
            from app.models.music import MusicTask
            music = db.get(MusicTask, music_task_id)
            if not lyrics and music is not None:
                lyrics = (music.lyrics or "").strip() or None
            audio_tmp, _h, _s = _save_audio(src_path)
        else:
            src_path = Path(str(audio.get("path") or ""))
            if not src_path.is_file():
                set_sing_state(db, session, {"stage": STAGE_COLLECT, "params": params})
                return ("上传的音频已经不在了，请重新上传。",
                        {**base_payload, "sing_stage": STAGE_COLLECT, "sing_error": "audio_missing"})
            audio_tmp, _h, _s = _save_audio(src_path)

        # 2) 参考图（1–2 张）
        if not 1 <= len(image_ids) <= 2:
            set_sing_state(db, session, {"stage": STAGE_COLLECT, "params": params})
            return ("唱歌视频需要 1–2 张参考图（至少一张人物图）。",
                    {**base_payload, "sing_stage": STAGE_COLLECT, "sing_error": "reference_invalid"})
        for ref_id in image_ids:
            path = _attachment_path(session.id, ref_id)
            if path.is_file():
                ref_tmps.append(_save_reference(path))
        if not 1 <= len(ref_tmps) <= 2:
            set_sing_state(db, session, {"stage": STAGE_COLLECT, "params": params})
            return ("参考图缺失或无法读取，请重新上传 1–2 张。",
                    {**base_payload, "sing_stage": STAGE_COLLECT, "sing_error": "reference_missing"})
        from app.mv import references as mv_refs
        try:
            mv_refs.validate_manifest(
                mv_refs.build_manifest(None, [f"ref-{i}" for i in range(len(ref_tmps))]),
                task_type="sing",
            )
            sa.validate_singing_options(style, mood, motion)
        except Exception as exc:  # noqa: BLE001
            detail = getattr(exc, "detail", None)
            msg = getattr(exc, "message", None) or (detail.get("message") if isinstance(detail, dict) else str(exc))
            set_sing_state(db, session, {"stage": STAGE_PARAMS, "params": params})
            return (f"参数不合法：{msg}",
                    {**base_payload, "sing_stage": STAGE_PARAMS, "sing_error": "invalid_params"})

        # 3) 建任务（task_type=sing，commit=False）
        try:
            task = sa.submit_singing_task(
                db,
                audio_path=audio_tmp,
                audio_source="music" if kind == "music" else "upload",
                lyrics=lyrics,
                reference_tmp_paths=ref_tmps,
                singing_style=style,
                singing_mood=mood,
                motion_level=motion,
                aspect_ratio=params.get("aspect_ratio") or "16:9",
                keep_bgm=bool(params.get("keep_bgm")),
                music_task_id=music_task_id,
                music_title=music_title,
            )
        except sa.AdapterError as exc:
            set_sing_state(db, session, {"stage": STAGE_PARAMS, "params": params})
            return (f"唱歌视频提交失败：{exc.message}",
                    {**base_payload, "sing_stage": STAGE_PARAMS, "sing_error": exc.code})
    except Exception as exc:  # noqa: BLE001
        # 兜住落盘/探测阶段的 biz_error（参考图过小/格式、音频损坏等），
        # 否则会以 HTTP 422 冒到对话接口，用户只看到错误没有可操作的回复。
        detail = getattr(exc, "detail", None)
        msg = getattr(exc, "message", None) or (
            detail.get("message") if isinstance(detail, dict) else str(exc))
        code = detail.get("code") if isinstance(detail, dict) else None
        logger.info("唱歌提交前置校验未通过：%s", msg)
        set_sing_state(db, session, {"stage": STAGE_PARAMS, "params": params})
        return (f"素材或参数不合规：{msg}。请更换更清晰的参考图（短边≥256px）或重新上传音频后，再说『可以』。",
                {**base_payload, "sing_stage": STAGE_PARAMS, "sing_error": code or "invalid_material"})
    finally:
        for path in [audio_tmp, *(p for p, _ in ref_tmps)]:
            if path is None:
                continue
            try:
                Path(path).unlink(missing_ok=True)
            except OSError:
                pass

    unified = bridge.ensure_media_task(
        db, session_id=session.id, task_type="sing",
        title="生成数字人唱歌", ref_type="mv_task", ref_id=task.id,
        stage_key="sing_generate", stage_name="生成数字人唱歌",
    )
    set_sing_state(db, session, {
        "stage": STAGE_SUBMITTED, "mv_task_id": task.id,
        "task_id": unified.id if unified is not None else None,
    })
    task_card = orch.task_payload(db, unified) if unified is not None else None
    seg_count = int(getattr(task, "segment_count", 0) or 0)
    reply = (
        "已提交数字人唱歌视频生成（" + str(seg_count) + " 段）。"
        "我会先生成关键帧，出来后等你看一眼确认再继续生成视频；进度可在任务卡里查看。"
        "（参考音频只影响演唱表达，不会改动原唱人声。）"
    )
    return (reply, {
        **base_payload, "route_action": "singing_submitted", "sing_stage": STAGE_SUBMITTED,
        "mv_task_id": task.id, "task_card": task_card,
    })


# --- 审核推进（关键帧）------------------------------------------------------

def load_task(db: Session, task_id: str):
    from app.models.mv import MvTask

    if not task_id:
        return None
    return db.get(MvTask, task_id)


def advance_after_resolution(db, session, confirmation, action, comment, label, base_payload) -> tuple[str, dict]:
    from app.mv import service as mv_service

    target = (confirmation.target_type or "").strip()
    args = dict(confirmation.args or {})

    if target == TARGET_PARAMS:
        params = dict(args.get("params") or args)
        if action in ("approve", "overwrite"):
            return submit_singing(db, session, params, base_payload)
        if action == "cancel":
            set_sing_state(db, session, {"stage": STAGE_IDLE})
            return ("好的，已取消这次唱歌视频提交，没有生成任何内容。", {**base_payload, "sing_stage": STAGE_IDLE})
        return ("当前" + label + "继续保持待确认。告诉我需要改哪一项（音频、参考图、风格/情绪/动作幅度），我改后再确认。",
                {**base_payload, "sing_stage": STAGE_PARAMS})

    if target == TARGET_REVIEW:
        task_id = str(args.get("task_id") or confirmation.target_id or "")
        task = load_task(db, task_id)
        if task is None:
            set_sing_state(db, session, {"stage": STAGE_IDLE})
            return ("这个唱歌任务已经不存在了，请重新提交。", {**base_payload, "sing_stage": STAGE_IDLE})
        if action == "cancel":
            try:
                task, _ = mv_service.cancel_task(db, task.id)
            except Exception as exc:  # noqa: BLE001
                detail = getattr(exc, "detail", None)
                msg = detail.get("message") if isinstance(detail, dict) else str(exc)
                return ("取消失败：" + str(msg) + "。", {**base_payload, "sing_stage": STAGE_SUBMITTED, "mv_task_id": task.id})
            set_sing_state(db, session, {"stage": STAGE_IDLE})
            return ("已取消这个唱歌任务。", {**base_payload, "sing_stage": STAGE_IDLE, "mv_task_id": task.id})
        if action in ("approve", "overwrite"):
            try:
                if task.status == "awaiting_keyframe_confirmation":
                    task = mv_service.confirm_keyframes(db, task.id)
                    msg = "关键帧已确认，开始逐段生成视频。全部生成后我会把成片发到对话里。"
                else:
                    msg = ("当前任务状态为「" + mv_service.status_label(task.status) + "」，暂无需审核。")
            except Exception as exc:  # noqa: BLE001
                detail = getattr(exc, "detail", None)
                m = detail.get("message") if isinstance(detail, dict) else str(exc)
                return ("审核推进失败：" + str(m) + "。稍后重试。", {**base_payload, "sing_stage": STAGE_SUBMITTED, "mv_task_id": task.id})
            set_sing_state(db, session, {"stage": STAGE_SUBMITTED, "mv_task_id": task.id})
            return (msg, {**base_payload, "sing_stage": STAGE_SUBMITTED, "mv_task_id": task.id})
        # regenerate / revise / reject → 重生成关键帧
        try:
            task = mv_service.regenerate_keyframes(db, task.id)
        except Exception as exc:  # noqa: BLE001
            detail = getattr(exc, "detail", None)
            m = detail.get("message") if isinstance(detail, dict) else str(exc)
            return ("暂时不能重新生成关键帧：" + str(m) + "。", {**base_payload, "sing_stage": STAGE_SUBMITTED, "mv_task_id": task.id})
        set_sing_state(db, session, {"stage": STAGE_SUBMITTED, "mv_task_id": task.id})
        return ("已重新生成唱歌关键帧，生成好后会再发确认卡。", {**base_payload, "sing_stage": STAGE_SUBMITTED, "mv_task_id": task.id})

    set_sing_state(db, session, {"stage": STAGE_IDLE})
    return ("收到，" + label + "已按您的答复记录。", {**base_payload, "sing_stage": STAGE_IDLE})


# --- 对话处理器 -------------------------------------------------------------

class SingingChatHandler:
    '''数字人唱歌对话：音频（上传/音乐历史）+ 1–2 参考图 + 风格/情绪/动作 → 参数卡 → sing 任务 → 关键帧审核。'''

    name = "sing.chat"
    domain = DOMAIN_SING
    priority = 10

    def match(self, ctx: ChatContext) -> bool:
        return ctx.domain == DOMAIN_SING

    def handle(self, ctx: ChatContext) -> HandlerResult | None:
        from app.services import review_confirmation as rc

        settings = get_settings()
        if not bool(getattr(settings, "agent_singing_chat_enabled", False)):
            return HandlerResult(
                "数字人唱歌的对话功能还没开启（DLAB_AGENT_SINGING_CHAT_ENABLED 关闭）。",
                {"route_action": "singing_disabled", "domain": DOMAIN_SING},
            )

        state = get_sing_state(ctx.session)
        content = (ctx.content or "").strip()

        # 1) 有 sing 待确认卡
        pendings = rc.list_pending_all(ctx.db, ctx.session_id, domain="sing")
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
                    comment=parsed.get("revision_request"), user_response=content, matched_by="sing_chat",
                )
                return HandlerResult(resolved.reply, dict(resolved.payload or {}))
            return HandlerResult(
                "还有一张唱歌视频待确认卡在上面，请先回复它。要做新的，先说『取消当前的』。",
                {"route_action": "sing_pending_clarify", "confirmation": rc.to_card(target)},
            )

        # 2) 已有任务
        task = load_task(ctx.db, str(state.get("mv_task_id") or ""))
        if task is not None and task.status in (
            "queued", "generating_keyframes", "awaiting_keyframe_confirmation",
            "generating_segments", "concatenating",
        ):
            from app.mv import service as mv_service

            if task.status == "awaiting_keyframe_confirmation":
                confirmation = create_sing_confirmation(
                    ctx.db, ctx.session_id, target_type=TARGET_REVIEW,
                    confirmation_type=TYPE_KEYFRAMES_REVIEW,
                    question="唱歌关键帧已生成，确认后开始生成视频。回复『可以』继续；『重新生成』重做；『取消』终止。",
                    args={"task_id": task.id},
                    version=int(getattr(task, "keyframe_regenerate_count", 0) or 0) + 1,
                )
                return HandlerResult(
                    "唱歌关键帧已生成，请确认后继续。",
                    {"route_action": "sing_keyframes_review", "sing_stage": STAGE_SUBMITTED,
                     "mv_task_id": task.id, "confirmation": rc.to_card(confirmation)},
                )
            return HandlerResult(
                "当前唱歌任务还在进行：" + mv_service.status_label(task.status) + "。完成后会把成片发到对话里。",
                {"route_action": "sing_progress", "sing_stage": STAGE_SUBMITTED, "mv_task_id": task.id},
            )
        if task is not None and task.status in ("succeeded", "failed"):
            set_sing_state(ctx.db, ctx.session, {"stage": STAGE_IDLE})
            state = get_sing_state(ctx.session)

        # 3) 收集
        collect = dict(state.get("collect") or {})
        audios = _audio_attachments(ctx.attachments)
        images = _image_attachments(ctx.attachments)
        if images:
            collect["reference_ids"] = [str(a.get("id") or "") for a in images][:2]
        # 音频来源
        audio = dict(collect.get("audio") or {})
        if audios:
            audio = {"kind": "upload", "path": str(_attachment_path(ctx.session_id, str(audios[0].get("id") or ""))),
                     "name": audios[0].get("name")}
        # 音乐历史：本会话最近成功歌曲 / 点名历史歌曲
        if not audio:
            music = _recent_or_named_music(ctx, content)
            if music is not None:
                audio = {"kind": "music", "music_task_id": music.id, "name": music.title or "历史歌曲"}
        if audio:
            collect["audio"] = audio
        style = extract_style(content)
        if style:
            collect["singing_style"] = style
        mood = extract_mood(content)
        if mood:
            collect["singing_mood"] = mood
        motion = extract_motion(content)
        if motion:
            collect["motion_level"] = motion

        set_sing_state(ctx.db, ctx.session, {"stage": STAGE_COLLECT, "collect": collect})

        if not audio:
            return HandlerResult(
                "做数字人唱歌视频需要一段音频：可以直接上传（mp3/wav/m4a 等），"
                "也可以先让我生成一首歌、或用一首历史歌曲。",
                {"route_action": "sing_need_audio", "domain": DOMAIN_SING, "sing_stage": STAGE_COLLECT},
            )
        if not collect.get("reference_ids"):
            return HandlerResult(
                "还需要人物形象参考图：请上传 1–2 张（至少一张人物图；可以是一张场景人物融合图，或场景图+角色图）。",
                {"route_action": "sing_need_reference", "domain": DOMAIN_SING, "sing_stage": STAGE_COLLECT},
            )

        params = {
            "audio": audio,
            "reference_ids": list(collect.get("reference_ids") or [])[:2],
            "singing_style": collect.get("singing_style") or "pop",
            "singing_mood": collect.get("singing_mood") or "gentle",
            "motion_level": collect.get("motion_level") or "subtle",
            "aspect_ratio": collect.get("aspect_ratio") or "16:9",
            "keep_bgm": bool(collect.get("keep_bgm")),
            "lyrics": collect.get("lyrics"),
        }
        summary = params_summary(params)
        question = "确认按以下参数生成数字人唱歌视频吗？" + summary + " 回复『可以』我就开始生成；要改直接说改哪里。"
        confirmation = create_sing_confirmation(
            ctx.db, ctx.session_id, target_type=TARGET_PARAMS,
            confirmation_type=TYPE_PARAMS_REVIEW, question=question, args={"params": params},
        )
        set_sing_state(ctx.db, ctx.session, {"stage": STAGE_PARAMS, "params": params})
        return HandlerResult(question, {
            "route_action": "sing_params_review", "sing_stage": STAGE_PARAMS,
            "sing_params": params, "confirmation": rc.to_card(confirmation),
        })


def _recent_or_named_music(ctx: ChatContext, content: str):
    """本会话最近成功的歌 > 点名历史歌曲；找不到返回 None。"""
    from app.models.music import MusicTask
    from app.music import service as music_service
    from app.services.chat.music_handler import get_music_state

    try:
        state = get_music_state(ctx.session)
        task_id = str(state.get("music_task_id") or "")
        if task_id:
            task = ctx.db.get(MusicTask, task_id)
            if task is not None and task.status == "succeeded" and task.audio_path:
                return task
    except Exception:
        logger.debug("读取会话音乐状态失败", exc_info=True)
    body = content or ""
    try:
        for task in music_service.list_tasks(ctx.db):
            title = (task.title or "").strip()
            if len(title) >= 2 and title in body and task.status == "succeeded" and task.audio_path:
                return task
    except Exception:
        logger.debug("按标题匹配历史歌曲失败", exc_info=True)
    return None


__all__ = [
    "TARGET_PARAMS",
    "TARGET_REVIEW",
    "SingingChatHandler",
    "advance_after_resolution",
    "create_sing_confirmation",
    "get_sing_state",
    "set_sing_state",
    "submit_singing",
]
