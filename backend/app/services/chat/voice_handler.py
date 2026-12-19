"""音色领域的对话处理器（Phase A：音色克隆 / 自定义音色接入导演台）。

确定性状态机：只识别「查音色 / 克隆音色 / 绑定系统音色」三类指令，不调用 LLM。
风险分级（计划 Q1）：音色属于角色维度的公共资产配置，对话指令即构成授权，
request 留痕后立即 approve + run（与公共资产自动放行一致），不需要用户去 UI 点审批。
"""
from __future__ import annotations

import re
from pathlib import Path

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
    from app.models import Asset, ids
    from app.core.config import get_settings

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


class VoiceChatHandler:
    """音色领域处理器：查询/克隆/绑定系统音色。"""

    name = "voice.chat"
    domain = DOMAIN_VOICE
    priority = 10

    def match(self, ctx: ChatContext) -> bool:
        return True

    def handle(self, ctx: ChatContext) -> HandlerResult | None:
        text = ctx.content or ""
        from app.services.agent_tools import execute_tool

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
            req = execute_tool(
                ctx.db,
                "request_voice_clone",
                session_id=ctx.session_id,
                project_id=ctx.project_id,
                character_id=ch.id,
                reference_asset_id=ref_asset_id,
            )
            if not req.ok:
                return HandlerResult(
                    f"提交克隆音色申请失败：{req.error_message or req.error_code}",
                    {"route_action": "voice_clone", "ok": False, "error_code": req.error_code},
                )
            confirmation_id = (req.data or {}).get("confirmation_id")
            from app.api.v1.agent import _approve_and_run_voice

            run = _approve_and_run_voice(
                ctx.db,
                confirmation_id,
                "对话指令即授权（音色属公共资产配置）",
                tool_name="run_voice_clone",
            )
            if not run.ok:
                return HandlerResult(
                    f"已批准但执行失败：{run.error_message or run.error_code}。"
                    "审批记录已标记为 execution_failed，你可以说『重试』再试一次。",
                    {
                        "route_action": "voice_clone",
                        "ok": False,
                        "confirmation_id": confirmation_id,
                        "error_code": run.error_code,
                        "execution_failed": True,
                    },
                )
            vp = (run.data or {}).get("voice_profile") or {}
            return HandlerResult(
                f"已为角色「{ch.name}」配置克隆音色「{vp.get('voice_name') or ch.name}」。"
                "后续该角色的配音会使用这段参考音频。",
                {
                    "route_action": "voice_clone",
                    "ok": True,
                    "confirmation_id": confirmation_id,
                    "voice_profile": vp,
                    "reference_asset_id": ref_asset_id,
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
            req = execute_tool(
                ctx.db,
                "request_custom_voice",
                session_id=ctx.session_id,
                project_id=ctx.project_id,
                character_id=ch.id,
                speaker_id=chosen.get("speaker"),
            )
            if not req.ok:
                return HandlerResult(
                    f"提交系统音色申请失败：{req.error_message or req.error_code}",
                    {"route_action": "voice_custom", "ok": False, "error_code": req.error_code},
                )
            confirmation_id = (req.data or {}).get("confirmation_id")
            from app.api.v1.agent import _approve_and_run_voice

            run = _approve_and_run_voice(
                ctx.db,
                confirmation_id,
                "对话指令即授权（音色属公共资产配置）",
                tool_name="run_custom_voice",
            )
            if not run.ok:
                return HandlerResult(
                    f"已批准但执行失败：{run.error_message or run.error_code}。"
                    "审批记录已标记为 execution_failed，你可以说『重试』再试一次。",
                    {
                        "route_action": "voice_custom",
                        "ok": False,
                        "confirmation_id": confirmation_id,
                        "error_code": run.error_code,
                        "execution_failed": True,
                    },
                )
            vp = (run.data or {}).get("voice_profile") or {}
            return HandlerResult(
                f"已为角色「{ch.name}」绑定系统音色「{vp.get('voice_name') or chosen.get('display_name')}」"
                f"（voice_id={vp.get('voice_id')}）。",
                {
                    "route_action": "voice_custom",
                    "ok": True,
                    "confirmation_id": confirmation_id,
                    "voice_profile": vp,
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
