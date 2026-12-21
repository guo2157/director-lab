"""系列（连续集）领域的对话处理器（Phase C）。

确定性状态机：只识别「续写下一集 / 批量分析系列 / 批量渲染系列资产」三类指令，不调用 LLM。
- 续写（continue_episode）：按 Q3 免审批，走统一 Task/TaskStage 续写状态机；
- 批量分析（batch_analysis_series）：免审批，排队异步 Job；
- 批量渲染系列资产（render_series_assets）：按 Q3 必须人工审批，只建 pending 记录，
  由审批面板 resolve + execute 后才真正创建渲染 Job。
"""
from __future__ import annotations

import re
from typing import Any

from sqlalchemy.orm import Session

from app.models import Series, SeriesAsset, SeriesEpisode
from app.services import approvals, series_tools
from app.services.chat.context import ChatContext, HandlerResult
from app.services.chat.domain_router import DOMAIN_SERIES
from app.services.chat.handlers import registry

_SERIES_ID_RE = re.compile(r"srs_[A-Za-z0-9]+")
_ASSET_ID_RE = re.compile(r"sas_[A-Za-z0-9]+")
_EPISODE_CALL_RE = re.compile(
    r"第\s*([0-9]+|[一二三四五六七八九十两]+(?:\s*[、,，和及至到\-~]\s*[0-9一二三四五六七八九十两]+)*)\s*集"
)

_RENDER_RE = re.compile(
    r"(?:批量|全部|所有|一键)?\s*(?:把|将)?\s*(?:系列|公共)?\s*资产.{0,8}(?:渲染|出图|生成)"
    r"|(?:渲染|出图|生成).{0,8}(?:系列|公共)?资产"
    r"|(?:批量|全部|所有).{0,6}(?:出图|渲染)"
)
_ANALYSIS_RE = re.compile(
    r"(?:批量|全部|全系列|所有集|所有章节).{0,8}(?:分析|解析)"
    r"|(?:分析|解析).{0,8}(?:系列|全部|所有|整个|全系列)"
    r"|批量分析"
)
_CONTINUE_RE = re.compile(
    r"续写|继续写|接着写|下一集|下一章|再写一集|新一集|继续创作|后续剧情"
    r"|写第.{0,8}集|继续(?:剧情|剧本|故事)"
)

_CN_NUM = {
    "一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5,
    "六": 6, "七": 7, "八": 8, "九": 9, "十": 10,
}


def _to_int(raw: str) -> int | None:
    raw = (raw or "").strip()
    if raw.isdigit():
        return int(raw)
    if raw in _CN_NUM:
        return _CN_NUM[raw]
    if "十" in raw:
        parts = raw.split("十")
        tens = _CN_NUM.get(parts[0], 1) if parts[0] else 1
        ones = _CN_NUM.get(parts[1], 0) if len(parts) > 1 and parts[1] else 0
        return tens * 10 + ones
    return None


def _parse_episode_numbers(text: str) -> list[int]:
    """解析「第1、2集」「第1-3集」「第三集」中的集号列表（保序去重）。"""
    numbers: list[int] = []
    for m in _EPISODE_CALL_RE.finditer(text or ""):
        raw = m.group(1)
        parts = re.split(r"\s*[、,，和及至到\-~]\s*", raw)
        if len(parts) == 2 and re.search(r"[至到\-~]", raw):
            lo, hi = _to_int(parts[0]), _to_int(parts[1])
            if lo and hi and lo <= hi and hi - lo <= 200:
                numbers.extend(range(lo, hi + 1))
                continue
        for part in parts:
            n = _to_int(part)
            if n:
                numbers.append(n)
    return list(dict.fromkeys(numbers))


def _resolve_series(db: Session, ctx: ChatContext) -> tuple[Series | None, str | None]:
    """按 显式 ID → 会话项目绑定剧集 → 系列名 → 唯一活跃系列 的顺序解析。"""
    text = ctx.content or ""
    m = _SERIES_ID_RE.search(text)
    if m:
        row = db.get(Series, m.group(0))
        if row is None:
            return None, f"没有找到系列 `{m.group(0)}`，请确认系列 ID。"
        return row, None

    if ctx.project_id:
        ep = (
            db.query(SeriesEpisode)
            .filter(SeriesEpisode.project_id == ctx.project_id)
            .first()
        )
        if ep is not None:
            row = db.get(Series, ep.series_id)
            if row is not None:
                return row, None

    active = (
        db.query(Series)
        .filter(Series.status == "active")
        .order_by(Series.updated_at.desc())
        .all()
    )
    named = [s for s in active if s.name and s.name in text]
    if named:
        named.sort(key=lambda s: len(s.name), reverse=True)
        return named[0], None
    if len(active) == 1:
        return active[0], None
    return None, None


def _series_hint(db: Session) -> str:
    rows = (
        db.query(Series)
        .filter(Series.status == "active")
        .order_by(Series.updated_at.desc())
        .limit(10)
        .all()
    )
    if not rows:
        return "当前还没有连续集系列，请先在「连续集」里新建系列并导入第一集剧本。"
    names = "、".join(f"《{s.name}》" for s in rows)
    return f"我没确定你说的是哪个系列，当前活跃系列有：{names}。请带上系列名或 `srs_...` ID 再说一次。"


def _ok(reply: str, route_action: str, **payload: Any) -> HandlerResult:
    return HandlerResult(
        reply=reply,
        payload={"ok": True, "route_action": route_action, **payload},
        wrap_payload=True,
    )


def _fail(reply: str, route_action: str, error_code: str = "", **payload: Any) -> HandlerResult:
    return HandlerResult(
        reply=reply,
        payload={
            "ok": False,
            "route_action": route_action,
            "error_code": error_code or "series_chat_failed",
            **payload,
        },
        wrap_payload=True,
    )


class SeriesChatHandler:
    name = "series.chat"
    domain = DOMAIN_SERIES
    priority = 10

    def match(self, ctx: ChatContext) -> bool:
        return ctx.domain == DOMAIN_SERIES

    def handle(self, ctx: ChatContext) -> HandlerResult | None:
        db = ctx.db
        series, resolve_error = _resolve_series(db, ctx)
        if series is None:
            if resolve_error:
                return _fail(resolve_error, "series_not_found", "series_not_found")
            # 没有明确系列：仅当存在活跃系列时提示，否则按通用指引返回
            return _fail(_series_hint(db), "series_need_series", "series_need_series")

        text = ctx.content or ""
        if _RENDER_RE.search(text):
            return self._handle_render(ctx, series)
        if _ANALYSIS_RE.search(text):
            return self._handle_analysis(ctx, series)
        if _CONTINUE_RE.search(text):
            return self._handle_continue(ctx, series)
        return HandlerResult(
            reply=(
                f"已定位到系列《{series.name}》。我可以帮你：\n"
                "1. 续写下一集（如「继续写下一集」）；\n"
                "2. 批量分析全部剧集（如「批量分析这个系列」）；\n"
                "3. 批量渲染系列资产（如「把系列资产批量渲染」，需你确认审批）。"
            ),
            payload={"ok": True, "route_action": "series_help", "series_id": series.id},
            wrap_payload=True,
        )

    # ---- 续写：免审批，进入独立状态机 ----

    def _handle_continue(self, ctx: ChatContext, series: Series) -> HandlerResult:
        text = (ctx.content or "").strip()
        nums = _parse_episode_numbers(text)
        target = nums[0] if nums else None
        if "推进主线" in text or "主线推进" in text:
            direction = "advance_thread"
        elif "新事件" in text or "全新事件" in text:
            direction = "new_event"
        else:
            direction = "continue"
        res = series_tools.execute_series_tool(
            ctx.db,
            "continue_episode",
            series_id=series.id,
            user_instruction=text[:4000] or "继续写下一集",
            direction=direction,
            target_episode_number=target,
        )
        if not res.ok:
            return _fail(
                f"续写《{series.name}》没有成功：{res.error_message or res.error_code}",
                "series_continue",
                res.error_code or "series_continue_failed",
                series_id=series.id,
            )
        d = res.data or {}
        return _ok(
            f"已为《{series.name}》启动第 {d.get('episode_number')} 集续写任务（任务 {d.get('task_id')}），"
            "后台会按系列设定与前情生成剧本，完成后会进入审稿流程。",
            "series_continue",
            series_id=series.id,
            episode_id=d.get("episode_id"),
            episode_number=d.get("episode_number"),
            task_id=d.get("task_id"),
            job_id=d.get("job_id"),
            status=d.get("status"),
        )

    # ---- 批量分析：免审批，异步 Job ----

    def _handle_analysis(self, ctx: ChatContext, series: Series) -> HandlerResult:
        nums = _parse_episode_numbers(ctx.content or "")
        episode_ids: list[str] | None = None
        if nums:
            rows = (
                ctx.db.query(SeriesEpisode)
                .filter(
                    SeriesEpisode.series_id == series.id,
                    SeriesEpisode.episode_number.in_(nums),
                )
                .all()
            )
            by_no = {ep.episode_number: ep.id for ep in rows}
            missing = [n for n in nums if n not in by_no]
            if missing:
                return _fail(
                    f"《{series.name}》里没有第 {'、'.join(str(n) for n in missing)} 集。",
                    "series_batch_analysis",
                    "series_episode_not_found",
                    series_id=series.id,
                )
            episode_ids = [by_no[n] for n in nums]
        res = series_tools.execute_series_tool(
            ctx.db,
            "batch_analysis_series",
            series_id=series.id,
            episode_ids=episode_ids,
        )
        if not res.ok:
            return _fail(
                f"批量分析《{series.name}》没有成功：{res.error_message or res.error_code}",
                "series_batch_analysis",
                res.error_code or "series_batch_analysis_failed",
                series_id=series.id,
            )
        d = res.data or {}
        return _ok(
            f"已提交《{series.name}》批量分析任务（共 {d.get('episode_count')} 集，任务 {d.get('job_id')}），"
            "后台会逐集分析并回写结果。",
            "series_batch_analysis",
            series_id=series.id,
            job_id=d.get("job_id"),
            episode_count=d.get("episode_count"),
            status=d.get("status"),
            episode_ids=d.get("episode_ids") or [],
        )

    # ---- 批量渲染系列资产：需人工审批 ----

    def _handle_render(self, ctx: ChatContext, series: Series) -> HandlerResult:
        db = ctx.db
        text = ctx.content or ""
        explicit_ids = list(dict.fromkeys(_ASSET_ID_RE.findall(text)))
        if explicit_ids:
            asset_ids = explicit_ids
            names = [aid for aid in asset_ids]
        else:
            rows = (
                db.query(SeriesAsset)
                .filter(
                    SeriesAsset.series_id == series.id,
                    SeriesAsset.lifecycle_status == "active",
                )
                .order_by(SeriesAsset.created_at.asc())
                .all()
            )
            if not rows:
                return _fail(
                    f"系列《{series.name}》还没有角色/场景/道具资产，先完成剧本分析提取实体后再试。",
                    "series_render_assets",
                    "series_no_assets",
                    series_id=series.id,
                )
            inflight = series_tools.entity_asset_service.inflight_render_targets(db, series.id)
            unrendered = [
                r
                for r in rows
                if not (r.canonical_asset_id or r.approved_asset_version or r.asset_id)
                and f"asset:{r.id}" not in inflight
            ]
            named = [r for r in unrendered if r.canonical_name and r.canonical_name in text]
            selected = named or unrendered
            if not selected:
                return _ok(
                    f"《{series.name}》的系列资产都已出图或在渲染中，无需重复提交。",
                    "series_render_assets_skipped",
                    series_id=series.id,
                    count=0,
                )
            asset_ids = [r.id for r in selected]
            names = [r.canonical_name or r.id for r in selected]

        confirmation = approvals.create_confirmation(
            db,
            session_id=ctx.session_id,
            tool_name="render_series_assets",
            args={"series_id": series.id, "series_asset_ids": asset_ids},
            goal=f"批量渲染《{series.name}》系列资产（{len(asset_ids)} 项）",
            risk_level="high",
        )
        preview = "、".join(names[:6]) + (" 等" if len(names) > 6 else "")
        return _ok(
            f"批量渲染《{series.name}》的 {len(asset_ids)} 项系列资产（{preview}）需要你审批确认；"
            "确认后才会排队出图，未批准前不会消耗算力。",
            "series_render_assets_request",
            series_id=series.id,
            confirmation_id=confirmation.id,
            confirmation_status=confirmation.status,
            series_asset_ids=asset_ids,
            count=len(asset_ids),
            approval={
                "confirmation_id": confirmation.id,
                "status": confirmation.status,
                "tool_name": "render_series_assets",
                "series_id": series.id,
                "series_asset_ids": asset_ids,
            },
        )


registry.register(SeriesChatHandler())
