"""音色领域的对话处理器（Phase A：音色克隆 / 自定义音色接入导演台）。

确定性状态机：只识别「查音色 / 克隆音色 / 绑定系统音色」三类指令，不调用 LLM。
风险分级（计划 Q1）：音色属于角色维度的公共资产配置，对话指令即构成授权，
request 留痕后立即 approve + run（与公共资产自动放行一致），不需要用户去 UI 点审批。
"""
from __future__ import annotations

import re
from pathlib import Path

from app.services.chat import voice_adapter as _voice_library_call
from app.services.chat.context import ChatContext, HandlerResult
from app.services.chat.domain_router import DOMAIN_VOICE
from app.services.chat.handlers import registry

_QUERY_RE = re.compile(
    r"(?:什么|哪个|哪个|啥|查看|查一下|查下|看看|列出|现在|当前|用的).{0,8}(?:音色|声音)"
    r"|音色(?:配置|列表|详情|是什么)"
    r"|(?:可用|系统|预置)(?:的)?音色(?:列表|有哪些|有什么)?"
    r"|有哪些音色"
)
_CLONE_RE = re.compile(r"克隆|复刻|声音复刻|参考(?:音频|这段录[音音])|用(?:参考)?录[音音]")
_CUSTOM_RE = re.compile(
    r"自定义音色|系统音色|预置音色|选(?:第.{0,6})?音色|选.{0,8}音色"
    r"|绑定.{0,8}音色|换(?:成|个|一个|一下)?.{0,8}(?:音色|声音)"
)
_INDEX_RE = re.compile(r"第\s*([0-9]+|[一二三四五六七八九十两]+)\s*个?")
_ASSET_ID_RE = re.compile(r"ast_[A-Za-z0-9]+")
_AUDIO_EXTS = {".mp3", ".wav", ".m4a", ".aac", ".flac", ".ogg"}

# 全局音色库（Phase 2 只读）：列出 / 试听。
# 只认显式的「音色库 / 音色列表 / 清单」与「试听」，不碰既有「系统可用音色（speaker）」查询，
# 避免把「查看可用系统音色」这类 speaker 列表请求误当音色库列表。
_LIB_LIST_RE = re.compile(r"音色库|音色列表|音色清单|音色目录")
_LIB_PREVIEW_RE = re.compile(r"试听|听听.{0,6}音色|音色.{0,4}试听")

# 音色写操作确认卡（克隆 / 绑定系统音色）。target_type 前缀以 voice_ 开头，
# 由 domain_of_target_type 归到 DOMAIN_VOICE，走 pending_resolver 的 voice 分支推进。
TARGET_CLONE = "voice_clone"
TARGET_CUSTOM = "voice_custom"
TYPE_CLONE_REVIEW = "voice_clone_review"
TYPE_CUSTOM_REVIEW = "voice_custom_review"

_CN_NUM = {
    "一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5,
    "六": 6, "七": 7, "八": 8, "九": 9, "十": 10,
}


def _parse_index(text: str) -> int | None:
    m = _INDEX_RE.search(text or "")
    if not m:
        return None
    raw = m.group(1)
    if raw.isdigit():
        return int(raw)
    if raw in _CN_NUM:
        return _CN_NUM[raw]
    # 十位/二十等简单中文数字
    if "十" in raw:
        parts = raw.split("十")
        tens = _CN_NUM.get(parts[0], 1) if parts[0] else 1
        ones = _CN_NUM.get(parts[1], 0) if len(parts) > 1 and parts[1] else 0
        return tens * 10 + ones
    return None


def _is_audio_attachment(att: dict) -> bool:
    mime = str(att.get("mime") or "").lower()
    if mime.startswith("audio/"):
        return True
    return Path(str(att.get("id") or "")).suffix.lower() in _AUDIO_EXTS


def _resolve_character(ctx: ChatContext, text: str):
    """按文本里的角色名定位角色；唯一角色时直接命中，多个且未点名时返回候选。"""
    from app.models import Character

    chars = (
        ctx.db.query(Character)
        .filter(Character.project_id == ctx.project_id)
        .order_by(Character.created_at)
        .all()
    )
    if not chars:
        return None, []
    hits = [c for c in chars if c.name and c.name in text]
    if hits:
        return max(hits, key=lambda c: len(c.name or "")), chars
    if len(chars) == 1:
        return chars[0], chars
    return None, chars


def _ensure_audio_asset_from_attachment(ctx: ChatContext, att: dict) -> str | None:
    """把本轮聊天音频附件登记成项目 Audio 资产（只登记不复制文件），返回资产 ID。"""
    from app.api.v1.agent import _attachment_root
    from app.core.config import get_settings
    from app.models import Asset, ids

    path = _attachment_root(ctx.session_id) / str(att.get("id") or "")
    if not path.is_file():
        return None
    asset_name = str(att.get("name") or att.get("id") or "参考音频")[:120]
    existing = (
        ctx.db.query(Asset)
        .filter(
            Asset.project_id == ctx.project_id,
            Asset.asset_type == "audio",
            Asset.name == asset_name,
        )
        .order_by(Asset.version.desc())
        .first()
    )
    if existing is not None and existing.file_path and Path(existing.file_path).is_file():
        return existing.id
    version = (existing.version + 1) if existing is not None else 1
    asset = Asset(
        id=ids.asset_id(),
        project_id=ctx.project_id,
        asset_type="audio",
        name=asset_name,
        version=version,
        validity="current",
        input_snapshot={
            "source": "agent_chat_attachment",
            "session_id": ctx.session_id,
            "attachment_id": att.get("id"),
            "media_dir": str(get_settings().media_dir),
        },
        file_path=str(path),
    )
    ctx.db.add(asset)
    ctx.db.flush()
    return asset.id


def _fmt_speakers(data: dict) -> str:
    speakers = data.get("speakers") or []
    lines = ["当前可用的系统音色："]
    for item in speakers:
        name = item.get("display_name") or item.get("name") or item.get("speaker")
        lang = item.get("language") or ""
        desc = item.get("description") or ""
        lines.append(f"{item.get('index')}. {name}（speaker={item.get('speaker')}，{lang}）{desc}")
    return "\n".join(lines)


_SOURCE_TYPE_LABEL = {
    "preset": "预设音色",
    "design": "设计音色",
    "clone": "克隆音色",
}


def _fmt_voice_library(data: dict) -> str:
    items = data.get("items") or []
    if not items:
        return "音色库里还没有音色。可以让我设计或克隆一个音色。"
    lines = [f"音色库共 {len(items)} 个音色："]
    for idx, item in enumerate(items, 1):
        name = item.get("display_name") or item.get("name") or item.get("voice_code")
        src = _SOURCE_TYPE_LABEL.get(item.get("source_type"), item.get("source_type") or "")
        gender = {"male": "男声", "female": "女声"}.get(item.get("gender_presentation"), "")
        lang = item.get("language") or ""
        state = "" if item.get("enabled", True) else "（已停用）"
        meta = "，".join(x for x in (src, gender, lang) if x)
        lines.append(f"{idx}. {name}（{meta}）{state}")
    lines.append("可以说「试听第 2 个音色」来试听。")
    return "\n".join(lines)


def _strip_preview_instruction(text: str) -> str:
    """从「试听第 2 个音色：你好呀」里剥离指令，返回用户想试的音色文本（可空）。"""
    raw = (text or "").strip()
    raw = re.sub(r"^(?:帮我|麻烦|请)?(?:试听|听听|播放|放一下|听一下)(?:一下)?", "", raw)
    raw = re.sub(r"第\s*(?:[0-9]+|[一二三四五六七八九十两]+)\s*个?(?:音色|声音)?", "", raw)
    raw = re.sub(r"(?:这个|那个|该|的)?(?:音色|声音)", "", raw)
    raw = re.sub(r"^(?:吧|呀|呢|，|,|：|:|\s|。|！|!)+", "", raw)
    raw = re.sub(r"^[：:，,\s]+", "", raw)
    return raw.strip(" ：:，,。!！")


def _pick_library_item(items: list[dict], text: str) -> tuple[dict | None, str | None]:
    """按序号或名称在音色库列表里定位一个音色。返回 (命中项|None, 未命中原因|None)。"""
    if not items:
        return None, "empty"
    index = _parse_index(text)
    if index is not None and 1 <= index <= len(items):
        return items[index - 1], None
    # 名称匹配：display_name / name / voice_code / speaker_id
    hits = []
    for item in items:
        fields = [
            str(item.get(k) or "")
            for k in ("display_name", "name", "voice_code", "speaker_id")
        ]
        if any(f and f in text for f in fields):
            hits.append(item)
    if len(hits) == 1:
        return hits[0], None
    if len(hits) > 1:
        return None, "ambiguous"
    return None, "not_found"


def _to_card(confirmation) -> dict:
    from app.services import review_confirmation as rc

    return rc.to_card(confirmation)


def _create_voice_pending(
    db,
    session_id: str,
    *,
    target_type: str,
    confirmation_type: str,
    project_id: str | None,
    question: str,
    args: dict,
    version: int = 1,
    round_no: int = 1,
):
    """创建音色写操作确认卡（复用 artifact_review 卡模型，幂等：同键复用）。"""
    from app.models import AgentConfirmation
    from app.models.ids import agent_confirmation_id
    from app.services import review_confirmation as rc

    key = rc.build_idempotency_key(
        session_id=session_id,
        project_id=project_id,
        target_type=target_type,
        target_version=version,
        round_no=round_no,
        confirmation_type=confirmation_type,
    )
    existing = (
        db.query(AgentConfirmation)
        .filter(
            AgentConfirmation.idempotency_key == key,
            AgentConfirmation.status == rc.STATUS_PENDING,
        )
        .first()
    )
    if existing is not None:
        return existing
    confirmation = AgentConfirmation(
        id=agent_confirmation_id(),
        kind=rc.KIND_ARTIFACT_REVIEW,
        task_id=None,
        tool_name="",
        args=args,
        status=rc.STATUS_PENDING,
        session_id=session_id,
        project_id=project_id,
        target_type=target_type,
        target_id=str(args.get("character_id") or ""),
        target_version=version,
        round=round_no,
        confirmation_type=confirmation_type,
        question=question,
        allowed_responses=rc.EXTENDED_ALLOWED_RESPONSES,
        idempotency_key=key,
    )
    db.add(confirmation)
    db.flush()
    return confirmation


def _run_voice_write(args: dict, db, session_id: str | None = None) -> tuple[bool, str]:
    """按确认卡 args 真正执行音色写操作（request→approve→run 两段式，保留审计）。"""
    from app.api.v1.agent import _approve_and_run_voice
    from app.services.agent_tools import execute_tool

    mode = str(args.get("mode") or "")
    project_id = args.get("project_id")
    character_id = args.get("character_id")
    character_name = args.get("character_name") or character_id
    if mode == "clone":
        tool = "run_voice_clone"
        req = execute_tool(
            db, "request_voice_clone",
            session_id=session_id, project_id=project_id, character_id=character_id,
            reference_asset_id=args.get("reference_asset_id"),
        )
    else:
        tool = "run_custom_voice"
        req = execute_tool(
            db, "request_custom_voice",
            session_id=session_id, project_id=project_id, character_id=character_id,
            speaker_id=args.get("speaker_id"),
        )
    if not req.ok:
        return False, req.error_message or req.error_code or "提交失败"
    run = _approve_and_run_voice(
        db, (req.data or {}).get("confirmation_id"), "用户已确认（音色写操作）", tool_name=tool
    )
    if not run.ok:
        return False, run.error_message or run.error_code or "执行失败"
    vp = (run.data or {}).get("voice_profile") or {}
    if mode == "clone":
        return True, f"已为角色「{character_name}」配置克隆音色「{vp.get('voice_name') or character_name}」。"
    return True, f"已为角色「{character_name}」绑定系统音色「{vp.get('voice_name') or args.get('voice_name')}」（voice_id={vp.get('voice_id')}）。"


def advance_after_resolution(db, session, confirmation, action, comment, label, base_payload) -> tuple[str, dict]:
    """音色写操作确认卡裁决后的推进（按钮与文字路径共用）。"""
    target = (confirmation.target_type or "").strip()
    args = dict(confirmation.args or {})
    if target in (TARGET_CLONE, TARGET_CUSTOM):
        if action in ("approve", "overwrite"):
            ok, msg = _run_voice_write(args, db, session_id=getattr(session, "id", None))
            return msg, {**base_payload, "route_action": "voice_write_done", "ok": ok,
                         "voice_target": target}
        if action == "cancel":
            return ("好的，已取消这次音色操作，未做任何改动。",
                    {**base_payload, "route_action": "voice_write_cancelled", "ok": True})
        return (f"当前{label}继续保持待确认。回复『可以』执行，或『取消』放弃。",
                {**base_payload, "route_action": "voice_write_pending"})
    return ("收到，" + label + "已按您的答复记录。", base_payload)


class VoiceChatHandler:
    """音色领域处理器：查询/克隆/绑定系统音色。"""

    name = "voice.chat"
    domain = DOMAIN_VOICE
    priority = 10

    def match(self, ctx: ChatContext) -> bool:
        return True

    def handle(self, ctx: ChatContext) -> HandlerResult | None:
        text = ctx.content or ""
        from app.services import review_confirmation as rc
        from app.services.agent_tools import execute_tool

        # 0) 有音色写操作待确认卡：本条优先按对该卡的答复解释（确认/取消），
        #    避免用户回『可以』时又被当成一次新的克隆/绑定而重复建卡。
        _vpend = rc.list_pending_all(ctx.db, ctx.session_id, domain="voice")
        if _vpend:
            _vtarget = _vpend[-1]
            from app.services.chat.pending_resolver import pending_resolver, strip_target_reference

            _parsed = rc.parse_confirmation_response(strip_target_reference(text, _vtarget))
            _res = _parsed.get("resolution") or "unclear"
            if _res == "unclear" and rc.CANCEL_RE.search(text) and "改" not in text:
                _res = "cancel"
            if _res != "unclear":
                _resolved = pending_resolver.apply(
                    ctx.db, ctx.session, _vtarget, action=_res,
                    comment=_parsed.get("revision_request"), user_response=text, matched_by="voice_chat",
                )
                return HandlerResult(_resolved.reply, dict(_resolved.payload or {}))
            return HandlerResult(
                "还有一张音色确认卡在上面，请先回复它（『可以』执行 /『取消』放弃）。",
                {"route_action": "voice_pending_clarify", "confirmation": rc.to_card(_vtarget)},
            )

        # Phase 2（只读）：全局音色库 —— 列出 / 试听。
        # 这两种是「音色资产本身」的操作，不依赖项目，也不涉及角色/克隆/绑定；
        # 必须先于项目检查与既有的 speaker / VoiceProfile 分支处理。
        if _LIB_PREVIEW_RE.search(text):
            lib = _voice_library_call.list_voice_library(ctx.db, enabled=True)
            if not lib["ok"]:
                return HandlerResult(
                    f"读取音色库失败：{lib['error']}",
                    {"route_action": "voice_library_preview", "ok": False,
                     "error_code": lib["error_code"]},
                )
            items = (lib["data"] or {}).get("items") or []
            chosen, reason = _pick_library_item(items, text)
            if chosen is None:
                if reason == "empty":
                    return HandlerResult(
                        "音色库里还没有音色，暂时没有可试听的项。",
                        {"route_action": "voice_library_preview", "ok": False,
                         "need_voice": True, "library_empty": True},
                    )
                if reason == "ambiguous":
                    return HandlerResult(
                        "匹配到多个音色，请指明要试听哪一个（可用序号或更完整的名字）：\n"
                        + _fmt_voice_library(lib["data"] or {}),
                        {"route_action": "voice_library_preview", "ok": False,
                         "need_voice": True, "ambiguous": True,
                         "items": items},
                    )
                return HandlerResult(
                    "请告诉我要试听音色库里的哪一个音色（例如「试听第 2 个音色」）：\n"
                    + _fmt_voice_library(lib["data"] or {}),
                    {"route_action": "voice_library_preview", "ok": False,
                     "need_voice": True, "items": items},
                )
            # 用序号/名称定位到具体音色后试听（真实 TTS Job 或缓存）。
            # 试听文本从语音里剥离「试听/第N个音色」等指令词，得到用户想试的内容。
            speak_text = _strip_preview_instruction(text)
            prev = _voice_library_call.preview_voice_library(
                ctx.db, chosen["id"], text=speak_text or None
            )
            if not prev["ok"]:
                return HandlerResult(
                    f"试听「{chosen.get('display_name') or chosen.get('name')}」失败：{prev['error']}",
                    {"route_action": "voice_library_preview", "ok": False,
                     "error_code": prev["error_code"], "voice_id": chosen.get("id"),
                     "voice_name": chosen.get("display_name") or chosen.get("name")},
                )
            data = prev["data"] or {}
            name = chosen.get("display_name") or chosen.get("name") or chosen.get("voice_code")
            if data.get("cached") and data.get("preview_url"):
                reply = f"音色「{name}」的试听已就绪：{data['preview_url']}"
            else:
                reply = (
                    f"正在为音色「{name}」生成试听音频（任务 {data.get('job_id')}），"
                    "稍等片刻即可在音色库页面播放。"
                )
            return HandlerResult(
                reply,
                {"route_action": "voice_library_preview", "ok": True,
                 "voice_id": chosen.get("id"), "voice_name": name,
                 "job_id": data.get("job_id"),
                 "cached": bool(data.get("cached")),
                 "preview_url": data.get("preview_url"),
                 "asset_id": data.get("asset_id")},
            )

        if _LIB_LIST_RE.search(text):
            lib = _voice_library_call.list_voice_library(ctx.db)
            if not lib["ok"]:
                return HandlerResult(
                    f"读取音色库失败：{lib['error']}",
                    {"route_action": "voice_library_list", "ok": False,
                     "error_code": lib["error_code"]},
                )
            data = lib["data"] or {}
            return HandlerResult(
                _fmt_voice_library(data),
                {"route_action": "voice_library_list", "ok": True,
                 "total": data.get("total"), "items": data.get("items") or []},
            )

        if not ctx.project_id:
            return HandlerResult(
                "音色配置需要先绑定一个项目：请先选择或创建项目，再告诉我要给哪个角色换音色。",
                {"route_action": "voice_need_project"},
            )

        is_query = bool(_QUERY_RE.search(text))
        is_clone = bool(_CLONE_RE.search(text))
        is_custom = bool(_CUSTOM_RE.search(text))

        # 查询「有哪些可用系统音色」不需要先定位角色
        if is_query and re.search(r"(?:可用|系统|预置).{0,4}音色|有哪些音色", text):
            res = execute_tool(ctx.db, "list_available_speakers", project_id=ctx.project_id)
            if not res.ok:
                return HandlerResult(
                    f"查询可用系统音色失败：{res.error_message or res.error_code}",
                    {"route_action": "voice_query", "ok": False, "error_code": res.error_code},
                )
            return HandlerResult(
                _fmt_speakers(res.data or {}),
                {"route_action": "voice_query", "ok": True, "speakers": (res.data or {}).get("speakers")},
            )

        ch, candidates = _resolve_character(ctx, text)

        if is_query and not is_clone and not is_custom:
            res = execute_tool(
                ctx.db,
                "list_voice_profiles",
                project_id=ctx.project_id,
                **({"character_id": ch.id} if ch is not None else {}),
            )
            if not res.ok:
                return HandlerResult(
                    f"查询音色配置失败：{res.error_message or res.error_code}",
                    {"route_action": "voice_query", "ok": False, "error_code": res.error_code},
                )
            data = res.data or {}
            profiles = data.get("profiles") or []
            if not profiles:
                who = f"角色「{ch.name}」" if ch is not None else "项目里"
                return HandlerResult(
                    f"{who}还没有配置音色。可以让我用一段参考录音克隆音色，或绑定一个系统音色。",
                    {"route_action": "voice_query", "ok": True, "profiles": []},
                )
            lines = ["当前音色配置："]
            for p in profiles:
                label = p.get("character_name") or p.get("character_id")
                mode = {
                    "voice_clone": "克隆音色",
                    "custom_voice": "系统/自定义音色",
                    "voice_design": "设计音色",
                }.get(p.get("mode"), p.get("mode"))
                lines.append(
                    f"- {label}：{p.get('voice_name')}（{mode}，voice_id={p.get('voice_id')}）"
                )
            return HandlerResult(
                "\n".join(lines),
                {"route_action": "voice_query", "ok": True, "profiles": profiles},
            )

        if is_clone:
            if ch is None:
                names = "、".join(c.name for c in candidates[:8])
                return HandlerResult(
                    f"请告诉我要给哪个角色克隆音色（项目内角色：{names or '暂无'}）。",
                    {"route_action": "voice_clone", "ok": False, "need_character": True},
                )
            audio_att = next((a for a in ctx.attachments if _is_audio_attachment(a)), None)
            ref_asset_id: str | None = None
            if audio_att is not None:
                try:
                    ref_asset_id = _ensure_audio_asset_from_attachment(ctx, audio_att)
                except Exception:
                    ctx.db.rollback()
                    return HandlerResult(
                        "参考音频登记失败，请重新上传后再试。",
                        {"route_action": "voice_clone", "ok": False},
                    )
            else:
                m = _ASSET_ID_RE.search(text)
                if m:
                    ref_asset_id = m.group(0)
            if not ref_asset_id:
                return HandlerResult(
                    f"给角色「{ch.name}」克隆音色需要一段参考音频：请直接上传录音（mp3/wav 等），"
                    "或在消息里写明音频资产 ID（ast_ 开头）。",
                    {"route_action": "voice_clone", "ok": False, "need_reference_audio": True},
                )
            # 授权声明 + 二次确认：不再「对话即授权」自动执行。克隆前必须用户确认
            # 拥有该声音 / 已取得权利人授权，确认后才真正写入角色配音音色。
            args = {
                "mode": "clone",
                "project_id": ctx.project_id,
                "character_id": ch.id,
                "character_name": ch.name,
                "reference_asset_id": ref_asset_id,
            }
            question = (
                f"确认为角色「{ch.name}」用这段参考音频克隆音色吗？"
                "请确认你拥有该声音、或已取得声音权利人的授权（克隆会写入该角色的配音音色）。"
                "回复『可以』执行；『取消』放弃。"
            )
            confirmation = _create_voice_pending(
                ctx.db,
                ctx.session_id,
                target_type=TARGET_CLONE,
                confirmation_type=TYPE_CLONE_REVIEW,
                project_id=ctx.project_id,
                question=question,
                args=args,
            )
            return HandlerResult(
                question,
                {
                    "route_action": "voice_clone_confirm",
                    "ok": True,
                    "need_confirm": True,
                    "reference_asset_id": ref_asset_id,
                    "confirmation": _to_card(confirmation),
                },
            )

        if is_custom:
            if ch is None:
                names = "、".join(c.name for c in candidates[:8])
                return HandlerResult(
                    f"请告诉我要给哪个角色绑定音色（项目内角色：{names or '暂无'}）。",
                    {"route_action": "voice_custom", "ok": False, "need_character": True},
                )
            res = execute_tool(ctx.db, "list_available_speakers", project_id=ctx.project_id)
            if not res.ok:
                return HandlerResult(
                    f"查询系统音色失败：{res.error_message or res.error_code}",
                    {"route_action": "voice_custom", "ok": False},
                )
            speakers = (res.data or {}).get("speakers") or []
            index = _parse_index(text)
            chosen = None
            if index is not None and 1 <= index <= len(speakers):
                chosen = speakers[index - 1]
            if chosen is None:
                for item in speakers:
                    fields = [str(item.get(k) or "") for k in ("speaker", "display_name", "name")]
                    if any(f and f in text for f in fields):
                        chosen = item
                        break
            if chosen is None:
                return HandlerResult(
                    f"请指定要给角色「{ch.name}」用哪个系统音色（例如「选第 3 个音色」）。\n"
                    + _fmt_speakers(res.data or {}),
                    {"route_action": "voice_custom", "ok": False, "need_speaker": True},
                )
            # 绑定系统音色：二次确认后再写入角色配音音色（不再自动执行）。
            args = {
                "mode": "custom",
                "project_id": ctx.project_id,
                "character_id": ch.id,
                "character_name": ch.name,
                "speaker_id": chosen.get("speaker"),
                "voice_name": chosen.get("display_name") or chosen.get("name") or chosen.get("speaker"),
            }
            question = (
                f"确认为角色「{ch.name}」绑定系统音色「{args['voice_name']}」吗？"
                "回复『可以』执行；『取消』放弃。"
            )
            confirmation = _create_voice_pending(
                ctx.db,
                ctx.session_id,
                target_type=TARGET_CUSTOM,
                confirmation_type=TYPE_CUSTOM_REVIEW,
                project_id=ctx.project_id,
                question=question,
                args=args,
            )
            return HandlerResult(
                question,
                {
                    "route_action": "voice_custom_confirm",
                    "ok": True,
                    "need_confirm": True,
                    "confirmation": _to_card(confirmation),
                },
            )

        # 音色领域兜底：给出引导
        return HandlerResult(
            "可以这样和我说：\n"
            "- 「角色甲现在用的什么音色」（查询）\n"
            "- 「帮角色甲换一个克隆的声音，参考这段录音」（上传录音后克隆）\n"
            "- 「给角色甲配一个系统音色，选第 3 个」（绑定系统音色）",
            {"route_action": "voice_guide"},
        )


registry.register(VoiceChatHandler())

__all__ = ["VoiceChatHandler"]
