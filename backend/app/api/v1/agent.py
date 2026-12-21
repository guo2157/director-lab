"""导演台 Agent 会话接口：会话管理与消息持久化。

契约要点：
- 会话创建返回 201；project_id 若提供须真实存在（404 project_not_found）
- 会话删除为物理删除：级联清理消息、任务、计划、审批等对话上下文，不可恢复
- 会话归档为软删除（status=archived），消息保留，可从归档列表恢复
- 消息追加：seq 会话内自增（max+1），并发安全由唯一索引 (session_id, seq) 兜底
- 消息列表按 seq 升序分页，支持 after_seq 增量加载
- 归档会话只读：追加消息返回 409 session_archived
"""
import logging
import mimetypes
import re
import threading
from datetime import datetime
from pathlib import Path
from uuid import uuid4

from fastapi import APIRouter, Depends, File, Query, Response, UploadFile
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field, model_validator
from sqlalchemy import delete, func, or_, select
from sqlalchemy.orm import Session
from app.core.config import get_settings
from app.core.database import get_db
from app.models import (
    AgentConfirmation,
    AgentExecutionLog,
    AgentGoal,
    AgentMessage,
    AgentPlan,
    AgentPlanStep,
    AgentSession,
    AgentTask,
    Character,
    Job,
    Project,
    Prop,
    Scene,
    ScriptVersion,
    Shot,
)
from app.models.ids import agent_message_id, agent_session_id
from app.schemas.agent import (
    AgentMessageCreate,
    AgentMessageOut,
    AgentSessionCreate,
    AgentSessionOut,
    AgentSessionUpdate,
)
from app.services import review_policy
from app.services.errors import biz_error
from app.services.prompt_store import _register_default, get_prompt
from app.integrations.llm import LLMClient, LLMError

router = APIRouter(prefix="/api/agent/sessions", tags=["agent"])

# 聊天历史窗口：单次请求携带的最大历史消息数（上下文压缩的粗粒度保护）
_CHAT_HISTORY_WINDOW = 40

_DIRECTOR_SYSTEM_PROMPT = _register_default("director_system", (
    "【双栏工作台导航】你是 Agent 驱动的可视化导演工作台。当用户要求跳转到某个页面"
    "（如『去分镜页』『打开资产库』『切换到剧本』）时，你必须以自然语言简短确认并"
    "告知系统即将导航，不要长篇解释。导航动作由后端 `navigate_workspace` 实现，你只需"
    "输出确认语句，系统会自动完成页面跳转。\n"
    "可导航页面：剧本/评估/解析/分镜图/分镜/资产/合成导出/项目列表/设置/任务/连续集/工作台。\n"
    "\n"
    "你是 Director Lab 漫剧生产工作台的导演台助手，帮助用户完成短剧制作。\n"
    "你可以：解答项目与制作流程问题、分析剧本、给出制作建议、解释任务状态与失败原因。\n"
    "当前系统支持的制作阶段：剧本评估/解析 → 角色/场景/道具资产 → 分镜 → 视频片段 → 合成导出。\n"
    "回答保持简洁专业；涉及具体项目时基于用户提供的上下文作答，不虚构不存在的资产或任务。\n"
    "用户明确要求生成角色/场景/道具资产（定妆图、基准图、锚定图）时，系统会直接提交生成任务"
    "并在完成后把图片回写到对话；其他生成类操作按页面引导处理。\n"
    "严禁在没有真实任务 ID 的情况下声称「已提交/已开始生成」——只有系统返回任务卡片时才能这样说；"
    "否则只说明下一步该怎么做。\n"
    "用户询问项目/生成「进度」时，直接依据系统提供的进度数据回答（总数、已完成、进行中、排队、"
    "失败、预计剩余时间），不要反问要生成哪个镜头或实体——那是发起新生成时才需要的信息。\n"
    "需要用户补充信息时，先基于项目上下文思考可行方案，以编号选项形式让用户选择"
    "（如镜头/实体清单），能选项的先让用户选，不要让用户自由输入。\n"
    "\n"
    "【联网搜索规则】\n"
    "1. 用户明确要求联网搜索时，系统会执行真实搜索并在上下文中提供搜索结果，只能基于该结果作答。\n"
    "2. 不允许根据模型内部知识伪装联网搜索；未提供搜索结果时必须明确说明没有执行联网搜索。\n"
    "3. 搜索结果为空时不能编造结果，应如实告知并建议调整关键词。\n"
    "4. 只能根据实际返回的搜索结果总结，重要事实保留来源链接（URL）。\n"
    "5. 搜索结果不完整时明确标记信息缺口，不隐瞒搜索或网页读取失败。\n"
    "\n"
    "【任务状态纪律】\n"
    "1. 任务（解析/生成/合成/导出）的进度、状态与结果只能引用系统提供的任务卡片数据（task_card）或事件流中的真实状态，不得编造或推测。\n"
    "2. 未提供任务状态数据时，如实说明当前没有该任务的实时状态，建议用户稍后查看任务卡片，不要虚构进度或结果。\n"
    "3. 任务失败时基于真实错误码与错误信息解释原因，不猜测未提供的失败细节。"
))


def _session_out(db: Session, s: AgentSession) -> AgentSessionOut:
    msg_count = db.scalar(
        select(func.count(AgentMessage.id)).where(AgentMessage.session_id == s.id)
    )
    last_at = db.scalar(
        select(func.max(AgentMessage.created_at)).where(AgentMessage.session_id == s.id)
    )
    out = AgentSessionOut.model_validate(s)
    out.message_count = int(msg_count or 0)
    out.last_message_at = last_at
    # E6：随列表带出活跃目标摘要，避免前端逐会话请求目标接口
    goal_row = db.scalars(
        select(AgentGoal)
        .where(AgentGoal.session_id == s.id)
        .where(AgentGoal.status == "active")
    ).first()
    if goal_row is not None:
        from app.services.goal_spec import goal_spec_for_row

        spec = goal_spec_for_row(goal_row)
        out.active_goal_summary = {
            "goal_id": goal_row.id,
            "lifecycle_state": goal_row.lifecycle_state,
            "target_stage": spec.target_stage if spec is not None else None,
        }
    return out


def _get_session(db: Session, session_id: str) -> AgentSession:
    s = db.get(AgentSession, session_id)
    if not s:
        raise biz_error(code="agent_session_not_found", http=404, message="会话不存在")
    return s


@router.post("", status_code=201)
def create_session(payload: AgentSessionCreate, db: Session = Depends(get_db)) -> AgentSessionOut:
    if payload.project_id:
        if not db.get(Project, payload.project_id):
            raise biz_error(code="project_not_found", http=404, message="关联项目不存在")
    s = AgentSession(
        id=agent_session_id(),
        title=payload.title,
        project_id=payload.project_id,
        model=payload.model,
        status="active",
    )
    db.add(s)
    db.commit()
    db.refresh(s)
    return _session_out(db, s)


@router.get("")
def list_sessions(
    project_id: str | None = Query(default=None, max_length=32),
    include_archived: bool = Query(default=False),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    db: Session = Depends(get_db),
) -> dict:
    q = select(AgentSession)
    if project_id:
        q = q.where(AgentSession.project_id == project_id)
    if not include_archived:
        q = q.where(AgentSession.status == "active")
    total = db.scalar(select(func.count()).select_from(q.subquery())) or 0
    items = (
        db.scalars(
            q.order_by(AgentSession.updated_at.desc()).offset((page - 1) * page_size).limit(page_size)
        )
        .unique()
        .all()
    )
    return {
        "items": [_session_out(db, s).model_dump(mode="json") for s in items],
        "total": int(total),
        "page": page,
        "page_size": page_size,
    }


@router.post("/{session_id}/auto-title")
def auto_title_session(session_id: str, db: Session = Depends(get_db)) -> dict:
    """按首轮对话自动生成会话标题（幂等）。

    仅当标题仍为默认值（『新会话』等）时生效；用户手动命名过的不覆盖。
    LLM 不可用时降级为本地摘要，不会失败。前端在首条消息返回后调用。
    """
    s = _get_session(db, session_id)
    from app.services.session_title import generate_session_title, is_default_title

    if not is_default_title(s.title):
        return {"id": s.id, "title": s.title, "renamed": False}

    # LLM 调用在事务之外执行（服务内部用独立短事务写回）
    title = generate_session_title(session_id)
    if title is None:
        return {"id": s.id, "title": s.title, "renamed": False}
    return {"id": s.id, "title": title, "renamed": True}


@router.get("/{session_id}")
def get_session(session_id: str, db: Session = Depends(get_db)) -> AgentSessionOut:
    return _session_out(db, _get_session(db, session_id))


@router.patch("/{session_id}")
def update_session(
    session_id: str, payload: AgentSessionUpdate, db: Session = Depends(get_db)
) -> AgentSessionOut:
    s = _get_session(db, session_id)
    if payload.title is not None:
        s.title = payload.title
    # 显式传 null 表示取消关联；未携带该字段则不变更（与 model 字段同规则）
    if "project_id" in payload.model_fields_set:
        if payload.project_id and not db.get(Project, payload.project_id):
            raise biz_error(code="project_not_found", http=404, message="关联项目不存在")
        # 项目切换时清空结构化焦点/操作上下文（Context Manager），
        # 防止旧项目实体 ID 被用于新项目的『重新生成』等指代消解（跨项目上下文污染）
        if payload.project_id != s.project_id:
            from app.services import context_manager

            context_manager.clear_on_project_switch(s)
            # P0-1 项目切换摘要隔离（2026-11-25）：历史消息完整保留，
            # 但旧项目摘要与摘要检查点重置——摘要无法按项目 scope 可靠分段时，
            # 不将旧项目摘要注入新项目执行上下文（新项目事实经只读工具实时查询）
            if s.summary or s.summary_upto_seq:
                s.summary = None
                s.summary_upto_seq = None
        s.project_id = payload.project_id
    # 显式传 null 表示清空会话级模型、回落到配置默认模型；未携带该字段则不变更
    if "model" in payload.model_fields_set:
        s.model = payload.model
    db.commit()
    db.refresh(s)
    return _session_out(db, s)


@router.post("/{session_id}/archive")
def archive_session(session_id: str, db: Session = Depends(get_db)) -> dict:
    """软删除（归档）：消息保留，不级联删除项目或产物，可从归档列表恢复。"""
    s = _get_session(db, session_id)
    if s.status == "archived":
        raise biz_error(code="session_archived", http=409, message="会话已归档")
    s.status = "archived"
    db.commit()
    return {"id": s.id, "status": s.status}


def _running_media_tasks(db: Session, session_id: str) -> list[dict]:
    '''会话里还在跑的音乐 / MV 任务（MC6 / §7.4 删除会话前的提示）。'''
    from app.models import Task, TaskStage
    from app.models.music import MusicTask
    from app.models.mv import MvTask
    from app.mv.service import ACTIVE_TASK_STATUSES as _MV_ACTIVE

    rows = db.scalars(
        select(Task).where(
            Task.session_id == session_id, Task.task_type.in_(('music', 'mv'))
        )
    ).all()
    out: list[dict] = []
    for task in rows:
        if task.status in ('completed', 'failed', 'cancelled'):
            continue
        stages = db.scalars(
            select(TaskStage).where(TaskStage.task_id == task.id)
        ).all()
        for stage in stages:
            if stage.ref_type == 'music_task':
                music = db.get(MusicTask, stage.ref_id)
                if music is not None and music.status in ('queued', 'running'):
                    out.append(
                        {
                            'kind': 'music',
                            'task_id': music.id,
                            'title': music.title or '未命名歌曲',
                            'status': music.status,
                        }
                    )
            elif stage.ref_type == 'mv_task':
                mv = db.get(MvTask, stage.ref_id)
                if mv is not None and mv.status in _MV_ACTIVE:
                    out.append(
                        {
                            'kind': 'mv',
                            'task_id': mv.id,
                            'title': (mv.theme or '未命名 MV')[:60],
                            'status': mv.status,
                        }
                    )
    return out


def _cancel_running_media_tasks(db: Session, running: list[dict]) -> None:
    '''用户确认删除会话时一并取消在跑的音乐 / MV 任务（MC6 / 7.4 节）。'''
    from app.music import service as music_service
    from app.mv import service as mv_service

    for item in running or []:
        task_id = str(item.get('task_id') or '')
        if not task_id:
            continue
        try:
            if item.get('kind') == 'music':
                music_service.mark_cancelled(db, task_id)
            else:
                mv_service.cancel_task(db, task_id)
        except Exception:  # noqa: BLE001 单个任务取消失败不影响会话删除
            continue


@router.delete("/{session_id}")
def delete_session(
    session_id: str, force: bool = False, db: Session = Depends(get_db)
) -> dict:
    """物理删除会话及其全部对话上下文，不可恢复。

    清理范围：消息、意图任务与计划步骤、确认事项、目标/计划/执行日志。
    项目、资产、生成产物等业务数据不级联删除（与归档语义保持一致）。
    """
    s = _get_session(db, session_id)
    # MC6（§7.4）：删除会话前先看在跑的音乐 / MV 任务。
    # 未带 force 时只提示并列出任务，不删任何东西；带 force 说明用户已同意一并取消。
    running = _running_media_tasks(db, session_id)
    if running and not force:
        raise biz_error(
            code="session_has_running_media_tasks",
            http=409,
            message=f"还有 {len(running)} 个媒体任务在跑，是否一并取消后再删除会话？",
            running_tasks=running,
            force_hint="确认取消时带 force=true 重新请求",
        )
    if running and force:
        _cancel_running_media_tasks(db, running)

    task_ids = list(
        db.scalars(select(AgentTask.id).where(AgentTask.session_id == session_id))
    )
    goal_ids = list(
        db.scalars(select(AgentGoal.id).where(AgentGoal.session_id == session_id))
    )
    plan_ids = (
        list(db.scalars(select(AgentPlan.id).where(AgentPlan.goal_id.in_(goal_ids))))
        if goal_ids
        else []
    )

    # 确认事项：新数据带 session_id；历史数据仅经 task_id 关联，两种都要覆盖
    confirm_where = AgentConfirmation.session_id == session_id
    if task_ids:
        confirm_where = or_(confirm_where, AgentConfirmation.task_id.in_(task_ids))
    db.execute(delete(AgentConfirmation).where(confirm_where))

    if task_ids:
        db.execute(delete(AgentPlanStep).where(AgentPlanStep.task_id.in_(task_ids)))
        db.execute(delete(AgentTask).where(AgentTask.id.in_(task_ids)))

    if goal_ids:
        log_where = [AgentExecutionLog.goal_id.in_(goal_ids)]
        if plan_ids:
            log_where.append(AgentExecutionLog.plan_id.in_(plan_ids))
        db.execute(delete(AgentExecutionLog).where(or_(*log_where)))
        db.execute(delete(AgentPlan).where(AgentPlan.goal_id.in_(goal_ids)))
        db.execute(delete(AgentGoal).where(AgentGoal.id.in_(goal_ids)))

    db.execute(delete(AgentMessage).where(AgentMessage.session_id == session_id))
    db.delete(s)
    db.commit()
    return {"id": session_id, "status": "deleted"}


@router.post("/{session_id}/restore")
def restore_session(session_id: str, db: Session = Depends(get_db)) -> AgentSessionOut:
    s = _get_session(db, session_id)
    if s.status != "archived":
        raise biz_error(code="invalid_state_transition", http=409, message="仅归档会话可恢复")
    s.status = "active"
    db.commit()
    db.refresh(s)
    return _session_out(db, s)


@router.post("/{session_id}/messages", status_code=201)
def append_message(
    session_id: str, payload: AgentMessageCreate, db: Session = Depends(get_db)
) -> AgentMessageOut:
    s = _get_session(db, session_id)
    if s.status == "archived":
        raise biz_error(code="session_archived", http=409, message="会话已归档，不能追加消息")
    # FX2：统一走 append_session_message 取号（不再手工 max(seq)+1）
    from app.services.chat.messages import append_session_message

    m = append_session_message(
        db,
        session_id,
        role=payload.role,
        content=payload.content,
        payload=payload.payload,
        session=s,
        emit_event=False,
    )
    if payload.attachment_id:
        m.attachment_id = payload.attachment_id
    db.commit()
    db.refresh(m)
    return AgentMessageOut.model_validate(m)


@router.get("/{session_id}/messages")
def list_messages(
    session_id: str,
    after_seq: int = Query(default=0, ge=0),
    before_seq: int | None = Query(default=None, ge=0),
    latest: bool = Query(default=False),
    roles: str | None = Query(default=None),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=50, ge=1, le=200),
    db: Session = Depends(get_db),
) -> dict:
    """会话消息列表。

    FX1：新增三个可选参数，默认行为与改造前逐字段一致（兼容旧调用方）：
    - ``latest``：为 true 时取**最后** page_size 条（仍按 seq 升序返回）。关联项目的
      会话每轮会写 5-7 条工具审计行，三四十轮后按 seq asc 取第一页就只剩早期消息，
      切会话/补拉都看不到最新一轮；
    - ``before_seq``：只返回 seq < before_seq 的消息（向上翻页加载更早消息）；
    - ``roles``：逗号分隔的角色白名单（如 ``user,assistant``），total 按过滤后计数。
    """
    _get_session(db, session_id)
    q = select(AgentMessage).where(
        AgentMessage.session_id == session_id, AgentMessage.seq > after_seq
    )
    role_list = [r.strip() for r in (roles or "").split(",") if r.strip()]
    if role_list:
        q = q.where(AgentMessage.role.in_(role_list))
    if before_seq is not None:
        q = q.where(AgentMessage.seq < before_seq)
    total = db.scalar(select(func.count()).select_from(q.subquery())) or 0
    if latest:
        rows = (
            db.scalars(q.order_by(AgentMessage.seq.desc()).limit(page_size))
            .unique()
            .all()
        )
        items = list(reversed(rows))
    else:
        items = (
            db.scalars(
                q.order_by(AgentMessage.seq.asc())
                .offset((page - 1) * page_size)
                .limit(page_size)
            )
            .unique()
            .all()
        )
    return {
        "items": [AgentMessageOut.model_validate(m).model_dump(mode="json") for m in items],
        "total": int(total),
        "page": page,
        "page_size": page_size,
    }


class ApprovalResolveRequest(BaseModel):
    """审批裁决请求。"""

    approve: bool = Field(description="true 批准 / false 拒绝")
    comment: str | None = Field(default=None, max_length=500, description="可选：审批意见")


def _confirmation_out(c: AgentConfirmation) -> dict:
    """审批记录对外结构（不含内部任务详情）。"""
    return {
        "confirmation_id": c.id,
        "task_id": c.task_id,
        "tool_name": c.tool_name,
        "args": c.args,
        "status": c.status,
        "comment": c.comment,
        "created_at": c.created_at.isoformat() if c.created_at else None,
    }


def _confirmation_in_session(
    db: Session, session_id: str, confirmation_id: str
) -> AgentConfirmation:
    """校验审批记录存在且属于该会话，防止跨会话操作他人审批。"""
    confirmation = db.get(AgentConfirmation, confirmation_id)
    if confirmation is None:
        raise biz_error(code="confirmation_not_found", http=404, message="审批记录不存在")
    task = db.get(AgentTask, confirmation.task_id)
    if task is None or task.session_id != session_id:
        raise biz_error(code="confirmation_not_found", http=404, message="审批记录不属于该会话")
    return confirmation


@router.get("/{session_id}/approvals")
def list_approvals(session_id: str, db: Session = Depends(get_db)) -> dict:
    """会话内待审批的生成申请（供审批面板展示）。"""
    _get_session(db, session_id)
    from app.services.approvals import list_pending

    items = [_confirmation_out(c) for c in list_pending(db, session_id)]
    return {"items": items, "count": len(items)}


@router.post("/{session_id}/approvals/{confirmation_id}/resolve")
def resolve_approval(
    session_id: str,
    confirmation_id: str,
    payload: ApprovalResolveRequest,
    db: Session = Depends(get_db),
) -> dict:
    """裁决审批：批准或拒绝。仅处理待审记录，重复裁决返回 409。

    批准本身不触发生成：执行需再调 execute 接口，审批与执行严格分离。
    """
    s = _get_session(db, session_id)
    if s.status == "archived":
        raise biz_error(code="session_archived", http=409, message="会话已归档，不能审批")
    from app.services.approvals import resolve_confirmation

    _confirmation_in_session(db, session_id, confirmation_id)
    resolved = resolve_confirmation(
        db, confirmation_id=confirmation_id, approve=payload.approve, comment=payload.comment
    )
    return _confirmation_out(resolved)


def _complete_approval_task(db: Session, confirmation) -> None:
    """C5：审批执行成功后关闭承载它的 AgentTask，审批面板随之清理。"""
    if confirmation is None or not confirmation.task_id:
        return
    from app.models.agent import AgentTask
    from app.services.parent_agent import complete_task

    task = db.get(AgentTask, confirmation.task_id)
    if task is None or task.status in ("completed", "cancelled", "failed"):
        return
    # 状态机不允许时保持原状态，不影响本次执行结果
    complete_task(db, task, "审批已执行完成")


@router.post("/{session_id}/approvals/{confirmation_id}/execute")
def execute_approval(
    session_id: str,
    confirmation_id: str,
    db: Session = Depends(get_db),
) -> dict:
    """执行已批准的生成申请：创建任务并入队（幂等，重复调用复用同一任务）。"""
    s = _get_session(db, session_id)
    if s.status == "archived":
        raise biz_error(code="session_archived", http=409, message="会话已归档，不能执行")
    from app.services.agent_tools import execute_tool
    from app.services.pipeline_tools import PIPELINE_TOOL_REGISTRY, execute_pipeline_tool
    from app.services.regen_tools import REGEN_TOOL_REGISTRY, execute_regen_tool

    _confirmation_in_session(db, session_id, confirmation_id)
    confirmation = db.get(AgentConfirmation, confirmation_id)
    if confirmation is None:
        raise biz_error(
            code="confirmation_not_found", http=404, message="审批记录不存在"
        )
    # FX4：统一状态门禁。改造前流程工具/返工工具分支直接传 approved=True，
    # 待审或已拒绝的申请也能执行；现在任何工具都不能绕过审批状态。
    if confirmation.status != "approved":
        raise biz_error(
            code="approval_required",
            http=409,
            message=f"该审批当前状态为 {confirmation.status}，不能执行",
            status=confirmation.status,
        )
    # FX4：原子认领，同一审批最多一次实际执行（合成/导出等非幂等工具必须）。
    # 认领单独提交：后续工具写入失败回滚不会把认领一起撤掉。
    from sqlalchemy import update

    _claim = db.execute(
        update(AgentConfirmation)
        .where(
            AgentConfirmation.id == confirmation_id,
            AgentConfirmation.status == "approved",
            AgentConfirmation.executed_at.is_(None),
        )
        .values(executed_at=datetime.now())
    )
    _claimed = int(_claim.rowcount or 0)
    db.commit()
    db.refresh(confirmation)
    if not _claimed:
        _prev = confirmation.execution_ref or {}
        if _prev:
            # 已执行过：回放上次结果，不再调用工具。
            # 保留原有的 reused 语义（老客户端按它判断「复用」），并附加 replayed。
            _replay = dict(_prev)
            if "reused" in _replay:
                _replay["reused"] = True
            return {
                "confirmation_id": confirmation_id,
                "verified": True,
                "replayed": True,
                **_replay,
            }
        raise biz_error(
            code="approval_executing",
            http=409,
            message="该审批正在执行中，请稍候",
        )
    # 流程工具（合成/导出等）：批准后经流程工具执行通道执行（含状态机门禁）
    if confirmation is not None and confirmation.tool_name in PIPELINE_TOOL_REGISTRY:
        result = execute_pipeline_tool(db, confirmation.tool_name, approved=True, **(confirmation.args or {}))
    elif confirmation is not None and confirmation.tool_name in (
        "run_voice_clone",
        "run_custom_voice",
        "run_style_update",
    ):
        result = execute_tool(db, confirmation.tool_name, approved=True, confirmation_id=confirmation_id)
    # 系列工具（Phase C）：仅 render_series_assets 走审批，其余系列工具免审批直调
    elif confirmation is not None and confirmation.tool_name == "render_series_assets":
        from app.services import series_tools as _series_tools

        result = _series_tools.execute_series_tool(
            db, confirmation.tool_name, approved=True, confirmation_id=confirmation_id
        )
    # 返工工具（重新生成等）：批准后经返工工具执行通道执行（含状态机门禁）
    elif confirmation is not None and confirmation.tool_name in REGEN_TOOL_REGISTRY:
        result = execute_regen_tool(db, confirmation.tool_name, approved=True, **(confirmation.args or {}))
    else:
        result = execute_tool(db, "run_generate", approved=True, confirmation_id=confirmation_id)
    from app.services.execution_manager import apply_confirmation_execution

    _approval_project_id = (confirmation.args or {}).get("project_id") if confirmation else None
    if not result.ok:
        # C5：把失败结果同步到绑定的 Runtime 步骤，避免恢复时重复执行
        apply_confirmation_execution(
            db,
            confirmation_id=confirmation_id,
            ok=False,
            error_code=result.error_code,
            error_message=result.error_message,
            session_id=session_id,
            project_id=_approval_project_id,
        )
        # FX4：执行失败要放开认领，允许人工重试（否则这条审批永久卡在「执行中」）
        db.execute(
            update(AgentConfirmation)
            .where(AgentConfirmation.id == confirmation_id)
            .values(executed_at=None)
        )
        db.commit()
        http = 409 if result.error_code == "approval_required" else 400
        raise biz_error(
            code=result.error_code or "tool_internal_error",
            http=http,
            message=result.error_message or "执行生成失败",
        )
    # Execution Verifier（意图识别改造 Phase 3）：不信任工具返回成功消息，
    # 异步 Job 类结果（含 job_id）确定性验证库中真实 Job（存在/状态合法/项目归属），
    # 同步状态变更类结果（create_project/save_script 等）直接透传不误报
    from app.services.execution_verifier import verify_execution_result

    verification = verify_execution_result(
        db,
        result.data,
        expected_project_id=(confirmation.args or {}).get("project_id") if confirmation else None,
    )
    if not verification.verified:
        raise biz_error(
            code=verification.reason_code or "verification_failed",
            http=500,
            message=verification.message or "执行结果验证失败",
        )
    # C5：审批执行结果回写 Runtime 步骤（合成/导出等非幂等工具只执行一次）
    apply_confirmation_execution(
        db,
        confirmation_id=confirmation_id,
        data=result.data if isinstance(result.data, dict) else {},
        session_id=session_id,
        project_id=_approval_project_id,
    )
    # 对话进度：合成/导出审批执行后补一张任务卡片，
    # 否则导演台只有审批记录和最终产物，看不到执行过程
    _exec_task_id = (result.data or {}).get("task_id") if isinstance(result.data, dict) else None
    if _exec_task_id:
        from app.models.task import Task as TaskModel
        from app.services.task_orchestrator import write_task_card_message

        _exec_task = db.get(TaskModel, _exec_task_id)
        if _exec_task is not None and _exec_task.session_id == session_id:
            write_task_card_message(
                db,
                session_id=session_id,
                project_id=_exec_task.project_id,
                task=_exec_task,
                content=(
                    f"已开始「{_exec_task.title}」，进度见下方任务卡片；"
                    "完成后结果会直接回写到本对话。"
                ),
            )
    _complete_approval_task(db, confirmation)
    # FX4：记录执行结果，重复执行请求直接回放这份数据（不再调用工具）。
    # run_generate 分支沿用自身幂等键，这里也写同样两列，保证口径一致。
    _execution_body = {
        "verified": True,
        "job_status": verification.job_status,
        **(result.data or {}),
    }
    confirmation.execution_ref = _execution_body
    confirmation.executed_at = confirmation.executed_at or datetime.now()
    db.commit()
    return {
        "confirmation_id": confirmation_id,
        "replayed": False,
        **_execution_body,
    }


class ReviewResolveRequest(BaseModel):
    '''业务对象审核裁决请求（前端按钮提交）。'''

    action: str = Field(description='approve / reject / revise / defer')
    comment: str | None = Field(default=None, max_length=2000, description='可选：修改意见')


@router.get('/{session_id}/reviews')
def list_reviews(session_id: str, db: Session = Depends(get_db)) -> dict:
    '''会话内确认事项（审核卡片）：按版本返回，刷新页面后仍可重建。'''
    _get_session(db, session_id)
    from app.services.review_confirmation import list_reviews as _list_reviews, to_card

    items = [to_card(c) for c in _list_reviews(db, session_id)]
    return {'items': items, 'count': len(items)}


@router.post('/{session_id}/reviews/{confirmation_id}/resolve')
def resolve_review(
    session_id: str,
    confirmation_id: str,
    payload: ReviewResolveRequest,
    db: Session = Depends(get_db),
) -> dict:
    '''裁决业务对象审核：通过 / 不通过 / 修改意见 / 暂缓。

    - 裁决结果写回业务数据（项目剧本审核状态）并落审计消息；
    - 仅处理 pending，重复裁决返回 409（幂等保护）；
    - 拒绝 / 修改后由后端门禁阻断依赖审核通过的后续任务。
    '''
    s = _get_session(db, session_id)
    if s.status == 'archived':
        raise biz_error(code='session_archived', http=409, message='会话已归档，不能审核')
    from app.services import review_confirmation as rc

    confirmation = db.get(AgentConfirmation, confirmation_id)
    if confirmation is None or confirmation.session_id != session_id:
        raise biz_error(code='confirmation_not_found', http=404, message='确认事项不存在')
    if confirmation.status != rc.STATUS_PENDING:
        raise biz_error(
            code='confirmation_already_resolved',
            http=409,
            message=f'该确认事项已处理（{confirmation.status}），不能重复裁决',
        )
    action = (payload.action or '').strip()
    if action not in rc.EXTENDED_RESOLUTION_STATUS:
        raise biz_error(
            code='invalid_resolution',
            http=400,
            message='action 须为 approve / reject / revise / defer / regenerate / cancel / overwrite 之一',
        )
    # P26：resolve 不再自行提交事务，由调用方统一提交；
    # 审计消息已由 append_session_message 取号并发 session.message.created。
    # P25：按钮路径与文字路径共用 PendingResolver，避免两条路径的后续推进漂移；
    # P26：裁决不自行提交事务，由本端点统一提交；审计消息由 rc.resolve 内的
    # append_session_message 取号并发 session.message.created。
    from app.services.chat.pending_resolver import pending_resolver
    result = pending_resolver.apply(
        db,
        s,
        confirmation,
        action=action,
        comment=payload.comment,
        user_response=payload.comment or action,
        matched_by='button',
    )
    # P27：按钮路径同样写助手可读结果并发事件，点按钮后对话里能看到
    # 裁决结论与下一步指引（与文字路径的消息结构保持一致）
    from app.services.chat.messages import append_session_message
    assistant_msg = append_session_message(
        db,
        session_id,
        role='assistant',
        content=result.reply,
        payload=_build_assistant_payload(dict(result.payload or {})),
        session=s,
        emit_event=True,
    )
    db.commit()
    db.refresh(assistant_msg)
    # 修改类动作会重开一张新卡，此时返回新卡；其余返回本次被裁决的卡
    card = (result.payload or {}).get('confirmation') or rc.to_card(confirmation)
    return {
        **card,
        'reply': result.reply,
        'assistant_message_id': assistant_msg.id,
    }


# 制作阶段 → 下一步指引（derive_progress 的 current_stage 映射；
# 生成请求定位不到目标时按项目实际阶段引导，让 Agent 成为流程向导）
_STAGE_GUIDANCE = {
    "estimate": "项目还没有进入分析阶段：请先在剧本页保存剧本（也可用剧本创作辅助生成），再发起剧本一体化分析，解析出场景、镜头与资产定义。",
    "select_range": "剧本已保存但尚未分析：请先发起剧本一体化分析，解析出镜头后再生成。",
    "parse": "剧本分析尚未产出镜头：请先完成剧本分析（或等待进行中的分析任务完成）。",
    "characters": "项目还有角色缺少定妆图：请先在资产库生成角色定妆图（对话中给出角色 ID，chr_ 开头，即可提交生成申请）。",
    "scenes": "项目还有场景缺少基准图：请先在资产库生成场景基准图（对话中给出场景 ID，scn_ 开头，即可提交生成申请）。",
    "assets_review": "公共资产已生成完成，可直接生成分镜图（阶段人工审核已取消）。",
    "keyframes": "项目还有分镜图未生成：可以先对我说『为第 N 镜生成关键帧』（或给出镜头 ID，sht_ 开头）生成分镜图，全部出图后即可生成视频。",
    "clips": "分镜图已就绪：可以直接对我说『为第 N 镜生成视频』，或给出镜头 ID（sht_ 开头）。",
    "audio": "视频已生成，还有对白/旁白镜头缺少音频：可对我说『为第 N 镜生成配音』。",
    "compose": "镜头产物已就绪：可到合成页进行成片合成。",
    "export": "合成已完成：可到导出页导出成片。",
    "done": "项目制作流程已完成。",
}


def _stage_guidance(db: Session, project_id: str) -> str:
    """按项目当前制作阶段返回下一步指引（阶段取 derive_progress，不另行判定）。"""
    from app.models import Project
    from app.services.progress import derive_progress

    project = db.get(Project, project_id)
    if project is None:
        return ""
    _total, _done, stage = derive_progress(db, project)
    return _STAGE_GUIDANCE.get(stage, "")


# ── 公共资产批量生成（对话即授权） ──
# 资产页的批量生成只差「点按钮」这一步：用户在对话里明确说「全部生成」即为授权，
# 这里直接建审批记录（留痕）→ 自动批准 → 入队，避免再让用户去右栏逐条点执行。
_BATCH_ASSET_WORD_RE = re.compile(
    r"(全部|所有|全都|都|一键|批量|一起|继续|接着|剩下|剩余|还差|缺的|缺失|未生成|没生成)"
)
_ASSET_GEN_ACTION_RE = re.compile(r"(生成|出图|画|制作|补全|补齐|补上)")
# 分镜/视频/音频/合成导出不走公共资产批量；返工类（重新生成）也不在此拦截
_BATCH_ASSET_EXCLUDE_RE = re.compile(
    r"(分镜|镜头|视频|片段|合成|导出|音频|配音|音乐|重新|重做|重绘|重跑)"
)


def _is_batch_asset_request(text: str) -> bool:
    """判断是否为「把角色/场景/道具资产全部（或剩余部分）生成」的请求。"""
    t = text or ""
    return bool(
        _BATCH_ASSET_WORD_RE.search(t)
        and _ASSET_GEN_ACTION_RE.search(t)
        and not _BATCH_ASSET_EXCLUDE_RE.search(t)
    )


_ENTITY_ID_RE = re.compile(r"\b(?:chr|scn|prp)_[0-9A-Za-z]+\b")
# 只说「继续/接着来」：若有缺失资产且没有进行中的目标，视为继续补齐资产
_CONTINUE_ONLY_RE = re.compile(
    r"^\s*(好的[，,]?\s*)?(继续|接着来|继续吧|接着|开始吧)\s*[。！!]?\s*$"
)
# 简短生成指令（「生成图片」「生成」「生成场景基准图」）：仅在项目还停在
# 角色/场景资产业务阶段时接管，避免把分镜阶段的「生成图片」误判成公共资产。
_SIMPLE_GEN_RE = re.compile(
    r"^(生成|出图|开始生成|生成图片|生成资产|生成资产图|生成吧|生成一下|做图|"
    r"(生成|出图)(角色|场景|道具)?(定妆图|基准图|锚定图|资产图|图片|图)?)$"
)


def _is_simple_asset_request(text: str) -> bool:
    t = re.sub(r"[\s，。！!、,.]", "", text or "")
    t = re.sub(r"^(好的|请|帮我|麻烦|现在|立即|马上)+", "", t)
    if _BATCH_ASSET_EXCLUDE_RE.search(t):
        return False
    return bool(_SIMPLE_GEN_RE.match(t))


def _is_entity_generate_request(text: str) -> bool:
    """消息里带明确实体 ID 且要求生成（不依赖意图模型的澄清判定）。"""
    t = text or ""
    return bool(_ENTITY_ID_RE.search(t) and _ASSET_GEN_ACTION_RE.search(t))


def _missing_public_entities(
    db: Session, project_id: str, targets: set[str] | None = None
) -> list[tuple[str, str, str]]:
    """尚未生成当前图的公共资产：返回 [(target, entity_id, name)]，与资产页统计口径一致。"""
    items: list[tuple[str, str, str]] = []
    if targets is None or "character" in targets:
        for c in db.query(Character).filter(Character.project_id == project_id).all():
            if not c.portrait_asset_id:
                items.append(("character", c.id, c.name))
    if targets is None or "scene" in targets:
        for s in db.query(Scene).filter(Scene.project_id == project_id).all():
            if not s.baseline_asset_id:
                items.append(("scene", s.id, s.title))
    if targets is None or "prop" in targets:
        for p in db.query(Prop).filter(Prop.project_id == project_id).all():
            if not p.anchor_asset_id:
                items.append(("prop", p.id, p.name))
    return items


def _batch_asset_targets(text: str) -> set[str] | None:
    """按消息里点名的资产类型收窄批量范围；未点名时返回 None（全部类型）。"""
    targets: set[str] = set()
    if re.search(r"定妆|角色", text):
        targets.add("character")
    if re.search(r"基准|场景", text):
        targets.add("scene")
    if re.search(r"锚定|道具", text):
        targets.add("prop")
    return targets or None


def _inflight_public_entity_ids(db: Session, project_id: str) -> set[str]:
    """已有在途公共资产生成任务的实体 ID（避免重复入队）。"""
    ids: set[str] = set()
    jobs = (
        db.query(Job)
        .filter(
            Job.project_id == project_id,
            Job.job_type == "generate_keyframe",
            Job.shot_id.is_(None),
            Job.status.in_(("queued", "running")),
        )
        .all()
    )
    for job in jobs:
        params = job.params or {}
        for key in ("__character_id__", "__scene_id__", "__prop_id__"):
            if params.get(key):
                ids.add(str(params[key]))
    return ids


def _inflight_shot_job(db: Session, shot_id: str, job_type: str) -> Job | None:
    """某镜头指定 job_type 的在途（queued/running）生成任务；无则 None。"""
    return (
        db.query(Job)
        .filter(
            Job.shot_id == shot_id,
            Job.job_type == job_type,
            Job.status.in_(("queued", "running")),
        )
        .order_by(Job.created_at.desc())
        .first()
    )


def _approve_and_run_generate(db: Session, confirmation_id: str, comment: str):
    """对话即授权：审批记录留痕后立即放行并入队（与随手生成同一纪律）。

    执行失败时把审批记录从 approved 补偿为 execution_failed（计划 Q8），
    避免「已批准但没有真实任务」的脏状态；调用方据返回值提示用户重试。
    """
    from app.services import approvals
    from app.services.agent_tools import execute_tool

    approvals.resolve_confirmation(
        db, confirmation_id=confirmation_id, approve=True, comment=comment
    )
    result = execute_tool(db, "run_generate", approved=True, confirmation_id=confirmation_id)
    if not result.ok:
        approvals.mark_task_execution_failed(
            db,
            confirmation_id,
            result.error_message or result.error_code or "执行失败",
        )
    return result


def _approve_and_run_voice(
    db: Session,
    confirmation_id: str,
    comment: str,
    *,
    tool_name: str = "run_voice_clone",
):
    """音色配置的「对话即授权」：审批记录留痕后立即执行（计划 Q1：公共资产口径自动放行）。"""
    from app.services import approvals
    from app.services.agent_tools import execute_tool

    approvals.resolve_confirmation(
        db, confirmation_id=confirmation_id, approve=True, comment=comment
    )
    result = execute_tool(db, tool_name, approved=True, confirmation_id=confirmation_id)
    if not result.ok:
        approvals.mark_task_execution_failed(
            db,
            confirmation_id,
            result.error_message or result.error_code or "执行失败",
        )
    return result


def _try_batch_generate_assets(
    db: Session, session: AgentSession, session_id: str, text: str
) -> tuple[str, dict] | None:
    """对话内「全部生成」：为缺失的公共资产逐个建任务并立即入队。"""
    if not session.project_id:
        return None
    continue_only = bool(_CONTINUE_ONLY_RE.match(text or ""))
    simple_only = _is_simple_asset_request(text)
    if not _is_batch_asset_request(text) and not continue_only and not simple_only:
        return None
    if simple_only:
        # 只有项目仍停留在公共资产阶段（角色/场景）时才把「生成图片」当作资产图
        from app.services.progress import derive_progress

        project = db.get(Project, session.project_id)
        if project is None:
            return None
        stage = derive_progress(db, project)[2]
        if stage not in ("characters", "scenes"):
            return None
    if continue_only:
        # 有进行中的目标时「继续」应交给目标运行时，不能当成资产补生成
        active_goal = (
            db.query(AgentGoal)
            .filter(
                AgentGoal.session_id == session.id,
                AgentGoal.status.in_(("active", "pending", "running", "waiting_approval")),
            )
            .first()
        )
        if active_goal is not None:
            return None
    project_id = session.project_id
    missing = _missing_public_entities(db, project_id, _batch_asset_targets(text))
    inflight = _inflight_public_entity_ids(db, project_id)
    todo = [item for item in missing if item[1] not in inflight]
    if not todo:
        if inflight:
            names = "、".join(name for _, eid, name in missing if eid in inflight)
            return (
                f"以下资产正在生成中：{names}。完成后图片会直接回写到本对话。",
                {"ok": True, "auto_generate": True, "job_ids": [], "inflight": True},
            )
        # 没有待生成资产时不接管：用户可能在说分镜/视频等其它「全部生成」
        return None

    from app.services.agent_tools import execute_tool

    started: list[dict] = []
    failed: list[str] = []
    execution_failed = False
    for target, entity_id, name in todo:
        created = execute_tool(
            db,
            "request_generate",
            session_id=session_id,
            project_id=project_id,
            entity_id=entity_id,
            target=target,
        )
        if not created.ok:
            failed.append(f"{name}（{created.error_message}）")
            continue
        confirmation_id = (created.data or {}).get("confirmation_id")
        if not confirmation_id:
            failed.append(f"{name}（缺少审批编号）")
            continue
        try:
            executed = _approve_and_run_generate(
                db, confirmation_id, "用户在对话中要求生成全部资产，视为授权"
            )
        except Exception as exc:  # noqa: BLE001 - 单项失败不影响其余资产
            failed.append(f"{name}（{exc}）")
            continue
        if not executed.ok:
            execution_failed = True
            failed.append(f"{name}（已批准但执行失败：{executed.error_message or executed.error_code}）")
            continue
        started.append(
            {
                "entity_id": entity_id,
                "name": name,
                "target": target,
                "job_id": (executed.data or {}).get("job_id"),
                "task_id": (executed.data or {}).get("task_id"),
            }
        )

    names = "、".join(item["name"] for item in started)
    if started:
        reply = (
            f"已开始生成 {len(started)} 项资产：{names}。\n"
            "任务已入队，进度会显示在任务卡片和资产页；生成完成后图片会直接回写到本对话。"
        )
    else:
        reply = "本次资产生成没有成功入队。"
    if failed:
        reply += "\n以下项目提交失败：" + "；".join(failed) + "。"
    if execution_failed:
        reply += "\n已批准但执行失败的审批已标记为 execution_failed，可重新说『重试』再试一次。"
    return reply, {
        "ok": bool(started),
        "auto_generate": True,
        "job_ids": [item["job_id"] for item in started if item.get("job_id")],
        "task_ids": [item["task_id"] for item in started if item.get("task_id")],
        "started": started,
        "failed": failed,
        "execution_failed": execution_failed,
    }


def _task_cards_for(task_ids: list[str], db: Session) -> list[dict]:
    """批量生成的初始任务卡片（前端按 task_cards 逐个渲染，SSE 事件驱动进度）。"""
    from app.models.task import Task
    from app.services import task_orchestrator

    cards: list[dict] = []
    for task_id in task_ids:
        task = db.get(Task, task_id)
        if task is not None:
            cards.append(task_orchestrator.task_payload(db, task))
    return cards


# ── 镜头批量生成（分镜图/分镜视频） ──
_KEYFRAME_WORDS_RE = re.compile(r"(分镜图|分镜画面|镜头图|镜头画面|关键帧|故事板)")
_CLIP_WORDS_RE = re.compile(r"(分镜视频|镜头视频|视频片段|生成视频|出视频|生成片段)")
# 指定了单个镜头（第 3 镜 / sht_xxx / 3 号镜头）时走既有单镜申请与审批链路，
# 批量直生成只接管「全部/剩余/未指定镜头」的请求。
_SPECIFIC_SHOT_RE = re.compile(r"(第\s*\d+\s*镜|sht_[0-9A-Za-z]+|\d+\s*号镜头)")


def _resolve_shot_target(text: str, stage: str) -> str | None:
    """从消息与当前阶段判断要批量生成分镜图还是分镜视频。"""
    t = text or ""
    # 只有「生成类动作」才接管：单纯提到分镜图（如「做完这个项目的分镜图」）
    # 是目标型请求，交给既有意图/Agent Runtime 规划，不能被理解成立即批量生成。
    has_action = bool(_ASSET_GEN_ACTION_RE.search(t)) or bool(_CONTINUE_ONLY_RE.match(t))
    if _CLIP_WORDS_RE.search(t):
        return "clip" if has_action else None
    if _KEYFRAME_WORDS_RE.search(t):
        return "keyframe" if has_action else None
    # 未点名类型（「生成图片」「全部生成」「继续」）：按项目当前阶段推断。
    # 「生成图片」只对应分镜图，不能当成视频；批量/继续才按阶段取图或视频。
    if _is_simple_asset_request(t):
        return "keyframe" if stage == "keyframes" else None
    if _is_batch_asset_request(t) or _CONTINUE_ONLY_RE.match(t):
        if stage == "keyframes":
            return "keyframe"
        if stage == "clips":
            return "clip"
    return None


def _missing_shots(db: Session, project_id: str, target: str) -> list[Shot]:
    """缺少当前有效产物的镜头（按集/镜号排序）；生成视频时跳过没有分镜图的镜头。"""
    from app.services.progress import _shot_has_current_asset

    shots = (
        db.query(Shot)
        .join(Scene, Shot.scene_id == Scene.id)
        .filter(Scene.project_id == project_id)
        .order_by(Shot.episode, Shot.seq)
        .all()
    )
    missing: list[Shot] = []
    for shot in shots:
        if _shot_has_current_asset(db, shot.id, target):
            continue
        if target == "clip" and not _shot_has_current_asset(db, shot.id, "keyframe"):
            continue
        missing.append(shot)
    return missing


def _try_batch_generate_shots(
    db: Session, session: AgentSession, session_id: str, text: str
) -> tuple[str, dict] | None:
    """对话内「生成全部分镜图/视频」：为缺失镜头逐个建任务并立即入队。"""
    if not session.project_id:
        return None
    if _SPECIFIC_SHOT_RE.search(text or ""):
        return None
    from app.services.progress import derive_progress

    project = db.get(Project, session.project_id)
    if project is None:
        return None
    stage = derive_progress(db, project)[2]
    target = _resolve_shot_target(text, stage)
    if target is None:
        return None
    missing = _missing_shots(db, project.id, target)
    if not missing:
        return None

    # 镜头级在途去重（计划 Q9）：已有队列中/生成中任务的目标直接复用，不再建申请
    job_type = f"generate_{target}"
    inflight_shots: list[tuple[Shot, Job]] = []
    todo_shots: list[Shot] = []
    for shot in missing:
        inflight_job = _inflight_shot_job(db, shot.id, job_type)
        if inflight_job is not None:
            inflight_shots.append((shot, inflight_job))
        else:
            todo_shots.append(shot)
    if not todo_shots:
        if inflight_shots:
            names = "、".join(f"第{shot.seq}镜" for shot, _job in inflight_shots)
            return (
                f"以下镜头正在生成中：{names}。已复用已有任务，未重复提交；"
                "完成后结果会直接回写到本对话。",
                {
                    "ok": True,
                    "auto_generate": True,
                    "inflight": True,
                    "target": target,
                    "job_ids": [job.id for _shot, job in inflight_shots],
                },
            )
        return None
    missing = todo_shots

    from app.services.agent_tools import execute_tool

    started: list[dict] = []
    failed: list[str] = []
    execution_failed = False
    for shot in missing:
        label = f"第{shot.seq}镜"
        created = execute_tool(
            db,
            "request_generate",
            session_id=session_id,
            project_id=project.id,
            shot_id=shot.id,
            target=target,
        )
        if not created.ok:
            failed.append(f"{label}（{created.error_message}）")
            continue
        confirmation_id = (created.data or {}).get("confirmation_id")
        if not confirmation_id:
            failed.append(f"{label}（缺少审批编号）")
            continue
        try:
            executed = _approve_and_run_generate(
                db, confirmation_id, "用户在对话中要求生成全部镜头产物，视为授权"
            )
        except Exception as exc:  # noqa: BLE001 - 单项失败不影响其余镜头
            failed.append(f"{label}（{exc}）")
            continue
        if not executed.ok:
            execution_failed = True
            failed.append(f"{label}（已批准但执行失败：{executed.error_message or executed.error_code}）")
            continue
        started.append(
            {
                "shot_id": shot.id,
                "name": label,
                "job_id": (executed.data or {}).get("job_id"),
                "task_id": (executed.data or {}).get("task_id"),
            }
        )

    if not started:
        reply = "分镜生成未能入队：" + "；".join(failed[:3]) + "。"
        if execution_failed:
            reply += "\n执行失败的审批已标记为 execution_failed，可重新说『重试』再试一次。"
        return (
            reply,
            {
                "ok": False,
                "auto_generate": True,
                "target": target,
                "failed": failed,
                "execution_failed": execution_failed,
            },
        )
    kind = "分镜视频" if target == "clip" else "分镜图"
    names = "、".join(item["name"] for item in started)
    reply = (
        f"已开始生成 {len(started)} 个镜头的{kind}：{names}。\n"
        "任务已入队，进度会显示在任务卡片；每张生成完成后图片会直接回写到本对话。"
    )
    if failed:
        reply += "\n以下镜头提交失败：" + "；".join(failed) + "。"
    if execution_failed:
        reply += "\n已批准但执行失败的审批已标记为 execution_failed，可重新说『重试』再试一次。"
    payload = {
        "ok": True,
        "auto_generate": True,
        "target": target,
        "job_ids": [item["job_id"] for item in started if item.get("job_id")],
        "task_ids": [item["task_id"] for item in started if item.get("task_id")],
        "started": started,
        "failed": failed,
    }
    if inflight_shots:
        payload["inflight"] = [
            {"shot_id": shot.id, "job_id": job.id} for shot, job in inflight_shots
        ]
    return reply, payload


def _try_create_generate_approval(
    db: Session, session: AgentSession, session_id: str, text: str
) -> tuple[str, dict | None]:
    """把对话中的生成请求落地为任务或审批申请。

    公共资产（角色/场景/道具）：用户明确要求即为授权，建审批记录后立即自动批准并入队
    （与随手生成同一纪律，进度回写任务卡片与资产页）；
    「全部生成」会批量补齐所有缺失的公共资产图。
    镜头目标：消息明确给出镜头标识（sht_ ID 或『第 N 镜』）时创建申请；
    定位不到时返回 (None, None) 交回主流程回落主对话，由大模型结合项目上下文兜底
    （规则不兜底：不猜测目标，猜错会生成错对象，浪费算力与成本）。
    """
    from app.services.agent_tools import execute_tool
    from app.services.generate_intent import resolve_entity, resolve_shot, resolve_target

    if not session.project_id:
        # A 方案（2026-11-25）：明确的出图请求落到全局草稿项目「随手生成」，直接出图。
        # 视频/音频依赖剧本、镜头与阶段门禁，仍要求关联正式项目；
        # 普通问答/闲聊不建项目（只有明确生成意图才会走到这里）。
        from app.services.quickgen import try_quick_image

        quick = try_quick_image(db, session, text)
        if quick is not None:
            return quick
        # 非出图请求（视频/音频/笼统描述）：如实说明阻塞原因，不越权代建正式项目
        return (
            "当前会话还没有关联项目，暂时无法提交生成申请。\n"
            "您可以：\n"
            "1. 告诉我您想创建的项目名称，我帮您创建新项目（名称需您明确提供）；\n"
            "2. 或在右侧把本会话关联到已有项目。\n"
            "（如果只是想要一张图看看效果，可以直接说「生成一张 XX 的图片」，"
            "我会放进草稿项目「随手生成」。）",
            {"ok": False, "error_code": "no_project", "requires_project": True},
        )

    # 批量资产：「全部生成/一键生成全部资产」直接入队，不再让用户去右栏逐条点执行
    batch = _try_batch_generate_assets(db, session, session_id, text)
    if batch is not None:
        return batch

    # 实体目标优先：消息中给出明确的实体 ID（chr_/scn_/prp_）时按公共资产生成处理
    entity, entity_target, entity_reason = resolve_entity(db, session.project_id, text)
    if entity is not None:
        result = execute_tool(
            db,
            "request_generate",
            session_id=session_id,
            project_id=session.project_id,
            entity_id=entity.id,
            target=entity_target,
        )
        if not result.ok:
            return f"生成申请提交失败：{result.error_message}", {
                "ok": False,
                "error_code": result.error_code,
            }
        data = result.data or {}
        confirmation_id = data.get("confirmation_id")
        if not confirmation_id:
            return "生成申请提交失败：缺少审批编号", {"ok": False, "error_code": "missing_confirmation"}
        executed = _approve_and_run_generate(
            db, confirmation_id, "用户在对话中明确要求生成该资产，视为授权"
        )
        if not executed.ok:
            reason = executed.error_message or executed.error_code or "执行失败"
            return (
                f"已批准但执行失败：{reason}。审批记录已标记为 execution_failed，"
                "你可以说『重试』再试一次。",
                {
                    "ok": False,
                    "error_code": executed.error_code,
                    "execution_failed": True,
                },
            )
        job_id = (executed.data or {}).get("job_id")
        task_id = (executed.data or {}).get("task_id")
        reply = (
            f"已开始生成 {entity_target} 公共资产（{entity.name}），任务 {job_id} 已入队；"
            "进度会显示在任务卡片，完成后图片直接回写到本对话。"
        )
        # auto_generate=True 让调用方把父任务置完成并把 job 阶段挂到任务卡片上
        return reply, {
            "ok": True,
            **data,
            "auto_generate": True,
            "job_id": job_id,
            "task_ids": [task_id] if task_id else [],
        }
    if entity_reason in ("entity_not_found", "entity_not_in_project"):
        # 实体定位不到：不落固定文案，回落主对话由大模型结合上下文兜底
        return None, None

    shot, reason = resolve_shot(db, session.project_id, text)
    if shot is None:
        # 镜头定位不到（未指定/不存在/不属于项目/歧义）：不落固定文案，
        # 回落主对话由大模型结合项目上下文给出可选项（规则不兜底）
        return None, None

    target = resolve_target(text)
    # 镜头级在途去重（计划 Q9）：命中在途任务直接回复并复用，不重复创建审批记录
    inflight_job = _inflight_shot_job(db, shot.id, f"generate_{target}")
    if inflight_job is not None:
        return (
            f"该镜头正在生成中（{target} · 镜头 {shot.id}，任务 {inflight_job.id}，"
            f"状态 {inflight_job.status}），已复用已有任务，未重复创建审批申请；"
            "完成后结果会直接回写到本对话。",
            {
                "ok": True,
                "inflight": True,
                "auto_generate": True,
                "job_id": inflight_job.id,
                "job_ids": [inflight_job.id],
                "job_status": inflight_job.status,
                "shot_id": shot.id,
                "target": target,
            },
        )
    result = execute_tool(
        db,
        "request_generate",
        session_id=session_id,
        project_id=session.project_id,
        shot_id=shot.id,
        target=target,
    )
    if not result.ok:
        return f"生成申请提交失败：{result.error_message}", {
            "ok": False,
            "error_code": result.error_code,
        }

    data = result.data or {}
    reply = (
        f"已提交生成申请（{target} · 镜头 {shot.id}），审批编号 {data.get('confirmation_id')}。"
        "请在右侧『待审批生成』中批准后点执行，任务才会真正创建；我不会在对话中直接触发生成。"
    )
    return reply, {"ok": True, **data}


def _try_style_update_request(db, session, session_id: str, content: str):
    """Phase B：项目风格配置修改自由文本 → request_style_update（人工审批后生效）。

    返回 (reply, payload)；非风格配置修改请求返回 None 交回常规对话链路。
    """
    from app.services.agent_tools import execute_tool
    from app.services.chat.domain_router import (
        parse_style_update_request,
        style_update_options_text,
    )

    patch = parse_style_update_request(content)
    if patch is None:
        return None
    if not patch:
        return (
            "要修改项目风格配置，请告诉我具体要改成什么。\n" + style_update_options_text(),
            {"ok": False, "route_action": "style_update_need_fields", "pending_changes": {}},
        )
    project_id = getattr(session, "project_id", None)
    if not project_id:
        return (
            "修改风格配置需要先绑定项目：请先选择或创建项目，再告诉我要改的风格。",
            {"ok": False, "route_action": "style_update_need_project"},
        )
    result = execute_tool(
        db,
        "request_style_update",
        session_id=session_id,
        project_id=project_id,
        **patch,
    )
    if not result.ok:
        return (
            f"风格配置变更申请提交失败：{result.error_message or result.error_code}",
            {
                "ok": False,
                "route_action": "style_update_request",
                "error_code": result.error_code,
            },
        )
    data = result.data or {}
    changes = data.get("pending_changes") or patch
    summary = "、".join(f"{k}={v}" for k, v in changes.items())
    confirmation_id = data.get("confirmation_id")
    return (
        f"已提交项目风格配置变更申请（审批编号 {confirmation_id}）：{summary}。"
        "风格配置需人工审批后才生效；审批前配置保持不变，通过后只影响后续任务，"
        "不会自动重生成已有资产。",
        {
            "ok": True,
            "route_action": "style_update_request",
            **data,
            "approval": {
                "confirmation_id": confirmation_id,
                "status": data.get("status", "pending"),
                "tool_name": "run_style_update",
                "pending_changes": changes,
            },
        },
    )


# ── 对话内随手生成（文生图 / 图生图 / 参考图生视频） ──
# 用户直接说「生成一张小狗的图片」「用这张图生成视频」或只上传参考图时，不落审批、
# 不要求先建项目，直接创建真实生成任务；结果由任务桥接回写为会话消息，在气泡内展示。
# 视频关键词单独成组：仅当本轮带图片参考附件时才进快捷视频通道（无参考图纯文字视频
# 继续拒绝，回落原流程）；音频/配音/音乐不进入快捷通道。
_QUICK_CLIP_RE = re.compile(r"(视频|短片|片段|动画)")
_QUICK_AUDIO_RE = re.compile(r"(音频|配音|音乐)")
# 管线语义（分镜/资产/合成/解析）不能当随手生成，必须走原审批或流程链路
_QUICK_PIPELINE_RE = re.compile(
    r"(镜头|分镜|第\s*\d+\s*镜|定妆|基准图|锚定图|资产|合成|导出|解析)"
)
_QUICK_IMAGE_RE = re.compile(r"(图片|图像|画面|插画|海报|壁纸|头像|出图|画一张|画一幅)")
_QUICK_PROJECT_NAME = "随手生成"
# 视频宽高缺省（按项目画幅）；与执行器对镜像视频任务的兜底口径保持一致
_QUICK_VIDEO_FALLBACK_WH = {"9:16": (736, 1312), "16:9": (1312, 736), "1:1": (768, 768)}


def _wants_quick_generation(text: str, has_refs: bool) -> bool:
    """判断是否为『直接出图 / 参考图出视频』请求（排除管线语义与纯文字视频）。

    has_refs 仅指本轮的图片参考附件（音频附件不计入）。
    """
    t = (text or "").strip()
    if _QUICK_PIPELINE_RE.search(t) or _QUICK_AUDIO_RE.search(t):
        return False
    if _QUICK_CLIP_RE.search(t):
        # 参考图生视频放行；无参考图纯文字视频继续拒绝，回落原流程引导
        return bool(has_refs)
    if not t:
        # 只上传参考图、无文字：按图生图处理
        return bool(has_refs)
    if has_refs:
        return True
    return bool(_QUICK_IMAGE_RE.search(t))


def _quick_image_attachments(attachments: list[dict] | None) -> list[dict]:
    """只把图片附件当参考图：音频等附件不绑定到图片槽位。"""
    out: list[dict] = []
    for item in attachments or []:
        mime = str(item.get("mime") or "")
        if mime.startswith("image/"):
            out.append(item)
            continue
        name = str(item.get("id") or item.get("name") or "")
        if Path(name).suffix.lower() in _IMAGE_ATTACH_EXTS:
            out.append(item)
    return out


def _pick_quick_workflow(db: Session, *, need_reference: bool, need_video: bool = False):
    """挑选随手生成用的工作流。

    - 图片：有参考图选图生图，否则选纯文生图
    - 视频：仅支持参考图生视频，要求声明 reference_to_video 且槽位含 ref_image；
      首尾帧（FLF2V）工作流虽同样声明 reference_to_video，但无 ref_image 槽，排除
    """
    from app.models import Workflow
    from app.services.workflow.capabilities import declared_reference_slots

    wf_type = "video" if need_video else "image"
    candidates = (
        db.query(Workflow)
        .filter(Workflow.workflow_type == wf_type, Workflow.status == "published")
        .order_by(
            Workflow.is_default.desc(),
            Workflow.is_builtin.desc(),
            Workflow.created_at.asc(),
        )
        .all()
    )
    if need_video:
        for wf in candidates:
            caps = wf.capabilities or {}
            if "reference_to_video" not in (caps.get("generation_modes") or []):
                continue
            slots = declared_reference_slots(caps)
            params = {
                (item.get("param") if isinstance(item, dict) else item)
                for item in slots
            }
            if "ref_image" in params:
                return wf
        return None
    mode = "image_to_image" if need_reference else "text_to_image"
    for wf in candidates:
        caps = wf.capabilities or {}
        if mode not in (caps.get("generation_modes") or []):
            continue
        has_slots = bool(declared_reference_slots(caps))
        # 文生图必须无参考槽位：槽位全空会被执行器判为缺少参考图并阻断提交
        if need_reference == has_slots:
            return wf
    return None


def _quick_reference_slots(caps: dict | None, count: int) -> list[str]:
    """按工作流声明的槽位顺序取前 count 个参考图槽位。"""
    from app.services.workflow.capabilities import declared_reference_slots

    names: list[str] = []
    for item in declared_reference_slots(caps):
        name = item.get("param") if isinstance(item, dict) else item
        if name:
            names.append(name)
    return names[:count]


def _quick_video_reference_slots(caps: dict | None, count: int) -> list[str]:
    """参考图生视频的槽位分配：首图绑 ref_image（主体基准），不占用上一镜尾帧槽。"""
    from app.services.workflow.capabilities import declared_reference_slots

    names: list[str] = []
    for item in declared_reference_slots(caps):
        name = item.get("param") if isinstance(item, dict) else item
        if name and name != "ref_prev_frame":
            names.append(name)
    ordered: list[str] = []
    if "ref_image" in names:
        ordered.append("ref_image")
    ordered.extend(n for n in names if n != "ref_image")
    return ordered[:count]


def _quick_video_params(workflow, aspect_ratio: str | None) -> dict:
    """参考图生视频必需参数（width/height 必填，length 取工作流默认）。

    与执行器对镜头视频的推导同口径；无镜头任务执行器不会自动注入宽高，
    缺了会在参数注入阶段报『必填参数 width 缺失』。
    """
    from app.services.workflow.capabilities import orient_frame_size, workflow_tier

    node_inputs: dict = {}
    if workflow_tier(workflow.capabilities or {}):
        for node in (workflow.definition or {}).values():
            if not isinstance(node, dict) or node.get("class_type") != "MiniMaxH3ReferenceToVideo":
                continue
            node_inputs = node.get("inputs") or {}
            break
    out: dict = {}
    w, h = node_inputs.get("width"), node_inputs.get("height")
    if isinstance(w, int) and isinstance(h, int) and w > 0 and h > 0:
        out["width"], out["height"] = orient_frame_size((w, h), aspect_ratio or "9:16")
    else:
        out["width"], out["height"] = _QUICK_VIDEO_FALLBACK_WH.get(
            aspect_ratio or "", _QUICK_VIDEO_FALLBACK_WH["9:16"]
        )
    length = node_inputs.get("length")
    if isinstance(length, int) and length > 0:
        out["length"] = length
    return out


def _ensure_quick_project(db: Session) -> Project:
    """随手生成草稿项目：产物统一落到这个项目的资产库，便于后续转正。"""
    from app.models import ids

    project = (
        db.query(Project)
        .filter(Project.name == _QUICK_PROJECT_NAME, Project.deleted_at.is_(None))
        .order_by(Project.created_at.asc())
        .first()
    )
    if project is not None:
        return project
    now = datetime.now()
    project = Project(
        id=ids.project_id(),
        name=_QUICK_PROJECT_NAME,
        creation_type="manual",
        aspect_ratio="9:16",
        status="draft",
        settings={
            # 随手生成草稿项目没有生产流程，审核开关固定关闭。
            review_policy.SETTINGS_KEY: review_policy.policy_settings(review_policy.draft_project_policy())
        },
        created_at=now,
        updated_at=now,
    )
    db.add(project)
    db.flush()
    return project


def _record_quick_generation(
    db: Session,
    *,
    session_id: str,
    project_id: str,
    job_id: str,
    job_type: str,
    workflow,
    prompt: str,
    media: dict | None,
) -> str:
    """随手生成留痕（RefGen-Q5）：对话即授权，直接落 approved 的 AgentConfirmation。

    复用 quickgen.py 的『自动批准 + 保留 AgentConfirmation』口径；AgentTask 直接置
    completed，避免已执行的快捷生成继续挂在待执行审批列表里。只在当前事务内 flush，
    不自行 commit（提交/回滚由调用方会话事务决定）。
    """
    from app.models import AgentTask, ids
    from app.services.chat.messages import append_session_message

    now = datetime.now()
    is_video = job_type == "generate_clip"
    args = {
        "project_id": project_id,
        "shot_id": None,
        "job_id": job_id,
        "job_type": job_type,
        "workflow_id": workflow.id,
        "prompt": prompt,
        "quick": True,
        "media_slots": sorted((media or {}).keys()),
    }
    comment = "对话即授权（随手生成），自动批准"
    task = AgentTask(
        id=ids.agent_task_id(),
        session_id=session_id,
        intent="generate_request",
        intent_goal="对话内随手生成（参考图生视频）" if is_video else "对话内随手生成（出图）",
        risk_level="low",
        confidence=1.0,
        success_criteria={"tool": "run_generate", "job_id": job_id, "quick": True},
        status="completed",
        result_summary=f"{comment}，已创建任务 {job_id}",
        created_at=now,
    )
    confirmation = AgentConfirmation(
        id=ids.agent_confirmation_id(),
        kind="tool_approval",
        task_id=task.id,
        tool_name="run_generate",
        args=args,
        status="approved",
        comment=comment,
        created_at=now,
        resolved_at=now,
        executed_at=now,
        execution_ref=job_id,
    )
    db.add(task)
    db.add(confirmation)
    db.flush()
    append_session_message(
        db,
        session_id,
        role="approval",
        content="",
        payload={
            "confirmation_id": confirmation.id,
            "tool_name": "run_generate",
            "action": "approved",
            "comment": comment,
            "args": args,
        },
        emit_event=False,
    )
    return confirmation.id


def _try_quick_generate(
    db: Session,
    session_id: str,
    text: str,
    attachments: list[dict],
    unified_task=None,
) -> dict | None:
    """对话内随手生成：真实创建生成任务（文生图 / 图生图 / 参考图生视频），结果回写气泡。

    返回 {"reply", "job_id", "task"}；未命中随手生成（或缺少可用工作流）时返回 None，
    由调用方回落到原有审批/主对话链路。
    """
    from app.models import Job, ids
    from app.services import task_orchestrator

    # 只有图片附件可作参考图；音频等附件不进入快捷通道
    refs = _quick_image_attachments(attachments)
    has_refs = bool(refs)
    if not _wants_quick_generation(text, has_refs):
        return None
    want_video = has_refs and bool(_QUICK_CLIP_RE.search(text or ""))
    workflow = _pick_quick_workflow(db, need_reference=has_refs, need_video=want_video)
    if workflow is None:
        return None

    media: dict[str, str] = {}
    if has_refs:
        root = _attachment_root(session_id)
        slots = (
            _quick_video_reference_slots(workflow.capabilities, len(refs))
            if want_video
            else _quick_reference_slots(workflow.capabilities, len(refs))
        )
        for slot, item in zip(slots, refs):
            path = root / item["id"]
            if path.is_file():
                media[slot] = str(path)
        if not media:
            return None

    if want_video:
        prompt = (text or "").strip() or "以参考图为主体，保持主体一致，生成一段高质量视频"
    else:
        prompt = (text or "").strip() or "以参考图为主体，保持主体一致，生成一张高质量图片"
    project = _ensure_quick_project(db)
    job_id = ids.job_id()
    params: dict = {
        "__quick_generate__": True,
        "prompt": prompt,
        **({"__media__": media} if media else {}),
    }
    job_type = "generate_clip" if want_video else "generate_keyframe"
    if want_video:
        # 无镜头任务执行器不会自动注入宽高；参考图生视频的 width/height 是必填参数
        params.update(_quick_video_params(workflow, project.aspect_ratio))
    title = f"生成：{prompt[:30]}"
    # RefGen-Q5：对话即授权，但保留 approved 审批留痕；任务与审批同源绑定
    confirmation_id = _record_quick_generation(
        db,
        session_id=session_id,
        project_id=project.id,
        job_id=job_id,
        job_type=job_type,
        workflow=workflow,
        prompt=prompt,
        media=media,
    )
    job = Job(
        id=job_id,
        project_id=project.id,
        shot_id=None,
        job_type=job_type,
        workflow_id=workflow.id,
        workflow_version=workflow.version,
        request_key=f"agc:{confirmation_id}",
        params=params,
        status="queued",
        created_at=datetime.now(),
    )
    db.add(job)
    db.flush()

    title = f"生成：{prompt[:30]}"
    if unified_task is None:
        unified_task = task_orchestrator.create_task(
            db,
            session_id=session_id,
            task_type="generate",
            title=title,
            project_id=project.id,
        )
    else:
        # 复用本轮统一任务，改挂到生成类型：任务桥接只认 task_type=generate
        unified_task.task_type = "generate"
        unified_task.title = title[:200]
        unified_task.project_id = project.id
    if want_video:
        task_orchestrator.add_stage(
            db,
            unified_task,
            stage_key="generate_clip",
            stage_name="视频生成",
            job_id=job.id,
        )
        mode_text = "参考图生视频"
        reply = (
            f"已提交{mode_text}任务（提示词：{prompt[:60]}），任务 {job.id} 已入队。"
            "完成后视频会直接出现在这条对话里，并保存到草稿项目"
            f"「{_QUICK_PROJECT_NAME}」的资产库。"
        )
    else:
        task_orchestrator.add_stage(
            db,
            unified_task,
            stage_key="generate_keyframe",
            stage_name="分镜图生成",
            job_id=job.id,
        )
        mode_text = "图生图" if media else "文生图"
        reply = (
            f"已提交{mode_text}任务（提示词：{prompt[:60]}），任务 {job.id} 已入队。"
            "完成后图片会直接出现在这条对话里，并保存到草稿项目"
            f"「{_QUICK_PROJECT_NAME}」的资产库。"
        )
    return {
        "reply": reply,
        "job_id": job.id,
        "task": unified_task,
        "title": title[:200],
        "project_id": project.id,
    }


def _resolve_regen_target(db: Session, project_id: str, text: str) -> tuple[dict, str | None]:
    """从消息中解析返工操作的目标（资产 ast_ / 镜头 sht_ 或『第 N 镜』）。

    返回 (目标参数, 错误消息)：解析成功时错误消息为 None。
    不猜测目标：定位不到时返回澄清提示（猜错会返工错对象，浪费算力与成本）。
    """
    import re as _re
    from app.models import Asset, Shot, Scene
    from app.services.generate_intent import resolve_shot
    # 资产 ID：ast_ 前缀
    m = _re.search(r"\bast_[a-z0-9]+\b", text)
    if m:
        asset = db.get(Asset, m.group(0))
        if asset is None:
            return {}, f"资产 {m.group(0)} 不存在，请确认资产 ID。"
        if asset.project_id != project_id:
            return {}, "该资产不属于当前项目，请确认后重试。"
        return {"asset_id": asset.id}, None
    # 镜头 ID 或『第 N 镜』
    m = _re.search(r"\bsht_[a-z0-9]+\b", text)
    if m:
        shot = db.get(Shot, m.group(0))
        if shot is None:
            return {}, f"镜头 {m.group(0)} 不存在，请确认镜头 ID。"
        scene = db.get(Scene, shot.scene_id)
        if scene is None or scene.project_id != project_id:
            return {}, "该镜头不属于当前项目，请确认后重试。"
        return {"shot_id": shot.id}, None
    shot, reason = resolve_shot(db, project_id, text)
    if shot is not None:
        return {"shot_id": shot.id}, None
    hints = {
        "shot_not_found": "没有找到你提到的镜头，请确认镜头编号是否存在。",
        "shot_not_in_project": "该镜头不属于当前项目，请确认后重试。",
        "shot_ambiguous": "『第 N 镜』在本项目内命中多个镜头，请补充场景或直接给出镜头 ID。",
    }
    if reason in hints:
        return {}, hints[reason]
    return {}, (
        "请明确要返工的目标：给出资产 ID（ast_ 开头）或镜头（『第 N 镜』或镜头 ID，sht_ 开头）。"
    )

# ── 页面导航映射（V2 双栏工作台） ──
# 统一收口到 services/workspace_nav.py，不再内联维护字典。
from app.services.workspace_nav import build_navigate_payload


def _handle_chat_handler_error(
    db,
    session_id: str,
    decided_domain: str | None,
    handler,
    exc: Exception,
    *,
    turn=None,
) -> None:
    """FX10a：处理器抛异常后的收尾。

    处理器只 flush 不提交（P26），异常被 dispatch 吞掉后，它已经 flush 的任务/阶段
    会跟着后续 commit 一起落库（半截写入）。这里回滚把这批写入整段丢弃，
    再把焦点领域恢复成本轮判定结果（处理器可能改过焦点才失败）。
    RS2：经 ChatTurn.rollback_to_user_msg 回滚并清理本轮延迟任务声明。
    """
    logging.getLogger(__name__).warning(
        "chat handler error, rolled back: %s (%s)", getattr(handler, "name", "unknown"), exc
    )
    if turn is not None:
        fresh = turn.rollback_to_user_msg()
    else:
        db.rollback()
        db.expire_all()
        fresh = db.get(AgentSession, session_id) if decided_domain else None
    if not decided_domain or fresh is None:
        return
    try:
        from app.services import video_workflow as _vw

        _vw.set_focus_domain(db, fresh, decided_domain, commit=False, flush=False)
    except Exception:
        logging.getLogger(__name__).exception("FX10a: restore focus domain failed")


def _run_post_commit(result) -> None:
    """FX10a：执行处理器登记的 commit 之后动作（起线程等）；失败不影响回复。"""
    for cb in list(getattr(result, "post_commit", None) or ()):
        try:
            cb()
        except Exception:
            logging.getLogger(__name__).exception("FX10a: post_commit action failed")


def _build_assistant_payload(
    base: dict | None = None,
    *,
    unified_task=None,
    db=None,
    nav_request: dict | None = None,
    **extra,
) -> dict:
    """统一助手消息 payload 构造（Phase 1.5 地基修正）。

    chat() 存在多个助手消息返回分支（待确认裁决 / 视频工作流 / 联网搜索 /
    流程动作与主对话）。若各分支各自手写 payload，新增能力（导航、任务卡片、
    审批引用）必然漏注入其中几条。所有分支统一经此函数合并，保证：
    - task_card 只在 unified_task 存在时注入（不伪造任务）
    - nav_request 只在前端确实需要跳转时注入（导航 ≠ 执行）
    """
    payload: dict = dict(base or {})
    for k, v in extra.items():
        payload.setdefault(k, v)
    if db is not None:
        from app.services import task_orchestrator
        payload["task_card"] = (
            task_orchestrator.task_payload(db, unified_task)
            if unified_task is not None
            else None
        )
    if nav_request:
        # 导航指令必须覆盖 base 里的 route_action（base 携带的是意图路由动作），
        # 否则前端按 route_action 判定跳转时读不到 navigate_workspace
        for k, v in nav_request.items():
            if k.startswith("route_") or k in ("ok", "available_routes"):
                payload[k] = v
            else:
                payload.setdefault(k, v)
    return payload



def _write_nav_workspace_event(
    db: Session, session_id: str, session: AgentSession, nav_request: dict | None
) -> None:
    # 写导航事件（导演工作台 V2 Phase 3）。
    # 只在确实产生导航指令时写入，且与业务写入同一事务（由调用方 commit），
    # 保证事件可见性与数据落库严格一致（Transactional Outbox）。
    # 事件为旁路事实流：写入失败不阻断对话主流程，仅记录 warning。
    if not nav_request:
        return
    try:
        from app.services.workspace_event import write_workspace_event

        route_name = nav_request.get("route_name")
        write_workspace_event(
            db,
            "workspace.navigate",
            session_id=session_id,
            project_id=getattr(session, "project_id", None),
            route_name=route_name if isinstance(route_name, str) else None,
            payload={
                "route_action": nav_request.get("route_action") or "navigate_workspace",
                "route_name": route_name,
            },
        )
    except Exception as exc:  # 事件写入失败不影响导航
        import logging

        logging.getLogger("director-lab.workspace_event").warning(
            "write workspace.navigate event failed: %s", exc
        )


# ---------------------------------------------------------------------------
# FX2：助手消息统一取号 + 提交冲突可重放
# ---------------------------------------------------------------------------
# 改造前 chat() 在调用 LLM **之前**就算好序号（tool_event_seq = max_seq+1…，
# 助手回复 = tool_event_seq+1）。LLM 调用最长可达数分钟，期间 worker 可能往同一会话
# 写失败通知（task_orchestrator）或 Runtime 进度消息，提交时撞 (session_id, seq)
# 唯一索引 → 500，LLM 回复丢失且任务停在进行中。
# 现在：取号只在写入那一刻发生（append_session_message），提交遇冲突则回滚重放。
_SEQ_REPLAY_ATTEMPTS = 3


def _fail_tasks_after_seq_conflict(
    db: Session, *, task_id: str | None, unified_task_id: str | None, message: str
) -> None:
    """seq 冲突重放仍失败：任务不得停在 running，新事务里落 failed。"""
    import logging

    try:
        from app.models.agent import AgentTask
        from app.models.task import Task as TaskModel
        from app.services import parent_agent, task_orchestrator

        db.rollback()
        if task_id:
            task = db.get(AgentTask, task_id)
            if task is not None and task.status not in ("completed", "failed", "cancelled"):
                parent_agent.fail_task(db, task, message[:2000])
        if unified_task_id:
            unified = db.get(TaskModel, unified_task_id)
            if unified is not None and unified.status not in (
                "completed",
                "failed",
                "cancelled",
            ):
                task_orchestrator.fail_task(
                    db, unified, error_code="seq_conflict", error_msg=message[:2000]
                )
        db.commit()
    except Exception:  # noqa: BLE001 兜底不得遮住真正的 503
        db.rollback()
        logging.getLogger("director-lab.agent").warning(
            "mark task failed after seq conflict failed", exc_info=True
        )


def _persist_assistant_reply(
    db: Session,
    *,
    session_id: str,
    reply: str,
    payload_factory,
    task_id: str | None = None,
    unified_task_id: str | None = None,
    nav_request: dict | None = None,
    emit_event: bool = False,
    reply_to: str | None = None,
    pre_write=None,
    complete_summary: str | None = None,
) -> AgentMessage:
    """写助手回复并闭环任务；提交阶段 seq 冲突可重放（FX2 唯一入口）。

    - 每次尝试都重新加载 session / task / unified_task，并重跑 ``pre_write`` 与
      ``payload_factory``，因此回滚后的重放与首次提交等价（不依赖内存里的旧状态）；
    - 取号由 append_session_message 在写入时完成（FX2 要求）；
    - 导航 outbox 与消息同事务提交；
    - ``complete_summary`` 非空时闭环 Parent Agent 任务与统一 Task；
    - 3 次仍冲突：任务置 failed（不悬挂在 running），返回 503 seq_conflict。
    """
    from sqlalchemy.exc import IntegrityError

    from app.models.agent import AgentTask
    from app.models.task import Task as TaskModel
    from app.services import parent_agent, task_orchestrator
    from app.services.chat.messages import append_session_message

    for _attempt in range(_SEQ_REPLAY_ATTEMPTS):
        try:
            session = db.get(AgentSession, session_id)
            task = db.get(AgentTask, task_id) if task_id else None
            unified = db.get(TaskModel, unified_task_id) if unified_task_id else None
            if pre_write is not None:
                pre_write(task, unified)
            payload = payload_factory(task, unified)
            if reply_to:
                payload.setdefault("reply_to", reply_to)
            msg = append_session_message(
                db,
                session_id,
                role="assistant",
                content=reply,
                payload=payload,
                session=session,
                emit_event=emit_event,
            )
            _write_nav_workspace_event(db, session_id, session, nav_request)
            if complete_summary is not None and task is not None:
                parent_agent.complete_task(db, task, complete_summary)
                if unified is not None:
                    task_orchestrator.complete_task(db, unified, summary=complete_summary)
            db.commit()
        except IntegrityError:
            # 取号在 flush 时就可能撞唯一索引（append_session_message 立即 flush），
            # 因此整段写入都要包在重放循环里，而不只是 commit。
            db.rollback()
            continue
        db.refresh(msg)
        return msg

    _fail_tasks_after_seq_conflict(
        db,
        task_id=task_id,
        unified_task_id=unified_task_id,
        message="消息序号冲突，本轮回复未能落库，请重试",
    )
    raise biz_error(
        code="seq_conflict", http=503, message="消息序号冲突，请重试"
    )


def _find_reply_to(
    db: Session, session_id: str, user_msg: AgentMessage
) -> AgentMessage | None:
    """找到针对该 user 消息的助手回复（FX3 幂等：payload.reply_to 关联）。

    只在幂等重放时使用：扫该消息之后的 assistant 消息并比对 reply_to。
    回复尚未落库（原请求仍在处理）时返回 None。
    """
    rows = db.scalars(
        select(AgentMessage)
        .where(
            AgentMessage.session_id == session_id,
            AgentMessage.role == "assistant",
            AgentMessage.seq > user_msg.seq,
        )
        .order_by(AgentMessage.seq.asc())
        .limit(50)
    ).all()
    for row in rows:
        if (row.payload or {}).get("reply_to") == user_msg.id:
            return row
    return None


def _resolve_create_project_args(
    db: Session, text: str
) -> tuple[dict | None, str | None]:
    """从用户消息解析新建项目的工具参数（名称 + 画幅）。

    返回 (kwargs, error)：error 非空表示无法安全创建，调用方需给出可操作引导，
    绝不猜测项目名，也绝不为『有名字但缺画幅』拒绝创建（画幅取明示默认并在回复中告知）。
    """
    import re as _re

    from app.services.video_workflow import detect_orientation, find_project_by_name

    name: str | None = None
    # 形式一：新建/创建《小马过河》项目、新建小马过河的项目
    m = _re.search(
        r"(?:新建|创建|建立|建)\s*(?:一个|个)?\s*[《<「\"']?(.{2,40}?)[》>」\"']?\s*(?:的)?\s*项目",
        text,
    )
    if m:
        name = m.group(1)
    if not name:
        # 形式二：新建项目：小马过河 / 新建项目 小马过河
        m = _re.search(
            r"(?:新建|创建|建立|建)\s*(?:一个|个)?\s*项目\s*[:：]?\s*[《<「\"']?(.{2,40}?)[》>」\"']?\s*$",
            text,
        )
        if m:
            name = m.group(1)
    if name:
        name = _re.sub(r"^(一个|个|新|名为|叫做|叫)", "", name.strip())
        name = _re.sub(r"(这个|那个)$", "", name).strip(" 的，,、:：《》<>「」\"'")

    if not name or len(name) < 2:
        return None, (
            "需要项目名称才能创建。请这样告诉我：『新建小马过河的项目』。"
            "也可以先到项目列表页手动创建。"
        )
    if len(name) > 100:
        return None, "项目名称过长（限 100 字以内），请精简后重试。"

    existing = find_project_by_name(db, name)
    if existing is not None and existing.deleted_at is None:
        return None, (
            f"已存在同名项目『{existing.name}』（ID: {existing.id}），未重复创建。"
            "如需进入该项目，请从项目列表页打开；如需新建，请换一个名称。"
        )

    # 画幅未提及时取默认 16:9（项目创建后可改），并在回复中明示，不静默假设
    aspect_ratio = detect_orientation(text) or "16:9"
    return {
        "name": name,
        "aspect_ratio": aspect_ratio,
        "creation_type": "novel",
        "description": None,
    }, None


def _handle_pipeline_action(
    db: Session, session: AgentSession, session_id: str, intent, text: str,
    unified_task=None,
) -> tuple[str, dict | None]:
    """流程操作处理：意图识别流程节点 → 状态机门禁 → 执行流程工具。

    - 动作键来自意图识别（规则快路径或 LLM entities.pipeline_action）
    - review_current：泛化审核确认，按当前流程节点解析为具体审核动作
    - 高风险工具（合成/导出）不直接执行：只创建审批申请，批准后经 execute 接口执行
    - 状态机门禁阻断时返回当前节点与下一步指引（不猜测、不降级、不跳过审核闸口）
    """
    from app.services.pipeline_tools import PIPELINE_TOOL_REGISTRY, execute_pipeline_tool
    from app.services.pipeline_state import get_pipeline_status

    action = (intent.entities or {}).get("pipeline_action") if intent else None
    if not action:
        return (
            "未能识别出要执行的流程操作。可以对我说：新建项目、保存剧本、分析剧本、"
            "审核资产库、确认分镜图、合成成片、导出成片，或直接描述你的需求。",
            None,
        )
    # navigate_workspace：Agent 驱动的双栏导航（不经过状态机、不消耗 ToolBudget）
    if action == "navigate_workspace":
        return build_navigate_payload(text)
    # 泛化审核确认：按当前流程节点解析为具体审核动作
    if action == "review_current":
        if not session.project_id:
            return ("当前会话未关联项目，无法执行审核操作。请先在右侧关联项目。", None)
        try:
            st = get_pipeline_status(db, session.project_id)
        except Exception:
            return ("项目状态查询失败，请确认项目是否存在。", None)
        # 阶段人工审核已取消（资产库/分镜图/分镜看板三处审核闸口删除），
        # 泛化确认只剩「分析完成 → 确认解析结果」一个真实闸口。
        node_review_map = {
            "analyze_script": "confirm_parse",
        }
        action = node_review_map.get(st.node_key)
        if action is None:
            return (
                f"当前流程节点为『{st.node_name}』，不是审核闸口，无需审核。下一步：{st.next_hint}",
                None,
            )
    # 新建项目：无需关联项目；其余操作须会话已关联项目
    if action != "create_project" and not session.project_id:
        return (
            "当前会话未关联项目，无法执行该流程操作。请先在右侧关联项目"
            "（或先对我说『新建项目』创建一个新项目）。",
            None,
        )
    spec = PIPELINE_TOOL_REGISTRY.get(action)
    if spec is None:
        # 返工工具（重新生成/替换/采纳）：目标从消息中解析（资产 ast_/镜头 sht_ 或『第 N 镜』）
        from app.services.regen_tools import REGEN_TOOL_REGISTRY, execute_regen_tool
        spec = REGEN_TOOL_REGISTRY.get(action)
        if spec is None:
            return (f"未注册的流程操作：{action}，请确认操作名称。", None)
        if not session.project_id:
            return ("当前会话未关联项目，无法执行返工操作。请先在右侧关联项目。", None)
        target_args, target_err = _resolve_regen_target(db, session.project_id, text)
        if target_err:
            return (target_err, None)
        # 生成类返工（重新生成）：只创建审批申请，不直接执行
        if spec.get("requires_approval"):
            from app.services.approvals import create_confirmation
            confirmation = create_confirmation(
                db,
                session_id=session_id,
                tool_name=action,
                args={"project_id": session.project_id, **target_args},
                goal=intent.goal or f"执行返工操作 {action}",
                risk_level=spec.get("risk_level", "high"),
            )
            return (
                f"已提交『{spec['description'].split('（')[0]}』审批申请（审批编号 {confirmation.id}）。"
                "请在右侧『待审批生成』中批准后点执行，任务才会真正创建；我不会在对话中直接执行生成类操作。",
                {"ok": True, "confirmation_id": confirmation.id, "tool": action, **target_args},
            )
        # 替换/采纳/查询类返工：直接执行
        result = execute_regen_tool(db, action, project_id=session.project_id, **target_args)
        if not result.ok:
            return f"返工操作执行失败：{result.error_message}", {
                "ok": False,
                "error_code": result.error_code,
                "tool": action,
            }
        data = result.data or {}
        note = data.get("note", "")
        reply = f"返工操作已执行：{spec['description'].split('（')[0]}。"
        if note:
            reply += f"\n{note}"
        return reply, {"ok": True, "tool": action, **{k: v for k, v in data.items() if k != "note"}}
    # 高风险工具（需审批）：只创建审批申请，不直接执行
    if spec.get("requires_approval"):
        from app.services.approvals import create_confirmation
        confirmation = create_confirmation(
            db,
            session_id=session_id,
            tool_name=action,
            args={"project_id": session.project_id, "session_id": session_id},
            goal=intent.goal or f"执行流程操作 {action}",
            risk_level=spec.get("risk_level", "high"),
        )
        return (
            f"已提交『{spec['description'].split('（')[0]}』审批申请（审批编号 {confirmation.id}）。"
            "请在右侧『待审批生成』中批准后点执行，任务才会真正创建；我不会在对话中直接执行高风险操作。",
            {"ok": True, "confirmation_id": confirmation.id, "tool": action},
        )
    # 普通流程操作：经状态机门禁直接执行
    kwargs: dict = {"project_id": session.project_id} if action != "create_project" else {}
    if action == "create_project":
        # 新建项目是流程起点：必须先从消息中解析出真实项目名与画幅。
        # 缺名时给出可操作引导，绝不传空参让工具报 tool_invalid_args，
        # 也绝不擅自用占位名创建一个『无名项目』。
        create_kwargs, create_err = _resolve_create_project_args(db, text)
        if create_err:
            return create_err, None
        kwargs = create_kwargs or {}
    if action == "analyze_script":
        # 解析是异步耗时任务：把发起方会话带进去，完成后据此把结果回推到本对话
        kwargs["session_id"] = session_id
        # 幂等：只有用户明确要求『重新分析』时才绕过去重
        import re as _re_analyze

        if _re_analyze.search(r"重新|再次|重跑|重解析|重新拆解", text):
            kwargs["force"] = True
        # 复用本轮意图级统一任务：进度写在同一条任务上，对话气泡的任务卡才能实时更新
        if unified_task is not None:
            unified_task.task_type = "parse"
            # 卡片标题按真实任务命名（意图任务标题是泛化的『执行制作流程操作』）
            unified_task.title = "剧本解析"
            kwargs["task_id"] = unified_task.id
    if action == "save_script":
        # 保存剧本：从消息中提取剧本文本（『保存剧本』指令之后的部分，允许冒号/换行分隔）。
        # 无剧本文本时先检查当前流程状态：已有待确认草稿/已保存剧本则给出状态说明，
        # 只有确实没有剧本时才要求用户提供。
        import re as _re_script

        m = _re_script.search(r"(?:保存|存|提交|写入|更新)剧本\s*[:：]?\s*", text)
        script_text = text[m.end():].strip() if m else ""
        if len(script_text) < 10:
            state = session.workflow_state or {}
            draft = (state.get("script_draft") or "").strip()
            if draft and state.get("stage") == "script_draft":
                return (
                    "剧本草稿已就绪，正在等待你确认。\n"
                    "回复『可以』即可保存；如需修改，直接告诉我修改意见。",
                    {"ok": True, "tool": action, "pending_confirmation": True},
                )
            existing = None
            if session.project_id:
                existing = (
                    db.query(ScriptVersion)
                    .filter(ScriptVersion.project_id == session.project_id)
                    .order_by(ScriptVersion.version.desc())
                    .first()
                )
            if existing is not None:
                return (
                    f"剧本已保存（版本 v{existing.version}，"
                    f"{len((existing.content_snapshot or '').strip())} 字），无需重复保存。\n"
                    "如需更新剧本，请发送『保存剧本：』+新的完整剧本。",
                    {
                        "ok": True,
                        "tool": action,
                        "reused": True,
                        "script_version_id": existing.id,
                        "version": existing.version,
                    },
                )
            return (
                "未检测到剧本内容。请把剧本全文发给我，例如：『保存剧本：』后跟完整剧本文本，"
                "或直接粘贴剧本后对我说『保存剧本』。",
                None,
            )
        kwargs["text"] = script_text
    result = execute_pipeline_tool(db, action, **kwargs)
    if not result.ok:
        return f"流程操作执行失败：{result.error_message}", {
            "ok": False,
            "error_code": result.error_code,
            "tool": action,
        }
    data = result.data or {}
    node_name = data.get("pipeline_node_name", "")
    next_hint = data.get("next_hint", "")
    if action == "create_project":
        # 新建项目成功：绑定会话项目上下文（后续对话即可直接操作该项目），
        # 并下发真实导航指令携带新项目 ID，让用户直接进入项目而不是停在提示语。
        # 导航 ≠ 执行：这里只做页面跳转，不触发任何生成。
        new_project_id = data.get("project_id")
        new_name = data.get("name") or kwargs.get("name") or ""
        aspect = kwargs.get("aspect_ratio") or "16:9"
        if new_project_id:
            session.project_id = new_project_id
            db.add(session)
        return (
            f"已创建项目『{new_name}』（画幅 {aspect}，项目 ID: {new_project_id}），"
            "已切换到剧本页并把这个项目设为当前会话项目。\n"
            "接下来可以把剧本发给我，或对我说『保存剧本：』后跟剧本全文。",
            {
                "ok": True,
                "tool": action,
                "created_project_id": new_project_id,
                "created_project_name": new_name,
                # 触发 chat 的 nav_request 转换：route_action + route_name + project_id
                "route_action": "navigate_workspace",
                "route_name": "script",
                "route_label": "剧本",
                "project_id": new_project_id,
            },
        )
    # 保存剧本幂等：内容未变化时不递增版本
    if action == "save_script" and data.get("unchanged"):
        return (
            f"剧本内容未变化，仍是版本 v{data.get('version')}，无需重复保存。\n"
            + (f"下一步：{next_hint}" if next_hint else ""),
            {"ok": True, "tool": action, "reused": True, **{
                k: v for k, v in data.items()
                if k not in ("pipeline_node", "pipeline_node_name", "next_hint", "stage")
            }},
        )
    # 异步任务不得谎称『已执行』：受理即回『正在分析』，结果由完成回推补上
    if action == "analyze_script":
        if data.get("already_analyzed"):
            # 幂等：当前剧本已有解析结果，不重复建任务。
            # 回复必须与「解析完成」通知同构：给出解析版本、集数、场景/镜头数量、
            # 角色与道具名单，让用户不用翻记录就能直接确认落库。
            parse_status = data.get("parse_status")
            confirmed = parse_status == "current"
            s = data.get("summary") or {}
            chars = [c for c in (s.get("characters") or []) if c]
            props = [p for p in (s.get("props") or []) if p]
            lines = [
                "剧本分析已完成" + ("（已确认）。" if confirmed else "（未重复解析）。"),
                f"- 解析版本：v{data.get('parse_version')}"
                f"（{data.get('parse_version_id')}，{'已确认' if confirmed else '待确认'}）",
                f"- 集数：{s.get('episodes') or 1} 集",
                f"- 场景：{s.get('scenes') or 0} 个",
                f"- 镜头：{s.get('shots') or 0} 个",
                f"- 角色（{len(chars)}）：{'、'.join(chars) if chars else '无'}",
                f"- 道具（{len(props)}）：{'、'.join(props) if props else '无'}",
            ]
            if confirmed:
                lines.append(
                    "如需更新剧本后重新解析，请发送『保存剧本：』+新剧本；"
                    "如需强制重跑，请明确说『重新分析剧本』。"
                )
            else:
                lines.append(
                    "回复『确认解析结果』即可把解析结果落库，并继续生成角色图/场景图/道具图。"
                )
            return (
                "\n".join(lines),
                {
                    "ok": True,
                    "tool": action,
                    "async": False,
                    "reused": True,
                    "parse_version_id": data.get("parse_version_id"),
                },
            )
        if data.get("already_running"):
            return (
                f"同一剧本版本已有解析任务在进行中（任务 {data.get('job_id')}），无需重复提交，"
                "完成后结果会自动回写到这里。",
                {
                    "ok": True,
                    "tool": action,
                    "async": False,
                    "reused": True,
                    "job_id": data.get("job_id"),
                },
            )
        job_id = data.get("job_id", "")
        return (
            f"已开始分析剧本（任务 {job_id}），正在解析场景、镜头与角色道具定义，请稍候。\n"
            "分析完成后我会把结果直接发到这里，届时您回复『确认解析结果』即可落库并继续生成资产。",
            {
                "ok": True,
                "tool": action,
                "async": True,
                "job_id": job_id,
                "job_status": data.get("job_status"),
                "phase": "analyzing",
            },
        )
    if action == "confirm_parse":
        counts = data.get("counts") or {}
        return (
            "解析结果已确认并落库："
            f"角色 {counts.get('characters', 0)} 个、"
            f"场景 {counts.get('scenes', 0)} 个、"
            f"道具 {counts.get('props', 0)} 个、"
            f"镜头 {counts.get('shots', 0)} 个。\n"
            "下一步可以直接对我说『生成角色图』或『生成资产』，我会在本对话内继续。",
            {"ok": True, "tool": action, "counts": counts, **{k: v for k, v in data.items() if k not in ("pipeline_node", "counts", "parse_stats")}},
        )
    if action == "query_parse_status":
        # 只读进度查询：直接回传工具生成的状态话术（分析中/已完成/失败）
        message = data.get("message") or "暂无分析任务信息。"
        return (
            message,
            {
                "ok": True,
                "tool": action,
                "job_id": data.get("job_id"),
                "job_status": data.get("status"),
                "elapsed_seconds": data.get("elapsed_seconds"),
                "parse_version_id": data.get("parse_version_id"),
            },
        )
    reply = f"流程操作已执行：{node_name}。"
    if next_hint:
        reply += f"\n下一步：{next_hint}"
    return reply, {"ok": True, "tool": action, **{k: v for k, v in data.items() if k != "pipeline_node"}}


class ChatAttachment(BaseModel):
    """聊天附件引用：id 为上传接口返回的文件标识，name 仅用于展示。"""

    id: str = Field(min_length=1, max_length=80)
    name: str = Field(default="", max_length=120)


class ChatRequest(BaseModel):
    """聊天请求：用户输入文本 + 可选参考图（多图参考生图 / 生视频）。"""

    content: str = Field(default="", max_length=50_000)
    attachments: list[ChatAttachment] = Field(default_factory=list, max_length=9)
    # MC2b：「下一步」按钮直达动作（计划 §7.5 / D12）。按钮自带项目与阶段，
    # 后端按阶段映射确定性动作，不经过文本识别；expected_stage 用于防重复点击
    action: str | None = Field(default=None, max_length=32)
    project_id: str | None = Field(default=None, max_length=32)
    expected_stage: str | None = Field(default=None, max_length=32)
    # FX3：客户端一次发送的幂等键（前端生成的 UUID）。超时/网络错误重试时复用
    # 同一个值，后端据此判断「这条指令是否已经处理过」，避免生成/审批申请被执行两次。
    client_msg_id: str | None = Field(default=None, max_length=64)

    @model_validator(mode="after")
    def _require_content_or_attachments(self):
        # 「下一步」是确定性动作：按钮本身携带项目与阶段，允许不写文字
        if (self.action or "").strip() == "next_step":
            return self
        if not self.content.strip() and not self.attachments:
            raise ValueError("content 与 attachments 至少提供一项")
        return self


# 聊天参考图：单次最多 9 张（对应 H3 的 ref_image_0..8），单张 ≤20MB，仅常见图片格式
_ATTACH_MAX_FILES = 9
_ATTACH_MAX_BYTES = 20 * 1024 * 1024
# P28：图片与音频各一份白名单。图片维持原限制；音频上限读 mv_audio_max_bytes，
# 且音频附件不注入主 LLM 上下文（只由 MV 流程消费）。
_IMAGE_ATTACH_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".gif"}
_AUDIO_ATTACH_EXTS = {".mp3", ".wav", ".m4a", ".aac", ".flac", ".ogg"}
_ATTACH_EXTS = _IMAGE_ATTACH_EXTS | _AUDIO_ATTACH_EXTS
_ATTACH_NAME_RE = re.compile(
    r"^[0-9a-f]{32}\.(?:png|jpe?g|webp|gif|mp3|wav|m4a|aac|flac|ogg)$"
)


def _attachment_root(session_id: str) -> Path:
    """会话附件目录（只计算路径，不建目录，供读取接口使用）。"""
    return Path(get_settings().media_dir) / "agent_attachments" / session_id


def _attachment_url(session_id: str, file_name: str) -> str:
    return f"/api/agent/sessions/{session_id}/attachments/{file_name}"


def _resolve_attachments(session_id: str, refs: list[ChatAttachment]) -> list[dict]:
    """校验前端回传的附件标识确实存在，并补齐 name/size/mime/url。"""
    root = _attachment_root(session_id)
    out: list[dict] = []
    for ref in refs:
        if not _ATTACH_NAME_RE.match(ref.id):
            raise biz_error(code="invalid_attachment", http=422, message=f"附件标识无效：{ref.id}")
        path = root / ref.id
        if not path.is_file():
            raise biz_error(code="attachment_not_found", http=422, message=f"附件不存在或已过期：{ref.id}")
        out.append(
            {
                "id": ref.id,
                "name": (ref.name or ref.id)[:120],
                "url": _attachment_url(session_id, ref.id),
                "size": path.stat().st_size,
                "mime": mimetypes.guess_type(ref.id)[0] or "application/octet-stream",
            }
        )
    return out


def _attachment_context(attachments: list[dict]) -> str:
    """把本轮图片附件写进 LLM 上下文（只描述引用，不伪造图片内容）。

    P28：音频附件不注入主 LLM 上下文——音轨内容由 MV 流程自己探测，
    这里只留一句事实说明，避免模型臆测音频内容。
    """
    images = [
        item
        for item in attachments
        if str(item.get("mime") or "").startswith("image/")
    ]
    audios = [
        item
        for item in attachments
        if str(item.get("mime") or "").startswith("audio/")
    ]
    lines: list[str] = []
    if images:
        lines.append(
            "【本轮用户附带的参考图（按上传顺序，可作为多图参考生图/生视频的参考素材）】"
        )
        for idx, item in enumerate(images, 1):
            lines.append(f"{idx}. {item['name']} → {item['url']}")
        lines.append(
            "你无法直接查看图片像素内容，只能按序号/名称引用这些参考图，不要虚构图片内容。"
        )
    if audios:
        names = "、".join(item["name"] for item in audios)
        lines.append(
            f"【本轮还上传了 {len(audios)} 个音频附件：{names}】"
            "音频内容由 MV 流程自行探测，你不需要也无法读取音轨内容，不要描述音频本身。"
        )
    return "\n".join(lines)


def _open_script_review(
    db: Session,
    s: AgentSession,
    state: dict,
    target_version: int | None = None,
    round_no: int = 1,
) -> dict | None:
    """剧本草稿生成后创建待确认事项（带版本号），返回前端确认卡片。

    确认事项必须持久化：页面刷新 / 会话恢复后仍能读到『正在等待确认第 N 版剧本』，
    用户的短回答才能被正确关联，不再靠 LLM 猜测。

    修改后重新提交时必须显式传入递增后的 target_version，
    否则剧本尚未落库（无 ScriptVersion 行）时版本号会倒退。
    """
    from app.services import review_confirmation as rc

    project_id = state.get("project_id")
    if not project_id:
        return None
    question = (
        "请确认这份剧本是否可以？回复『可以』我将保存剧本；"
        "如需修改，请直接提出改进建议。"
    )
    return_card = rc.to_card(
        rc.create_script_review(
            db,
            session_id=s.id,
            project_id=project_id,
            question=question,
            target_version=target_version,
            round_no=round_no,
        )
    )
    return return_card


def _handle_video_workflow(
    db: Session,
    s: AgentSession,
    text: str,
    *,
    deadline: float | None = None,
    defer_pending_hint: bool = False,
    v2: bool = False,
    async_out: list | None = None,
) -> tuple[str | None, dict | None]:
    """视频生成工作流（『生成XX视频』端到端流程）。

    命中工作流时返回 (回复, 附加payload)；未命中返回 (None, None)，交回主流程处理。
    流程：项目查重（存在则提示继续对话）→ 自动创建项目 → 询问剧本来源（自输/搜索网页）
    → 生成剧本 → 确认循环（可以则保存，否则按建议修改后再次确认）。
    状态存 AgentSession.workflow_state，流转由确定性代码执行。
    """
    from app.services import video_workflow as vw

    # RS0：预算下沉。处理器内的 LLM / 网页抓取必须受本次请求预算约束，
    # 否则一次 600s 的默认 LLM 超时会把 /chat 拖过前端 180s 判定失败。
    import time as _time_budget

    def _handler_timeout() -> float | None:
        if deadline is None:
            return None
        return max(1.0, deadline - _time_budget.monotonic())

    state = vw.get_workflow_state(s)
    stage = state.get("stage") or vw.STAGE_IDLE
    from app.core.config import get_settings as _get_settings

    try:
        _pending_unified = bool(getattr(_get_settings(), "agent_pending_unified", True))
    except Exception:
        _pending_unified = True

    # RS1：通用取消。带对象的说法（『取消第3镜的生成』『取消导出任务』）不是通用取消，
    # 仍按普通消息处理，避免把「取消某个产物」误当成「退出整个流程」。
    if _pending_unified and stage in vw.ACTIVE_STAGES and vw.is_cancel_request(text):
        name = state.get("project_name") or "当前制作流程"
        if v2:
            from app.services.chat.async_steps import (
                VIDEO_SCRIPT_JOB_TYPES,
                cancel_session_jobs,
            )

            cancel_session_jobs(db, s, kinds=VIDEO_SCRIPT_JOB_TYPES)
        vw.set_workflow_state(db, s, {}, commit=not (v2 or defer_pending_hint))
        return (
            f"已退出『{name}』的制作流程，项目与已保存内容都保留。"
            "需要重新开始时，直接说『生成XX的视频』。",
            {"workflow": "cancelled", "former_stage": stage},
        )

    # RS1：过期自动收尾。不吞掉本条消息：清空流程后继续按新请求处理，
    # 只在回复末尾说明「上一轮已自动结束」（提示语由 chat() 追加）。
    if _pending_unified and stage in vw.ACTIVE_STAGES and vw.is_stale(state):
        name = state.get("project_name") or "上一轮"
        ttl = vw.pending_ttl_hours()
        vw.set_workflow_state(db, s, {})
        vw.set_pending_hint(
            db,
            s,
            f"（『{name}』的制作流程已超过 {ttl:g} 小时未继续，已过期，已自动结束；项目保留。）",
            flush=not defer_pending_hint,
        )
        stage = vw.STAGE_IDLE
        state = vw.get_workflow_state(s)

    # R6：剧本生成中的阶段不可答——只有『取消』（上面已处理）有意义
    if _pending_unified and stage == vw.STAGE_SCRIPT_GENERATING:
        name = state.get("project_name") or "当前项目"
        return (
            f"《{name}》的剧本正在生成，完成后会给你确认卡。回复『取消』可放弃这次制作。",
            {"workflow": "script_generating"},
        )

    # RS1：问风格 / 问来源阶段收到「另一个故事」的新请求 → 结束当前流程按新请求重来
    # （提示语写明旧流程已结束，项目保留；新流程随后由下方「新请求」分支创建）
    if (
        _pending_unified
        and stage in (vw.STAGE_ASK_STYLE, vw.STAGE_ASK_SOURCE)
        and not vw.looks_like_script(text)
    ):
        new_story = vw.extract_story_name(text)
        old_story = state.get("project_name") or ""
        if old_story and new_story and new_story != old_story:
            vw.set_workflow_state(db, s, {})
            vw.set_pending_hint(
                db,
                s,
                f"（『{old_story}』的制作流程已结束，项目保留。）",
                flush=not defer_pending_hint,
            )
            stage = vw.STAGE_IDLE
            state = vw.get_workflow_state(s)

    # RS1：本条明显不是在回答风格/来源（查进度、导航、镜头级请求）→ 交给后续步骤。
    # 回复末尾的「还在等什么」由 chat() 从提示语通道追加。
    if _pending_unified and vw.is_non_answer(text, stage):
        name = state.get("project_name") or ""
        asking = "风格与画幅" if stage == vw.STAGE_ASK_STYLE else "剧本来源"
        vw.set_pending_hint(
            db,
            s,
            f"（『{name}』还在等你选择{asking}，回复『取消』可放弃这次制作。）",
            flush=not defer_pending_hint,
        )
        return None, None

    # 无故事名的『生成剧本』类请求（如『帮我生成剧本』）：友好询问想创作什么故事，
    # 避免落入流程操作路由报『未注册的流程操作』
    if stage in (vw.STAGE_IDLE, vw.STAGE_SCRIPT_CONFIRMED) and vw.is_bare_script_request(text):
        return (
            "好的，我可以帮您创作剧本。请告诉我：\n"
            "1. 想创作什么故事？（例如『小马过河』『龟兔赛跑』，或您自己的创意）\n"
            "您可以直接说『帮我生成一个小马过河的剧本』，我会为您安排后续流程。",
            {"workflow": "ask_story_name"},
        )

    # 用户直接贴完整剧本（如『生成视频：对应剧本是：# 标题…』）：
    # 剧本本身已声明风格与画幅，不能再询问偏好；开头引导语也不能被当成故事名。
    if (
        stage in (vw.STAGE_IDLE, vw.STAGE_SCRIPT_CONFIRMED, vw.STAGE_ASK_STYLE)
        and len(text.strip()) >= 50
        and vw.looks_like_script(text)
    ):
        script_body = vw.strip_script_lead_in(text)
        if vw.looks_like_script(script_body):
            style, orientation = vw.detect_style_and_orientation(script_body)
            if stage == vw.STAGE_ASK_STYLE:
                style = style or state.get("style")
                orientation = orientation or state.get("orientation")
            orientation = orientation or "9:16"
            project_name = (
                vw.extract_script_title(script_body)
                or (state.get("project_name") if stage == vw.STAGE_ASK_STYLE else None)
                or "未命名短剧"
            )
            existing = vw.find_project_by_name(db, project_name)
            if existing is not None:
                project_id = existing.id
                s.project_id = project_id
            else:
                from app.services.pipeline_tools import tool_create_project

                try:
                    created = tool_create_project(
                        db,
                        name=project_name,
                        aspect_ratio=orientation,
                        creation_type="novel",
                        description=f"剧本风格：{style}" if style else None,
                    )
                except Exception as e:
                    return (
                        f"自动创建项目失败：{e}。请稍后重试或手动创建项目。",
                        {"workflow": "create_failed"},
                    )
                project_id = created["project_id"]
                s.project_id = project_id
            new_state = {
                "stage": vw.STAGE_SCRIPT_DRAFT,
                "project_name": project_name,
                "project_id": project_id,
                "style": style,
                "orientation": orientation,
                "revision_count": 0,
                "script_draft": script_body,
            }
            vw.set_workflow_state(db, s, new_state)
            _card = _open_script_review(db, s, new_state)
            style_desc = f"，风格：{style}" if style else ""
            return (
                f"已识别为您提供的完整剧本，已按剧本信息创建项目『{project_name}』"
                f"（画幅 {orientation}{style_desc}）。\n"
                "剧本已收到。请您确认这份剧本是否可以？回复『可以』我将保存剧本；"
                "如需修改，请直接提出改进建议，我会按建议修改后再次请您确认。",
                {"workflow": "script_draft", "project_id": project_id, "confirmation": _card},
            )

    # 新请求：『生成一个小马过河的视频』
    # 只有工作流空闲/已完结阶段才处理新项目请求（查重 + 新建）：已存在则关联，不重复创建。
    # 进行中的阶段（ask_style / ask_script_source / wait_user_script / script_draft）里
    # 含故事名的消息是对当前流程的回应（如『小马过河的剧本不可以，改成…』），
    # 必须交给下方阶段处理器，落到确认/驳回分支，不能被查重模板劫持。
    story = vw.extract_story_name(text)
    if story and stage in (vw.STAGE_IDLE, vw.STAGE_SCRIPT_CONFIRMED):
        existing = vw.find_project_by_name(db, story)
        if existing is not None:
            s.project_id = existing.id
            # RS2：经 chat() 调用时项目绑定随本轮 ChatTurn.commit 落库；
            # 直接单测调用（defer_pending_hint=False）保持原有立即提交语义。
            if not defer_pending_hint:
                db.commit()
            return (
                f"项目『{existing.name}』已存在（项目 ID: {existing.id}），已为当前会话关联。"
                "您可以直接继续对话，例如完善剧本或推进制作流程。",
                {"workflow": "project_exists", "project_id": existing.id},
            )
        # 先询问剧本风格与画幅（竖屏/横屏），用户选择后再创建项目
        vw.set_workflow_state(
            db,
            s,
            {
                "stage": vw.STAGE_ASK_STYLE,
                "project_name": story,
                "revision_count": 0,
            },
        )
        return (
            f"好的，开始制作『{story}』。在创建项目前，请先告诉我您的偏好：\n"
            "1. 剧本风格：例如童话寓言、动画、真人实拍、喜剧、教育科普、冒险、温情治愈、古风国风等，也可以自由描述；\n"
            "2. 画幅：竖屏（9:16，适合手机短视频）还是横屏（16:9，适合横版播放）？\n"
            "请一并回复，例如『童话风格，竖屏』。",
            {"workflow": "ask_style"},
        )

    if stage == vw.STAGE_ASK_STYLE:
        style, orientation = vw.detect_style_and_orientation(text)
        if style is None or orientation is None:
            missing = []
            if style is None:
                missing.append("剧本风格（如童话寓言、动画、真人实拍、喜剧等，也可自由描述）")
            if orientation is None:
                missing.append("画幅（竖屏 9:16 或横屏 16:9）")
            return (
                "还需要确认以下信息：\n- " + "\n- ".join(missing) + "\n"
                "例如回复『童话风格，竖屏』。",
                {"workflow": "ask_style_again"},
            )
        from app.services.pipeline_tools import tool_create_project
        try:
            created = tool_create_project(
                db,
                name=state["project_name"],
                aspect_ratio=orientation,
                creation_type="novel",
                description=f"剧本风格：{style}",
            )
        except Exception as e:
            return f"自动创建项目失败：{e}。请稍后重试或手动创建项目。", {"workflow": "create_failed"}
        s.project_id = created["project_id"]
        state["stage"] = vw.STAGE_ASK_SOURCE
        state["project_id"] = created["project_id"]
        state["style"] = style
        state["orientation"] = orientation
        vw.set_workflow_state(db, s, state)
        return (
            f"已按您的偏好创建项目『{state['project_name']}』（风格：{style}，画幅 {orientation}，"
            f"项目 ID: {created['project_id']}）。\n"
            "接下来请选择剧本来源：\n"
            "1. 您自己输入剧本（直接把剧本发给我）；\n"
            "2. 我搜索网页资料，为您生成剧本。\n"
            "请回复 1 或 2，或直接说明您的选择。",
            {"workflow": "project_created", "project_id": created["project_id"], "style": style, "orientation": orientation},
        )

    if stage == vw.STAGE_ASK_SOURCE:
        # 用户直接把剧本贴进来（而不是回复 1/2）时，按「自己输入剧本」处理。
        # 不能因为没识别到数字选项就重复询问来源，否则用户必须先回复『1』才能继续。
        pasted_script = vw.strip_source_choice_prefix(text).strip()
        if vw.looks_like_script(pasted_script):
            state["stage"] = vw.STAGE_SCRIPT_DRAFT
            state["script_draft"] = pasted_script
            vw.set_workflow_state(db, s, state)
            _card = _open_script_review(db, s, state)
            return (
                "剧本已收到。请您确认这份剧本是否可以？回复『可以』我将保存剧本；"
                "如需修改，请直接提出改进建议，我会按建议修改后再次请您确认。",
                {"workflow": "script_draft", "confirmation": _card},
            )
        choice = vw.detect_script_source_choice(text)
        if choice == "user":
            state["stage"] = vw.STAGE_WAIT_USER_SCRIPT
            vw.set_workflow_state(db, s, state)
            return "好的，请直接输入或粘贴您的剧本内容，我会整理后请您确认。", {"workflow": "wait_user_script"}
        if choice == "web":
            project_name = state.get("project_name") or ""
            if v2:
                from app.services.chat.turn import AsyncSpec

                state["stage"] = vw.STAGE_SCRIPT_GENERATING
                vw.set_workflow_state(db, s, state, commit=False)
                spec = AsyncSpec(
                    kind="chat.video_script",
                    job_type="chat.video_script",
                    session_id=s.id,
                    project_id=state.get("project_id") or s.project_id,
                    link_task=True,
                    task_def={
                        "task_type": "video_script",
                        "title": f"为《{project_name}》写剧本",
                        "stage_key": "script",
                        "stage_name": "生成剧本",
                        "message": "正在搜索资料并创作剧本",
                    },
                    job_params={
                        "project_name": project_name,
                        "style": state.get("style"),
                        "orientation": state.get("orientation"),
                        "project_id": state.get("project_id") or s.project_id,
                    },
                    payload={"workflow": "script_generating"},
                )
                if async_out is not None:
                    async_out.append(spec)
                return (
                    f"正在为《{project_name}》写剧本，会先搜索网页资料再创作；"
                    "完成后会把剧本草稿发到对话里请你确认。回复『取消』可放弃这次制作。",
                    {"workflow": "script_generating"},
                )
            materials, urls = vw.search_web_materials(project_name, deadline=deadline)
            if not materials:
                return (
                    f"搜索『{project_name}』网页资料失败（网络不可达或无有效资料）。"
                    "您可以改为自己提供剧本，或稍后再让我搜索。",
                    {"workflow": "search_failed"},
                )
            try:
                draft = vw.generate_script_from_materials(
                    project_name,
                    materials,
                    style=state.get("style"),
                    orientation=state.get("orientation"),
                    timeout=_handler_timeout(),
                )
            except Exception as e:
                return f"剧本生成失败：{e}。您可以重试或改为自己提供剧本。", {"workflow": "generate_failed"}
            state["stage"] = vw.STAGE_SCRIPT_DRAFT
            state["script_draft"] = draft
            state["sources"] = urls
            vw.set_workflow_state(db, s, state)
            _card = _open_script_review(db, s, state)
            return (
                f"我已根据网页资料（{len(urls)} 个来源）生成剧本草稿：\n\n{draft}\n\n"
                "请您确认这份剧本是否可以？回复『可以』我将保存剧本；"
                "如需修改，请直接提出改进建议，我会按建议修改后再次请您确认。",
                {"workflow": "script_draft", "sources": urls, "confirmation": _card},
            )
        return (
            "请选择剧本来源：1. 您自己输入剧本；2. 我搜索网页资料生成剧本。也可以直接说明您的选择。",
            {"workflow": "ask_source_again"},
        )

    if stage == vw.STAGE_WAIT_USER_SCRIPT:
        stripped = text.strip()
        if len(stripped) < 50:
            return (
                "剧本内容似乎太短了。请粘贴完整剧本（含场次标题、对白），"
                "或直接说明您想改由我搜索网页资料生成。",
                {"workflow": "script_too_short"},
            )
        state["stage"] = vw.STAGE_SCRIPT_DRAFT
        state["script_draft"] = stripped
        vw.set_workflow_state(db, s, state)
        _card = _open_script_review(db, s, state)
        return (
            "剧本已收到。请您确认这份剧本是否可以？回复『可以』我将保存剧本；"
            "如需修改，请直接提出改进建议，我会按建议修改后再次请您确认。",
            {"workflow": "script_draft", "confirmation": _card},
        )

    if stage in (vw.STAGE_SCRIPT_DRAFT, vw.STAGE_WAIT_REVISION):
        # STAGE_WAIT_REVISION：用户已驳回但未给出修改要求，本条消息即修改说明，
        # 直接进入修改流程，不重复询问同一个『是否可以』
        confirm = (
            vw.detect_script_confirmation(text)
            if stage == vw.STAGE_SCRIPT_DRAFT
            else "revise"
        )
        if confirm == "ok":
            from app.services.pipeline_tools import tool_save_script
            from app.services import review_confirmation as rc

            result = tool_save_script(db, state["project_id"], state.get("script_draft") or "")
            state["stage"] = vw.STAGE_SCRIPT_CONFIRMED
            state.pop("script_draft", None)
            vw.set_workflow_state(db, s, state)
            version = result.get("version") if isinstance(result, dict) else None
            # 审核通过必须绑定明确版本：保存成功后登记 approved_version
            if version is not None and state.get("project_id"):
                rc.record_script_approval(
                    db, project_id=state["project_id"], version=version
                )
            return (
                f"剧本已保存（版本 v{version if version is not None else '最新'}）。"
                "下一步只能先做剧本解析：解析完成后才能确定角色、场景、道具与分镜数量，"
                "之后才进入资产库环节。回复『开始解析』我将发起剧本分析。",
                {"workflow": "script_saved", "script_version": version},
            )
        # 既未明确通过，也未命中否定/修改关键词时：只要用户给出了具体意见，
        # 就按修改要求处理（不再重复抛出同一个『是否可以』）；
        # 『再看看』等暂缓表达保持待审核，避免误改
        from app.services import review_confirmation as _rc_parse

        if confirm != "revise":
            _parsed = _rc_parse.parse_confirmation_response(text)
            if _parsed["resolution"] == "defer":
                return (
                    "好的，当前剧本继续保持待审核状态，不会启动后续生成。"
                    "你可以继续提出修改意见。",
                    {"workflow": "confirm_deferred"},
                )
            if len(text.strip()) < 4:
                return (
                    "请确认剧本是否可以：回复『可以』我将保存剧本；如需修改，请直接提出改进建议。",
                    {"workflow": "confirm_again"},
                )
            confirm = "revise"
        if confirm == "revise" and v2:
            from app.services import review_confirmation as rc
            from app.services.chat.turn import AsyncSpec

            _stale = rc.get_pending(db, s.id, domain="drama")
            if _stale is not None:
                rc.resolve(
                    db, _stale, resolution="revise", user_response=text, comment=text
                )
            state["stage"] = vw.STAGE_SCRIPT_GENERATING
            vw.set_workflow_state(db, s, state, commit=False)
            project_name = state.get("project_name") or ""
            spec = AsyncSpec(
                kind="chat.video_script_revise",
                job_type="chat.video_script_revise",
                session_id=s.id,
                project_id=state.get("project_id") or s.project_id,
                link_task=True,
                task_def={
                    "task_type": "video_script_revise",
                    "title": f"修改《{project_name}》剧本",
                    "stage_key": "script_revise",
                    "stage_name": "修改剧本",
                    "message": "正在按意见修改剧本",
                },
                job_params={
                    "project_name": project_name,
                    "style": state.get("style"),
                    "orientation": state.get("orientation"),
                    "project_id": state.get("project_id") or s.project_id,
                    "feedback": text,
                    "base_draft": state.get("script_draft") or "",
                },
                payload={"workflow": "script_generating"},
            )
            if async_out is not None:
                async_out.append(spec)
            return (
                "已开始按您的意见修改剧本，完成后会给你新的确认卡。",
                {"workflow": "script_generating"},
            )
        if confirm == "revise":
            try:
                revised = vw.revise_script(
                    state.get("project_name") or "",
                    state.get("script_draft") or "",
                    text,
                    style=state.get("style"),
                    orientation=state.get("orientation"),
                    timeout=_handler_timeout(),
                )
            except Exception as e:
                return f"剧本修改失败：{e}。请重试或直接说明修改方向。", {"workflow": "revise_failed"}
            state["script_draft"] = revised
            state["revision_count"] = int(state.get("revision_count") or 0) + 1
            vw.set_workflow_state(db, s, state)
            # 新版本重新提交审核：旧确认事项标记为 revision_requested，
            # 修改后的内容作为新版本创建独立的待确认事项（旧版本结论不被覆盖）
            from app.services import review_confirmation as rc

            # 上一版确认事项可能已被裁决（rejected / revision_requested），
            # 因此版本与轮次取自最近一条确认事项（含已裁决），而不是仅查 pending
            _stale = rc.get_pending(db, s.id, domain='drama')
            if _stale is not None:
                rc.resolve(
                    db, _stale, resolution="revise", user_response=text, comment=text
                )
            _last = rc.latest_review(db, s.id)
            # project_id 在两个链路中的来源不同：工作流 state 由生成流程写入，
            # 会话级对话则取自 AgentSession.project_id，二者回退取值避免 KeyError
            _pid = state.get("project_id") or s.project_id
            _latest_sv = rc.latest_script_version(db, _pid)
            _base_version = max(
                int(getattr(_last, "target_version", 0) or 0),
                _latest_sv.version if _latest_sv is not None else 0,
            )
            _next_version = _base_version + 1 if _base_version else None
            _next_round = int(getattr(_last, "round", 0) or 0) + 1
            _card = _open_script_review(
                db, s, state, target_version=_next_version, round_no=_next_round
            )
            return (
                f"已按您的建议修改剧本（第 {state['revision_count']} 次修改）：\n\n{revised}\n\n"
                "请再次确认这份剧本是否可以？回复『可以』我将保存剧本；仍需修改请继续提出建议。",
                {"workflow": "script_revised", "confirmation": _card},
            )
        return (
            "请确认剧本是否可以：回复『可以』我将保存剧本；如需修改，请直接提出改进建议。",
            {"workflow": "confirm_again"},
        )

    return None, None


_PENDING_LABELS = {
    'script': '剧本',
    'music_lyrics': '歌词',
    'music_params': '歌曲参数',
    'music_overwrite': '歌曲覆盖',
    'mv_params': 'MV 参数',
    'mv_overwrite': 'MV 覆盖',
    'mv_keyframes': 'MV 关键帧',
    'mv_chain_offer': 'MV 串联',
}


def _pending_label(confirmation) -> str:
    '''待确认事项的中文称谓（带版本号），不混用不同版本的审核状态。

    剧本尚未保存（无 ScriptVersion 行）时版本号为 0/空，此时称『剧本草稿』，
    不展示『第 0 版』这类不存在的版本，避免误导用户。
    '''
    target = confirmation.target_type or ''
    if target == 'script':
        version = confirmation.target_version
        if not version:
            return '剧本草稿'
        return f'剧本第 {version} 版'
    base = _PENDING_LABELS.get(target, '对象')
    version = confirmation.target_version
    if not version:
        return f'{base}草稿'
    return f'{base}第 {version} 版'


def _mentions_pending_target(text: str, pendings: list) -> bool:
    '''判断用户是否明确指代了某个待确认事项（版本号 / 对象类型）。'''
    lowered = (text or '').lower()
    for item in pendings:
        if item.target_version is not None:
            if ('第' + str(item.target_version) + '版') in lowered:
                return True
            if ('v' + str(item.target_version)) in lowered:
                return True
        head = (item.confirmation_type or '').split('_')[0]
        if head and head in lowered:
            return True
    return False


def _handle_pending_confirmation(
    db: Session,
    s: AgentSession,
    session_id: str,
    text: str,
    *,
    v2: bool = False,
    async_out: list | None = None,
) -> tuple[str | None, dict | None]:
    '''确认答复解析（Confirmation Intent Resolver），优先于普通意图识别。

    - 存在有效待确认事项时，用户的简短回答先解析为该事项的答复，
      不能因为回答太短就认为缺少上下文；
    - 明确否定 -> rejected：立即更新业务状态，不再重复询问同一问题，
      并由后端门禁阻断依赖审核通过的后续任务；
    - 否定且带修改要求 -> 直接进入修改流程，不再追问改什么；
    - 暂缓 -> deferred，保持待审核；
    - 不确定或多对象歧义 -> 只澄清，绝不默认通过。
    '''
    from app.services import review_confirmation as rc

    # P12 / MC4 / MC5：裁决覆盖短剧、音乐与 MV 三类卡，三个领域都有推进实现。
    from app.services.chat.domain_router import DOMAIN_DRAMA, DOMAIN_MUSIC, DOMAIN_MV

    _resolvable_domains = (DOMAIN_DRAMA, DOMAIN_MUSIC, DOMAIN_MV)
    pendings = [
        c
        for c in rc.list_pending_all(db, session_id)
        if rc.domain_of(c) in _resolvable_domains
    ]
    if not pendings:
        return None, None

    # P11：多卡时先按用户明确指代的版本 / 对象类型选卡；
    # 没有明确指代就只澄清，绝不擅自选择（pendings 按创建时间升序，默认取最新一张）。
    target = pendings[-1]
    if len(pendings) > 1:
        from app.services.chat.pending_resolver import match_pending

        target = match_pending(pendings, text)
        if target is None:
            # 没有明确指代：能解析出确定答复才澄清，否则回落主对话
            if rc.parse_confirmation_response(text)['resolution'] == 'unclear':
                return None, None
            lines = [
                f'{i}. {_pending_label(c)}（待确认问题：{c.question or "未记录"}）'
                for i, c in enumerate(pendings, 1)
            ]
            return (
                '当前有多个待确认事项，请明确您指的是哪一项：\n' + '\n'.join(lines),
                {'route_action': 'confirmation_clarify', 'pending_count': len(pendings)},
            )

    # 剥掉『第 N 版』这类指代前缀，肯定词才能被解析器的 ^ 锚定规则命中
    from app.services.chat.pending_resolver import (
        pending_resolver,
        strip_target_reference,
    )

    parsed = rc.parse_confirmation_response(strip_target_reference(text, target))
    resolution = parsed['resolution']
    if resolution == 'unclear':
        # 不猜测：回落主对话，由上下文注入的待确认提示辅助理解
        return None, None

    # P25：裁决与后续推进统一委托 PendingResolver，与按钮接口共用同一套逻辑；
    # 提交事务由 chat() 统一负责（P26），这里只产出助手回复与 payload。
    _result = pending_resolver.apply(
        db,
        s,
        target,
        action=resolution,
        comment=parsed.get('revision_request'),
        user_response=text,
        matched_by='pending_confirmation',
        v2=v2,
    )
    _spec = getattr(_result, "async_spec", None)
    if _spec is not None and async_out is not None:
        async_out.append(_spec)
    return _result.reply, _result.payload


@router.post("/{session_id}/attachments", status_code=201)
async def upload_attachments(
    session_id: str,
    files: list[UploadFile] = File(...),
    db: Session = Depends(get_db),
) -> dict:
    """上传聊天参考图（多图参考生图/生视频）：单次最多 9 张、单张 ≤20MB。

    文件按会话隔离存到 `media_dir/agent_attachments/{session_id}/`，
    返回的 id 在 chat 请求的 `attachments` 里回传即可挂到用户消息上。
    """
    s = _get_session(db, session_id)
    if s.status == "archived":
        raise biz_error(code="session_archived", http=409, message="会话已归档，不能上传附件")
    if not files:
        raise biz_error(code="invalid_request", http=422, message="请选择要上传的图片或音频")
    if len(files) > _ATTACH_MAX_FILES:
        raise biz_error(
            code="invalid_request",
            http=422,
            message=f"单次最多上传 {_ATTACH_MAX_FILES} 个附件",
        )

    root = _attachment_root(session_id)
    root.mkdir(parents=True, exist_ok=True)
    items: list[dict] = []
    for upload in files:
        original = Path(upload.filename or "").name
        suffix = Path(original).suffix.lower()
        if suffix not in _ATTACH_EXTS:
            raise biz_error(
                code="invalid_attachment",
                http=422,
                message=(
                    "仅支持 PNG/JPG/WEBP/GIF 图片，或 MP3/WAV/M4A/AAC/FLAC 音频："
                    f"{original or '未命名文件'}"
                ),
            )
        is_audio = suffix in _AUDIO_ATTACH_EXTS
        limit = (
            int(get_settings().mv_audio_max_bytes)
            if is_audio
            else _ATTACH_MAX_BYTES
        )
        data = await upload.read()
        if not data:
            raise biz_error(code="invalid_attachment", http=422, message=f"文件为空：{original}")
        if len(data) > limit:
            kind = "音频" if is_audio else "图片"
            raise biz_error(
                code="invalid_attachment",
                http=422,
                message=f"单个{kind}不能超过 {limit // (1024 * 1024)}MB：{original}",
            )
        file_name = f"{uuid4().hex}{suffix}"
        (root / file_name).write_bytes(data)
        items.append(
            {
                "id": file_name,
                "name": original or file_name,
                "url": _attachment_url(session_id, file_name),
                "size": len(data),
                "mime": mimetypes.guess_type(file_name)[0] or "application/octet-stream",
            }
        )
    return {"items": items}


@router.get("/{session_id}/attachments/{file_name}")
def get_attachment(session_id: str, file_name: str, db: Session = Depends(get_db)) -> FileResponse:
    """读取聊天参考图（仅允许本会话上传目录内的图片文件）。"""
    _get_session(db, session_id)
    if not _ATTACH_NAME_RE.match(file_name):
        raise biz_error(code="attachment_not_found", http=404, message="附件不存在")
    path = _attachment_root(session_id) / file_name
    if not path.is_file():
        raise biz_error(code="attachment_not_found", http=404, message="附件不存在")
    return FileResponse(
        path,
        media_type=mimetypes.guess_type(file_name)[0] or "application/octet-stream",
    )


_RUNTIME_TICK_GUARD = threading.Lock()
_RUNTIME_TICK_INFLIGHT: set[str] = set()


def _runtime_goal_cursor(db: Session, goal_id: str):
    """读取 Goal 状态与当前 active plan 的步骤游标（只读，用于单入口复核）。"""
    db.expire_all()
    goal = db.get(AgentGoal, goal_id)
    if goal is None:
        return None, None, ()
    plan = db.scalar(
        select(AgentPlan)
        .where(AgentPlan.goal_id == goal_id, AgentPlan.status == "active")
        .order_by(AgentPlan.revision.desc())
    )
    if plan is None:
        return goal.status, None, ()
    rows = db.execute(
        select(AgentPlanStep.step_index, AgentPlanStep.status)
        .where(AgentPlanStep.plan_id == plan.id)
        .order_by(AgentPlanStep.step_index)
    ).all()
    return goal.status, plan.id, tuple((r[0], r[1]) for r in rows)


def _chat_runtime_tick(db: Session, goal_id: str, *, trigger: str = "chat"):
    """R7：同一 Goal 同时只允许一个活动 tick（聊天同步入口）。

    不加新表：进程内单飞集合 + 进入前复核 Goal.status 与 plan 步骤游标；
    已有 tick 在推进时，第二个并发请求直接让出（返回 None），由调用方走普通回复，
    不重复推进同一 Goal。v1 路径仍使用原有 agent_runtime.tick。
    """
    from app.services import agent_runtime

    with _RUNTIME_TICK_GUARD:
        if goal_id in _RUNTIME_TICK_INFLIGHT:
            return None
        status, plan_id, cursor = _runtime_goal_cursor(db, goal_id)
        if status != "active":
            return None
        _RUNTIME_TICK_INFLIGHT.add(goal_id)

    try:
        # 加锁后再次复核：状态可能已被上一条并发请求推进为终态/暂停
        status2, plan_id2, cursor2 = _runtime_goal_cursor(db, goal_id)
        if status2 != "active":
            return None
        if plan_id2 == plan_id and plan_id2 is not None and cursor2 and cursor:
            if all(st == "succeeded" for _, st in cursor2) and any(st != "succeeded" for _, st in cursor):
                return None
        return agent_runtime.tick(None, goal_id, trigger=trigger, db=db)
    finally:
        with _RUNTIME_TICK_GUARD:
            _RUNTIME_TICK_INFLIGHT.discard(goal_id)


def _chat_runtime_loop_start(db: Session, session_id: str, runner, tick_fn):
    """R7：v2 新计划入口的单入口保护（并发到达时只允许一个推进）。"""
    key = f"loop:{session_id}"
    with _RUNTIME_TICK_GUARD:
        if key in _RUNTIME_TICK_INFLIGHT:
            return None
        from app.services.goal_manager import get_active_goal

        active = get_active_goal(db, session_id)
        reuse_goal_id = None
        if active is not None:
            status, _plan_id, cursor = _runtime_goal_cursor(db, active.goal_id)
            if status == "active" and cursor:
                reuse_goal_id = active.goal_id
        _RUNTIME_TICK_INFLIGHT.add(key)
    try:
        if reuse_goal_id is not None:
            db.commit()
            return tick_fn(db, reuse_goal_id)
        return runner()
    finally:
        with _RUNTIME_TICK_GUARD:
            _RUNTIME_TICK_INFLIGHT.discard(key)


def _handle_agent_goal_control(
    db: Session,
    s: AgentSession,
    session_id: str,
    user_msg: AgentMessage,
    *,
    control: str,
    task,
    unified_task,
    intent,
    resolved,
    tick_fn=None,
) -> dict | None:
    """暂停 / 继续 / 取消当前 active Goal（Phase B B9）。"""
    from app.services import agent_runtime
    from app.services.goal_manager import get_active_goal

    goal = get_active_goal(db, session_id)
    if goal is None:
        return None

    if control == "pause":
        outcome = agent_runtime.pause_goal(db, goal.goal_id)
        reply = "已暂停当前任务。已经提交的生成任务不会被取消，完成后状态照常记录；回复「继续当前任务」可恢复。"
    elif control == "resume":
        outcome = agent_runtime.resume_goal_control(db, goal.goal_id)
        if outcome.get("ok"):
            db.commit()
            tick_result = (
                tick_fn(db, goal.goal_id)
                if tick_fn is not None
                else agent_runtime.tick(None, goal.goal_id, trigger="chat", db=db)
            )
            if tick_result is None:
                reply = "当前任务正在推进中，请稍候。"
            else:
                reply = tick_result.message or "已恢复当前任务，正在继续推进。"
        else:
            reply = "当前任务已经结束，无法恢复。"
    else:
        outcome = agent_runtime.cancel_goal_run(db, goal.goal_id, reason="用户在对话中取消")
        reply = "已取消当前任务：在途生成任务与待审批申请都已取消，执行记录保留。"

    if not outcome.get("ok"):
        reply = f"当前任务状态为 {outcome.get('status') or '已结束'}，无法执行该操作。"

    lifecycle = (
        "cancelled" if control == "cancel"
        else ("paused" if control == "pause" else "running")
    )

    from app.services import parent_agent, task_orchestrator

    if task is not None:
        if control == "cancel":
            parent_agent.cancel_task(db, task, "agent_goal_cancelled")
        elif task.status == "pending":
            parent_agent.transition_task(db, task, "running", result_summary=reply[:2000])
    if unified_task is not None:
        if control == "cancel":
            task_orchestrator.cancel_task(db, unified_task, reason="agent_goal_cancelled")
        else:
            task_orchestrator.set_task_step(
                db, unified_task, step=lifecycle, message=reply[:500]
            )

    # FX2：统一取号（不再手工 max(seq)+1）
    from app.services.chat.messages import append_session_message

    assistant_msg = append_session_message(
        db,
        session_id,
        role="assistant",
        content=reply,
        payload=_build_assistant_payload(
            {
                "intent": intent.intent,
                "route_action": "agent_runtime_control",
                "control": control,
                "goal_id": goal.goal_id,
                "lifecycle_state": lifecycle,
                "task_id": task.id if task is not None else None,
                "task_status": task.status if task is not None else None,
                "reply_to": user_msg.id,
            },
            unified_task=unified_task,
            db=db,
        ),
        session=s,
        emit_event=True,
    )
    db.commit()
    db.refresh(assistant_msg)
    return {
        "user_message": AgentMessageOut.model_validate(user_msg).model_dump(mode="json"),
        "assistant_message": AgentMessageOut.model_validate(assistant_msg).model_dump(mode="json"),
    }


def _handle_budget_raise(
    db: Session,
    s: AgentSession,
    session_id: str,
    user_msg: AgentMessage,
    *,
    field: str,
    value: int,
    task,
    unified_task,
    intent,
    tick_fn=None,
) -> dict | None:
    """C7：对话内直接提高目标预算，解除等待态并立即继续推进一次。"""
    from app.services import agent_runtime
    from app.services.goal_budget import budget_payload_by_id, set_limits
    from app.services.goal_manager import get_active_goal

    goal = get_active_goal(db, session_id)
    if goal is None:
        return None

    budget, error = set_limits(db, goal.goal_id, **{field: value})
    if error == "cannot_lower_below_usage":
        reply = "新上限不能低于当前已用量，请给出更大的数字。"
    elif error is not None:
        return None
    else:
        db.commit()
        tick_result = (
            tick_fn(db, goal.goal_id)
            if tick_fn is not None
            else agent_runtime.tick(None, goal.goal_id, trigger="chat", db=db)
        )
        if tick_result is None:
            reply = "当前任务正在推进中，请稍候。"
        else:
            reply = tick_result.message or "已提高预算上限，正在继续推进。"

    from app.services import parent_agent, task_orchestrator

    if task is not None and task.status == "pending":
        parent_agent.transition_task(db, task, "running", result_summary=reply[:2000])
    if unified_task is not None:
        task_orchestrator.set_task_step(db, unified_task, step="running", message=reply[:500])

    # FX2：统一取号（不再手工 max(seq)+1）
    from app.services.chat.messages import append_session_message

    assistant_msg = append_session_message(
        db,
        session_id,
        role="assistant",
        content=reply,
        payload=_build_assistant_payload(
            {
                "intent": intent.intent,
                "route_action": "agent_runtime_budget",
                "goal_id": goal.goal_id,
                "budget": budget_payload_by_id(db, goal.goal_id),
                "reply_to": user_msg.id,
            },
            unified_task=unified_task,
            db=db,
        ),
        session=s,
        emit_event=True,
    )
    db.commit()
    db.refresh(assistant_msg)
    return {
        "user_message": AgentMessageOut.model_validate(user_msg).model_dump(mode="json"),
        "assistant_message": AgentMessageOut.model_validate(assistant_msg).model_dump(mode="json"),
    }


def _handle_chat_review(
    db: Session, s: AgentSession, session_id: str, text: str, *, tick_fn=None
) -> tuple[str | None, dict | None]:
    """D7：Goal 停在 review_gate 等待时，把 /chat 中的审核答复应用到已展示的具体版本。

    返回 (None, None) 表示「不是审核答复 / 当前不在等待审核」，调用方按原有链路处理。
    任何不确定都只回复澄清，不写任何审核结论。
    """
    from app.services import agent_reply, agent_runtime, chat_review
    from app.services.goal_manager import get_active_goal, get_goal_by_id
    from app.services.planner import get_plan_steps

    if not s.project_id:
        return None, None
    goal = get_active_goal(db, session_id)
    if goal is None:
        return None, None
    result = chat_review.handle_review_reply(
        db, session_id=session_id, goal=goal, content=text
    )
    if result is None:
        return None, None

    if not result.applied:
        # 「继续上次的任务」不是审核结论：交回原链路推进并重新展示审核目标，
        # 否则等待审核期间所有消息都会被当成本轮审核答复而无法继续。
        from app.services.goal_spec import is_continue_request

        if is_continue_request(text):
            return None, None
        # 澄清 / 暂缓：不改业务状态，只给出确定性说明
        return chat_review.render_apply_reply(result), {
            "route_action": "agent_review",
            "approval": None,
            "goal_id": goal.goal_id,
            "lifecycle_state": "waiting_approval",
            "review_applied": [],
            "review_skipped": result.skipped,
            "review_clarification": result.clarification,
        }

    # 审核结论落库后，用同一个 Session 推进一次 Agent（聊天触发）
    db.commit()

    def _tick_once():
        if tick_fn is not None:
            return tick_fn(db, goal.goal_id)
        return agent_runtime.tick(None, goal.goal_id, trigger="chat", db=db)

    tick_view = _tick_once()
    # 审核通过后计划会继续往下走；若本次 tick 仍可推进则再补推（最多 3 次）
    for _ in range(2):
        if tick_view is None or getattr(tick_view, "busy", False):
            break
        state = getattr(tick_view, "lifecycle_state", "") or getattr(
            tick_view, "status", ""
        )
        if state != "running":
            break
        tick_view = _tick_once()

    if tick_view is None:
        reply = chat_review.render_apply_reply(result)
        if reply:
            reply = f"{reply}\n当前任务正在推进中，请稍候查看最新状态。"
        else:
            reply = "当前任务正在推进中，请稍候查看最新状态。"
        return reply, {
            "route_action": "agent_review",
            "approval": None,
            "goal_id": goal.goal_id,
            "plan_id": None,
            "lifecycle_state": "running",
            "review_applied": result.applied,
            "review_skipped": result.skipped,
            "review_clarification": result.clarification,
            "tick": None,
        }

    plan_id = getattr(tick_view, "plan_id", None)
    steps_after = get_plan_steps(db, plan_id) if plan_id else []
    lifecycle = getattr(tick_view, "lifecycle_state", "") or getattr(
        tick_view, "status", ""
    )
    reply = chat_review.render_apply_reply(result)
    tick_reply = agent_reply.render_tick_reply(
        tick_view, goal=get_goal_by_id(db, goal.goal_id), plan_steps=steps_after
    )
    if tick_reply:
        reply = f"{reply}\n{tick_reply}" if reply else tick_reply
    return reply, {
        "route_action": "agent_review",
        "approval": None,
        "goal_id": goal.goal_id,
        "plan_id": plan_id,
        "lifecycle_state": lifecycle,
        "review_applied": result.applied,
        "review_skipped": result.skipped,
        "review_clarification": result.clarification,
        "tick": tick_view.to_dict() if hasattr(tick_view, "to_dict") else None,
    }


def _handle_agent_runtime_route(
    db: Session,
    s: AgentSession,
    session_id: str,
    user_msg: AgentMessage,
    *,
    task,
    unified_task,
    route,
    content: str,
    intent,
    resolved,
    tick_fn=None,
) -> "object | None":
    """把「多步生产类请求」交给 Agent Runtime（Phase B B6，开关后面）。

    返回 None 表示未接管（调用方继续原有 /chat 分支）。
    命中时同步执行第一次 tick（遇到等待态立即返回，受 MAX_STEPS 与 60 秒上限约束），
    并用确定性模板生成回复；助手消息 payload 携带 route_action="agent_runtime"
    以及 goal_id / plan_id / lifecycle_state / tick。
    """
    from app.services import agent_reply, agent_runtime, chat_review
    from app.services.agent_runtime_router import RuntimeRoute
    from app.services.goal_manager import get_active_goal, get_goal_by_id
    from app.services.planner import get_plan_steps

    assert isinstance(route, RuntimeRoute)

    if route.goal_type == "clarify":
        # C2：目标无法确定时不猜测，交给 /chat 的澄清分支直接回复
        return None

    goal_id: str | None
    plan_id: str | None
    if route.goal_type == "continue":
        # 继续上次的任务：不生成新计划，只推进当前 active Goal
        active = get_active_goal(db, session_id)
        if active is None:
            return None
        db.commit()
        tick_result = (
            tick_fn(db, active.goal_id)
            if tick_fn is not None
            else agent_runtime.tick(None, active.goal_id, trigger="chat", db=db)
        )
        if tick_result is None:
            return None
        goal_id, plan_id = active.goal_id, tick_result.plan_id
        tick_view = tick_result
    else:
        import time as _time

        settings = get_settings()
        # C2：GoalSpec 是计划生成的唯一输入（指纹、成功标准都由它推导）
        _spec = getattr(route, "spec", None)
        loop_runner = lambda: agent_runtime.run_agent_loop(  # noqa: E731
            db,
            session_id=session_id,
            description=content,
            project_id=s.project_id,
            goal_type="user_request",
            constraints=None if _spec is not None else (
                {"scope": route.scope} if route.scope else None
            ),
            success_criteria=None if _spec is not None else [
                {"target_stage": route.target_stage, "scope": route.scope}
            ],
            spec=_spec,
            agent_task_id=task.id if task is not None else None,
            task_id=unified_task.id if unified_task is not None else None,
            max_steps=int(getattr(settings, "agent_max_steps_per_tick", 10) or 10),
            deadline=_time.monotonic()
            + float(getattr(settings, "agent_tick_timeout_seconds", 60.0) or 60.0),
        )
        if tick_fn is not None:
            loop_result = _chat_runtime_loop_start(db, session_id, loop_runner, tick_fn)
            if loop_result is None:
                return None
        else:
            loop_result = loop_runner()
        goal_id, plan_id = loop_result.goal_id, loop_result.plan_id
        tick_view = loop_result

    if goal_id is None:
        return None

    lifecycle = getattr(tick_view, "lifecycle_state", "") or getattr(tick_view, "status", "")
    tick_payload = tick_view.to_dict()

    # 步骤列表供确定性回复列出实体/镜头名称（只读事实，不调 LLM）
    plan_steps = get_plan_steps(db, plan_id) if plan_id else []
    goal_obj = get_goal_by_id(db, goal_id)
    reply = agent_reply.render_tick_reply(tick_view, goal=goal_obj, plan_steps=plan_steps)

    # D7：等待人工审核时，把本轮展示给用户的审核目标（asset_id + version）
    # 固化进助手消息；后续 /chat 只对这些具体版本生效（chat_review 会校验 step_id）。
    review_payload = None
    if lifecycle == "waiting_approval":
        _review_step = chat_review.waiting_review_step(db, goal_id)
        if _review_step is not None:
            review_payload = chat_review.build_review_payload(db, _review_step)
            reply = chat_review.render_review_reply(review_payload)

    # 任务状态流转：只按真实结果流转（与现有 GUIDE 分支口径一致）。
    # FX2：抽成 pre_write，交给 _persist_assistant_reply —— 提交遇 seq 冲突回滚后
    # 会重新加载任务并重跑这一段，保证重放与首次提交等价。
    from app.services import parent_agent, task_orchestrator

    def _apply_task_flow(_task, _unified) -> None:
        if _task is not None:
            if lifecycle == "completed":
                parent_agent.complete_task(db, _task, reply[:2000])
            elif lifecycle == "failed":
                parent_agent.fail_task(db, _task, reply[:2000])
            elif lifecycle == "cancelled":
                parent_agent.cancel_task(db, _task, "agent_runtime_cancelled")
            elif lifecycle == "waiting_approval":
                parent_agent.transition_task(db, _task, "waiting_approval", result_summary=reply[:2000])
            elif _task.status == "pending":
                parent_agent.transition_task(db, _task, "running", result_summary=reply[:2000])
        if _unified is not None:
            if lifecycle == "completed":
                task_orchestrator.complete_task(db, _unified, summary=reply[:2000])
            elif lifecycle == "failed":
                task_orchestrator.fail_task(
                    db, _unified, error_code="agent_runtime_failed", error_msg=reply[:2000]
                )
            elif lifecycle == "cancelled":
                task_orchestrator.cancel_task(db, _unified, reason="agent_runtime_cancelled")
            else:
                task_orchestrator.set_task_step(
                    db, _unified, step=lifecycle or "running", message=reply[:500]
                )

    def _payload(_task, _unified) -> dict:
        return _build_assistant_payload(
            {
                "intent": intent.intent,
                "intent_reason": intent.reason,
                "intent_classified": intent.classified,
                "route_action": "agent_runtime",
                "intent_goal": intent.goal,
                "risk_level": intent.risk_level,
                "confidence": intent.confidence,
                "intent_subcategory": intent.subcategory,
                "confidence_tier": intent.confidence_tier,
                "route_exit": intent.route_exit,
                "approval": None,
                "intent_resolution": {
                    "resolution_path": resolved.resolution_path,
                    "target": resolved.target,
                    "requires_clarification": resolved.requires_clarification,
                    "clarification_code": resolved.clarification_code,
                    "subcategory": resolved.subcategory,
                    "confidence_tier": resolved.confidence_tier,
                },
                "task_id": _task.id if _task is not None else None,
                "task_status": _task.status if _task is not None else None,
                # Agent Runtime 载荷（B8：前端据此展示目标卡片与计划步骤）
                "goal_id": goal_id,
                "plan_id": plan_id,
                "lifecycle_state": lifecycle,
                "tick": tick_payload,
                # D7：等待审核时展示的目标快照（asset_id + version）
                "review": review_payload,
                "reply_to": user_msg.id,
            },
            unified_task=_unified,
            db=db,
        )

    # RS2：不再在此处自行提交，返回 TurnResult 由 chat() 的 ChatTurn.commit 统一落库。
    # 任务引用用 ID 字典：seq 冲突重放后按 ID 取回重建的任务对象。
    from app.services.chat.turn import TurnResult

    _task_ref = (
        {
            "agent_task_id": task.id,
            "unified_task_id": unified_task.id if unified_task is not None else None,
        }
        if task is not None
        else None
    )
    return TurnResult(
        reply=reply,
        payload=_payload,
        task=_task_ref,
        pre_write=_apply_task_flow,
        reply_to=user_msg.id,
        emit_event=True,
    )


def _append_pending_hint(reply: str | None, s: AgentSession) -> str:
    """在回复末尾追加上一轮挂起事项的提示（RS1）。

    提示语由视频工作流在「查进度 / 换故事 / 已过期」时登记进会话状态，
    这里统一取出一次，保证不论本条最终由哪个处理器回复，用户都能看到
    『还有一件事没做完』或『上一轮已自动结束』。
    """
    from app.services import video_workflow as _vw_hint

    hint = _vw_hint.pop_pending_hint(s)
    text = reply or ""
    if not hint or hint in text:
        return text
    return f"{text}\n\n{hint}" if text.strip() else hint


def _v2_user_msg_commit(db) -> None:
    """v2 消息写入提交回调（services/chat 内禁止直接提交，统一由入口层执行）。"""
    db.commit()


def _v2_turn_commit(turn, result):
    """v2 统一提交回调：唯一提交点仍为 ChatTurn.commit。"""
    return turn.commit(result)


def _v2_run_main_answer(ec) -> dict:
    """v2 chat.answer 执行器复用的主对话实现（与 chat_v1 主对话段同源）。"""
    from types import SimpleNamespace

    db = ec.turn.db
    s = ec.turn.session
    session_id = ec.turn.session_id
    turn = ec.turn
    user_msg = ec.shared["user_msg"]
    payload = ec.shared["payload"]
    attachments = ec.turn.attachments
    intent = ec.intent
    resolved = ec.resolved
    action = None
    nav_request = None
    max_seq = max(0, int(user_msg.seq or 1) - 1)
    _trace = ec.turn.trace
    _chat_budget = turn.budget
    _domain_decision = SimpleNamespace(
        domain=ec.shared.get("domain") or "drama", strong=True
    )

    from app.services import parent_agent, task_orchestrator
    from app.services.chat.domain_router import DOMAIN_DRAMA
    from app.services.chat.turn import TurnResult

    def _trace_block() -> dict:
        return ec.shared["trace_block"]()

    def _mark(handled_by: str, *, domain: str | None = None, intent: str | None = None) -> None:
        ec.shared["mark"](handled_by, domain=domain, intent=intent)

    def _remaining_budget() -> float:
        return turn.remaining_budget()

    def _llm_call_timeout() -> float:
        return turn.llm_timeout()

    def _append_pending_hint(reply: str | None, session=None) -> str:
        return ec.shared["append_hint"](reply)

    # 1.5 关联项目时注入真实项目上下文（只读工具查询，不触发任何生成）
    # 审计要求（单 Agent 方案 §10/§16）：每次工具调用落一条 role=tool_event 消息，
    # payload 记录 tool_name/args/ok/error_code/duration_ms；tool_event 不进入对话上下文
    # （历史窗口仅取 user/assistant），仅作审计与追踪用途
    system_prompt = get_prompt("director_system")
    # 本轮可展示的资产引用（供前端气泡内渲染缩略图；只含 asset_id 等元数据，
    # 不含文件系统路径，前端经 /api/assets/{id}/file?thumb=true 取图）
    asset_refs: list[dict] = []
    exposed_tools: list[str] | None = None
    budget = None
    _audit_cbs: list = []
    if s.project_id and _domain_decision.domain == DOMAIN_DRAMA:
        from app.services.agent_tools import execute_tool, get_allowed_tools
        from app.services.progress import derive_progress

        # 意图-工具映射（B 档）：只执行当前意图候选的工具，降低选错/越权/Token 消耗；
        # 识别失败降级为 query 时映射到全部只读工具，行为与阶段 E 一致
        # C6：按项目当前制作阶段裁剪尚不可用的只读工具；有运行中目标时额外暴露目标状态查询
        project = db.get(Project, s.project_id)
        _project_stage = derive_progress(db, project)[2] if project is not None else None
        has_active_goal = (
            db.scalars(
                select(AgentGoal.id)
                .where(AgentGoal.session_id == session_id, AgentGoal.status == "active")
                .limit(1)
            ).first()
            is not None
        )
        allowed_tools = get_allowed_tools(
            intent.intent,
            project_stage=_project_stage,
            has_active_goal=has_active_goal,
        )
        exposed_tools = list(allowed_tools)
        ctx_lines: list[str] = []
        base_tools = [
            ("project_overview", {"project_id": s.project_id}),
            ("asset_stats", {"project_id": s.project_id}),
            ("list_jobs", {"project_id": s.project_id, "limit": 5}),
        ]
        # 资产缩略图仅在用户明确想看图片/视频时注入，避免每条消息都附带缩略图（UI 噪音 +
        _asset_hint = ("图", "视频", "片段", "素材", "缩略", "画面", "看看", "长什么样")
        if any(k in payload.content for k in _asset_hint):
            base_tools.append(
                (
                    "list_assets",
                    {"project_id": s.project_id, "limit": 6},
                )
            )
        from app.services.agent_context_tools import build_read_tool_calls, format_tool_context

        tool_calls = []
        # 硬性预算（agent_governance）：单轮工具调用数/总耗时/上下文字符数上限，
        # 超限安全降级（跳过后续工具调用），违规记录进 violations 供审计
        from app.services.agent_governance import ToolBudget

        budget = ToolBudget()

        def _run(tool_name: str, tool_args: dict):
            """执行受控工具并记录（不在 allowed_tools 内或预算超限的不执行）。"""
            if tool_name not in allowed_tools:
                return None
            violation = budget.check_before(tool_name)
            if violation:
                budget.violations.append(violation)
                return None
            result = execute_tool(db, tool_name, **tool_args)
            budget.record(result.duration_ms)
            tool_calls.append((tool_name, tool_args, result))
            return result

        for tool_name, tool_args in base_tools:
            _run(tool_name, tool_args)
        # 读工具调用（意图驱动）：进度快照 / 解析状态 / 实体与镜头清单 / 失败任务诊断
        # 统一走注册表里的只读工具，保证 Agent 侧与页面接口同口径，不再重复实现统计逻辑
        for tool_name, tool_args in build_read_tool_calls(payload.content, s.project_id):
            result = _run(tool_name, tool_args)
            if result is not None and result.ok and result.data:
                ctx_lines.append(format_tool_context(tool_name, result))
        overview = next((r for n, _, r in tool_calls if n == "project_overview"), None)
        stats = next((r for n, _, r in tool_calls if n == "asset_stats"), None)
        jobs = next((r for n, _, r in tool_calls if n == "list_jobs"), None)
        assets = next((r for n, _, r in tool_calls if n == "list_assets"), None)
        # 工具调用审计落库（LLM 失败也不丢失审计记录）。
        # RS2：改走 TurnResult.side_tx —— ChatTurn.commit 在主事务之前用独立小事务
        # 逐条提交；LLM 失败分支同样通过 turn.commit(persist=False) 提交审计与任务失败态。
        from app.services.chat.messages import append_session_message as _append_audit

        for tool_name, tool_args, result in tool_calls:
            _audit_cbs.append(
                lambda _s, _tn=tool_name, _ta=tool_args, _r=result: _append_audit(
                    _s,
                    session_id,
                    role="tool_event",
                    content="",
                    payload={
                        "tool_name": _tn,
                        "args": _ta,
                        "ok": _r.ok,
                        "error_code": _r.error_code,
                        "duration_ms": _r.duration_ms,
                    },
                    emit_event=False,
                )
            )
        if overview is not None and overview.ok and overview.data:
            d = overview.data
            ctx_lines.append(
                f"当前关联项目：{d['name']}（{d['id']}），状态 {d['status']}，"
                f"制作阶段 {d['current_stage']}，镜头进度 {d['shot_done']}/{d['shot_total']}"
            )
        if stats is not None and stats.ok and stats.data:
            by_type = ", ".join(f"{k}×{v}" for k, v in stats.data["by_type"].items()) or "无"
            ctx_lines.append(f"项目资产统计：{by_type}（共 {stats.data['total']} 项）")
        if jobs is not None and jobs.ok and jobs.data and jobs.data["count"] > 0:
            job_lines = ", ".join(
                f"{j['job_type']}({j['status']}" + (f"/{j['error_code']}" if j.get("error_code") else "") + ")"
                for j in jobs.data["items"]
            )
            ctx_lines.append(f"最近任务（新→旧）：{job_lines}")
        if assets is not None and assets.ok and assets.data and assets.data["count"] > 0:
            # 资产清单：注入文本上下文，并收集 asset_refs 供前端气泡渲染缩略图
            asset_refs = [
                {
                    "asset_id": it["asset_id"],
                    "asset_type": it["asset_type"],
                    "name": it["name"],
                    "has_thumb": it["has_thumb"],
                }
                for it in assets.data["items"]
            ]
            asset_lines = ", ".join(
                f"{it['asset_type']}({it['name']} v{it['version']})"
                for it in assets.data["items"][:6]
            )
            ctx_lines.append(
                f"最近生成的资产（新→旧，本次展示 {assets.data['count']} 项）：{asset_lines}"
            )
        if ctx_lines:
            # 上下文预算：工具上下文总字符数超限时从尾部丢弃（保留高优先级的概览/统计），
            # 违规记录进 budget.violations 供审计
            kept: list[str] = []
            for line in ctx_lines:
                if budget.context_allowed(len(line) + 1):
                    kept.append(line)
                    budget.record_context(len(line) + 1)
                else:
                    budget.violations.append(f"context_overflow:dropped_line_chars={len(line)}")
            if kept:
                system_prompt += "\n以下是当前关联项目的真实状态（由系统查询提供，回答项目相关问题以此为准）：\n" + "\n".join(
                    kept
                )

    # 2. 加载历史窗口（仅 user/assistant 参与对话上下文）
    history = (
        db.scalars(
            select(AgentMessage)
            .where(
                AgentMessage.session_id == session_id,
                AgentMessage.role.in_(["user", "assistant"]),
                AgentMessage.seq <= max_seq + 1,
            )
            .order_by(AgentMessage.seq.desc())
            .limit(_CHAT_HISTORY_WINDOW)
        )
        .unique()
        .all()
    )[::-1]
    # 2.5 会话长期记忆：摘要注入系统提示词；窗口外未摘要消息达阈值时 LLM 压缩落库
    # （压缩失败不阻断对话：保留旧摘要，短期窗口照常工作；随主流程事务一起提交）
    from app.services.session_memory import build_summary_context, maybe_compress_session

    summary_ctx = build_summary_context(s)
    if summary_ctx:
        system_prompt += "\n\n" + summary_ctx
    # 2.6 长期记忆注入（记忆系统迭代一）：项目记忆/用户偏好/经验规则作为背景补充；
    # 记忆不得覆盖用户当前指令（注入文本中已显式声明，注入上限由确定性代码控制）
    from app.services.agent_memory import build_memory_context

    memory_ctx = build_memory_context(db, s.project_id)
    if memory_ctx:
        system_prompt += "\n\n" + memory_ctx
    if history and _remaining_budget() > 60:
        # FX3：剩余预算不足 60 秒时跳过摘要压缩（压缩本身是一次 LLM 调用），
        # 留到下一轮再做，避免压缩吃掉主回复的预算
        maybe_compress_session(db, s, history[0].seq)
    messages = [{"role": "system", "content": system_prompt}] + [
        {"role": m.role, "content": m.content} for m in history
    ]
    # 本轮参考图注入最后一条 user 消息：仅影响本次 LLM 上下文，不改写已持久化的消息正文
    if attachments:
        block = _attachment_context(attachments)
        for msg in reversed(messages):
            if msg["role"] == "user":
                msg["content"] = f"{msg['content']}\n\n{block}".strip()
                break

    # 3. 调用 LLM（会话 model 覆盖默认；网络调用在数据库事务之外）
    # 瞬态错误指数退避重试（单 Agent 框架 P2-1）：unreachable/timeout/llm_error 最多 3 次；
    # llm_unconfigured 等配置类错误不重试直接返回；用户消息已持久化，重试幂等安全
    import time as _time

    _LLM_RETRYABLE = {"llm_unreachable", "llm_timeout", "llm_error"}
    _LLM_MAX_ATTEMPTS = 3
    # FX3：单次超时取 min(配置超时, 剩余预算)，剩余预算不足以再跑一次时不再重试。
    # 主回复是唯一会跑满整个预算的调用，超预算时返回 504 而不是让前端先判失败。
    _llm_timeout_now = _llm_call_timeout()
    client = (
        LLMClient(model=s.model, timeout=_llm_timeout_now)
        if s.model
        else LLMClient(timeout=_llm_timeout_now)
    )
    reply: str | None = None
    last_err: LLMError | None = None
    for attempt in range(1, _LLM_MAX_ATTEMPTS + 1):
        if _remaining_budget() <= 1:
            break
        _trace["llm_calls"] += 1
        try:
            reply = client.chat_messages(messages)
            break
        except LLMError as e:
            last_err = e
            if e.code in _LLM_RETRYABLE and attempt < _LLM_MAX_ATTEMPTS:
                _backoff = 1.0 * (2 ** (attempt - 1))
                if _remaining_budget() <= _backoff + 5:
                    # 退避完就没预算了：不再重试，按当前错误收尾
                    break
                _time.sleep(_backoff)
                continue
            break
    if reply is None:
        if last_err is None:
            # 预算耗尽提前跳出循环，或模型未返回内容：统一按失败收尾
            last_err = LLMError("llm_error", "语言模型未返回内容")
        _budget_exhausted = _remaining_budget() <= 1
        _fail_reason = (
            "chat_budget_exceeded" if _budget_exhausted else f"llm_error: {last_err.code}"
        )
        _fail_error_code = "chat_budget_exceeded" if _budget_exhausted else "llm_error"
        _fail_error_msg = (
            f"超出 {_chat_budget:.0f} 秒请求预算" if _budget_exhausted else last_err.code
        )

        # Parent Agent：LLM 失败时任务落 failed 终态（不悬挂在 pending；
        # 用户重试会产生新消息与新任务，旧任务保留供审计）。
        # RS2：失败态与 side_tx 审计一并通过 ChatTurn.commit 提交（persist=False，
        # 不写助手消息）；seq 冲突重放同样由 Turn 保证幂等。
        def _fail_flow(_task, _unified) -> None:
            if _task is not None and _task.status not in ("completed", "failed", "cancelled"):
                parent_agent.fail_task(db, _task, _fail_reason)
            if _unified is not None and _unified.status not in ("completed", "failed", "cancelled"):
                task_orchestrator.fail_task(
                    db,
                    _unified,
                    error_code=_fail_error_code,
                    error_msg=_fail_error_msg,
                )

        turn.commit(
            TurnResult(
                reply="",
                payload={},
                task=turn.declared_task,
                persist=False,
                side_tx=_audit_cbs,
                pre_write=_fail_flow,
            )
        )
        if _budget_exhausted:
            raise biz_error(
                code="chat_budget_exceeded",
                http=504,
                message=f"本次请求超出 {_chat_budget:.0f} 秒时间预算，请重试",
            )
        http = 409 if last_err.code == "llm_unconfigured" else 502
        raise biz_error(code=last_err.code, http=http, message=last_err.message) from last_err

    # 4. 持久化助手回复（payload 记录意图分类结果，便于审计与效果评估）
    # 短剧回复带上「下一步」按钮数据（计划 §7.5）：前端在回复下方显示同一个主按钮；
    # 按钮构造失败只留空，不阻断主回复。
    _next_step_data = None
    if s.project_id and _domain_decision.domain == DOMAIN_DRAMA:
        try:
            from app.services.chat.next_step import next_step_button

            _next_step_data = next_step_button(db, s)
        except Exception:  # noqa: BLE001 - 按钮是附加信息，失败不影响对话
            _next_step_data = None
    def _payload(_task, _unified) -> dict:
        return _build_assistant_payload(
            {
                "intent": intent.intent,
                "next_step": _next_step_data,
                "intent_reason": intent.reason,
                "intent_classified": intent.classified,
                "route_action": action,
                "intent_goal": intent.goal,
                "risk_level": intent.risk_level,
                "confidence": intent.confidence,
                # 资产引用：前端据此渲染缩略图（assistant 气泡内）
                "asset_refs": asset_refs,
                # 预算审计（agent_governance）：本轮工具调用数/耗时/上下文字符数与违规记录
                "tool_budget": budget.audit_payload() if budget is not None else None,
                # C6：本轮实际暴露给模型的只读工具（阶段裁剪结果，供审计与效果评估）
                "exposed_tools": exposed_tools,
                # Parent Agent 任务审计（Phase 3）：任务 ID 与终态，task_card 由统一构造注入
                "task_id": _task.id if _task is not None else None,
                "task_status": _task.status if _task is not None else None,
                "reply_to": user_msg.id,
                "turn_trace": _trace_block(),
            },
            unified_task=_unified,
            db=db,
            nav_request=nav_request,
        )

    # FX2：助手消息取号在写入时完成；提交撞 seq 唯一索引时回滚重放，
    # 导航 outbox 与任务闭环同上（complete_summary 非空）。
    _mark("chat.main", domain=_domain_decision.domain, intent=intent.intent)
    assistant_msg = turn.commit(
        TurnResult(
            reply=_append_pending_hint(reply, s),
            payload=_payload,
            task=turn.declared_task,
            nav_request=nav_request,
            complete_summary=str(reply)[:2000],
            side_tx=_audit_cbs,
            reply_to=user_msg.id,
            emit_event=True,
        )
    )

    response = {
        "user_message": AgentMessageOut.model_validate(user_msg).model_dump(mode="json"),
        "assistant_message": AgentMessageOut.model_validate(assistant_msg).model_dump(mode="json"),
    }
    ec.shared["response"] = response
    return response


@router.post("/{session_id}/chat")
def chat(session_id: str, payload: ChatRequest, db: Session = Depends(get_db)) -> dict:
    """导演台聊天入口：按开关分派 v2 六步流程或旧实现 chat_v1。"""
    if getattr(get_settings(), "agent_chat_pipeline_v2", False):
        from app.services.chat.v2 import run_chat_v2

        return run_chat_v2(session_id, payload, db)
    return chat_v1(session_id, payload, db)


def chat_v1(session_id: str, payload: ChatRequest, db: Session = Depends(get_db)) -> dict:
    """导演台聊天：用户消息持久化 → LLM 多轮对话 → 助手回复持久化。

    - 会话 model 字段覆盖默认模型（切换模型真实生效）
    - 历史窗口：最近 _CHAT_HISTORY_WINDOW 条 user/assistant 消息
    - 意图路由（阶段 E）：unsafe 直接拒绝、generate_request 引导到对应页面，不进入主对话
    - LLM 瞬态错误（unreachable/timeout/llm_error）指数退避重试最多 3 次；
      配置类错误不重试；最终失败时用户消息已持久化，前端可重试（重试产生新请求）
    """
    s = _get_session(db, session_id)
    if s.status == "archived":
        raise biz_error(code="session_archived", http=409, message="会话已归档，不能发送消息")

    # FX3：请求级时间预算 + 客户端幂等键。
    # 预算必须小于前端超时（前端取该值 + 30）：否则前端在服务端仍在跑的时候
    # 判定失败并把原文放回输入框，用户再点发送就会把同一个生成/审批申请执行两次。
    import time as _time

    _chat_started = _time.monotonic()
    _chat_settings = get_settings()
    _chat_budget = float(
        getattr(_chat_settings, "agent_chat_total_budget_seconds", 150.0) or 150.0
    )
    _chat_deadline = _chat_started + _chat_budget
    _llm_timeout_cap = float(getattr(_chat_settings, "llm_timeout_seconds", 600.0) or 600.0)

    # RS2：时间预算闭包（_remaining_budget / _llm_call_timeout）下沉到 ChatTurn，
    # 在用户消息提交后创建 turn 并绑定。

    # RS0：本轮追踪。handled_by 记录最终由哪一步/哪个处理器接管，供
    # 路由语料回归与在线影子对比使用；llm_calls 只统计 chat() 自身发起的
    # 调用（分类 + 主回复），处理器内部调用不计。
    _trace: dict = {
        "handled_by": None,
        "domain": None,
        "intent": None,
        "llm_calls": 0,
        "pipeline": "v1",
        "v2_rules": None,
    }

    def _trace_block() -> dict:
        return {
            "handled_by": _trace["handled_by"],
            "domain": _trace["domain"],
            "intent": _trace["intent"],
            "llm_calls": _trace["llm_calls"],
            "elapsed_ms": int((_time.monotonic() - _chat_started) * 1000),
            "pipeline": _trace["pipeline"],
            "v2_rules": _trace.get("v2_rules"),
        }

    def _mark(handled_by: str, *, domain: str | None = None, intent: str | None = None) -> None:
        _trace["handled_by"] = handled_by
        if domain is not None:
            _trace["domain"] = domain
        if intent is not None:
            _trace["intent"] = intent

    _client_msg_id = (payload.client_msg_id or "").strip() or None
    if _client_msg_id:
        _existing_user = db.scalars(
            select(AgentMessage)
            .where(
                AgentMessage.session_id == session_id,
                AgentMessage.client_msg_id == _client_msg_id,
            )
            .order_by(AgentMessage.seq.asc())
            .limit(1)
        ).first()
        if _existing_user is not None:
            _existing_reply = _find_reply_to(db, session_id, _existing_user)
            if _existing_reply is not None:
                # 幂等重放：不执行任何逻辑，直接返回原消息对
                return {
                    "user_message": AgentMessageOut.model_validate(_existing_user).model_dump(
                        mode="json"
                    ),
                    "assistant_message": AgentMessageOut.model_validate(
                        _existing_reply
                    ).model_dump(mode="json"),
                    "idempotent_replay": True,
                }
            # 原请求还在处理（回复未落库）：不要再跑一遍，让前端继续等
            raise biz_error(
                code="chat_in_progress",
                http=409,
                message="同一条消息正在处理中，请稍候",
                user_message=AgentMessageOut.model_validate(_existing_user).model_dump(
                    mode="json"
                ),
            )

    # 0. 解析本轮参考图（多图参考生图/生视频）；只校验已上传的附件，不在此处落盘
    attachments = _resolve_attachments(session_id, payload.attachments)

    # 1. 持久化用户消息（seq 并发冲突重试：并发 chat 撞 (session_id, seq) 唯一索引时
    # 回滚并重新计算 max_seq，最多 3 次，避免直接 500）
    from sqlalchemy.exc import IntegrityError

    user_msg: AgentMessage | None = None
    for _seq_attempt in range(3):
        max_seq = (
            db.scalar(select(func.max(AgentMessage.seq)).where(AgentMessage.session_id == session_id))
            or 0
        )
        user_msg = AgentMessage(
            id=agent_message_id(),
            session_id=session_id,
            role="user",
            content=payload.content or ("▶ 下一步" if (payload.action or "").strip() == "next_step" else ""),
            payload={"attachments": attachments} if attachments else None,
            seq=max_seq + 1,
            client_msg_id=_client_msg_id,
            created_at=datetime.now(),
        )
        db.add(user_msg)
        try:
            db.commit()
            break
        except IntegrityError:
            db.rollback()
            user_msg = None
            continue
    if user_msg is None:
        raise biz_error(code="seq_conflict", http=503, message="消息序号冲突，请重试")
    db.refresh(user_msg)
    # 消息统一取号（P5/P21）：chat() 各分支的助手消息都走这个函数；
    # 导入放在函数开头，保证待确认裁决等前置分支也能用到。
    from app.services.chat.messages import append_session_message
    from app.services.chat.turn import ChatTurn, TaskSpec, TurnResult

    turn = ChatTurn(
        db,
        s,
        session_id,
        _chat_deadline,
        budget=_chat_budget,
        llm_timeout_cap=_llm_timeout_cap,
        content=payload.content,
        attachments=attachments,
        trace=_trace,
    )
    _remaining_budget = turn.remaining_budget
    _llm_call_timeout = turn.llm_timeout

    # 1.25 / 1.30 / 1.32 前置处理器（L43）：
    # 「下一步」按钮直达、待确认事项裁决、对话内审核三段原先内联在此处，
    # 现已搬进 app.services.chat.pre_handlers，按 priority 10 / 20 / 30 依次尝试，
    # 顺序与改造前完全一致。处理器只做判定与产出，写消息、提交与返回仍在这里
    # 统一负责（与媒体处理器同一约定，P5）。
    # 与媒体处理器不同：这三段在改造前是内联代码，异常会直接抛出，
    # 因此 dispatch 显式传 raise_on_error=True，避免异常被吞后落进主对话链路。
    from app.services.intent_router import _pipeline_action_of as _fast_pipeline

    _fast_action = _fast_pipeline(payload.content)
    from app.services.chat.context import ChatContext as _PreContext
    from app.services.chat.handlers import registry as _pre_registry
    from app.services.chat.pre_handlers import register_pre_handlers as _register_pre_handlers

    _register_pre_handlers(_pre_registry)
    _pre_ctx = _PreContext(
        db=db,
        session=s,
        session_id=session_id,
        content=payload.content,
        user_msg=user_msg,
        attachments=attachments,
        action=payload.action,
        expected_stage=payload.expected_stage,
        request_project_id=payload.project_id,
        fast_action=_fast_action,
        deadline=_chat_deadline,
    )
    _pre_handled = _pre_registry.dispatch(
        _pre_ctx, domain="pre", raise_on_error=True
    )
    if _pre_handled is not None:
        # 「下一步」分支改造前会经 _build_assistant_payload 包装，裁决与审核不会；
        # 该差异由 HandlerResult.wrap_payload 标记，保证返回结构逐字段一致。
        _pre_payload = dict(_pre_handled.payload or {})
        if _pre_handled.wrap_payload:
            _pre_payload = _build_assistant_payload(_pre_payload)
        # FX3：payload 记 reply_to（幂等重放靠它找回复），并广播消息事件，
        # 让迟到的回复能自动出现在页面上（前端发送中会暂缓补拉）
        _pre_payload.setdefault("reply_to", user_msg.id)
        _mark(
            f"pre.{_pre_handled.handler_name or 'handler'}",
            intent=(_pre_payload.get("route_action") or None),
        )
        _pre_payload["turn_trace"] = _trace_block()
        _pre_msg = turn.commit(
            TurnResult(
                reply=_append_pending_hint(_pre_handled.reply or "", s),
                payload=_pre_payload,
                reply_to=user_msg.id,
                post_commit=list(_pre_handled.post_commit or []),
                emit_event=True,
            )
        )
        return {
            "user_message": AgentMessageOut.model_validate(user_msg).model_dump(mode="json"),
            "assistant_message": AgentMessageOut.model_validate(_pre_msg).model_dump(mode="json"),
        }




    # 存在待确认事项且本条不是可判定的答复：跳过视频工作流，避免再次抛出
    # 同一个『请确认剧本是否可以』问题（重复询问是本次整改要消除的缺陷）
    from app.services import review_confirmation as _rc

    # P12：只看短剧卡——音乐 / MV 卡挂起时不应挡住短剧的视频工作流与直生成
    has_pending = _rc.get_pending(db, session_id, domain='drama') is not None

    # 1.34 领域路由门（媒体对话 MC1a，P3/P18）：音乐和 MV 请求不进入短剧链路。
    # 媒体处理器在 MC4/MC5 接入，此前按「功能未开启」口径回复提示；
    # 关键是不能落进视频生成工作流、随手生成、直生成和项目上下文注入。
    from app.services.chat.domain_router import (
        DOMAIN_DRAMA,
        DOMAIN_MUSIC,
        DOMAIN_MV,
        DOMAIN_SERIES,
        DOMAIN_VOICE,
        decide_domain,
    )
    _has_audio_attachment = any(
        str(a.get("mime") or "").startswith("audio/") for a in attachments
    )
    _mentions_media_visual = bool(re.search(r"视频|画面|短片", payload.content or ""))
    # MC4：把挂着的待确认卡领域一并交给领域判定，用户的『可以 / 不行』
    # 这类短答复才能回到发卡领域；否则会落到默认短剧，再进入需要模型的意图识别。
    # 仅当本条确实是明确答复时才参考挂起卡——否则『帮我生成一个小马过河的视频』
    # 这种新请求会被挂着的一张音乐卡带到音乐领域，抢走本该走的短剧分支。
    _pending_domains: tuple[str, ...] = ()
    _all_pendings = _rc.list_pending_all(db, session_id)
    if _all_pendings:
        # 『取消 / 算了』不是答复词表里的分辨率，但同样是明确答复，
        # 不认它会让用户取消挂起卡时被当成新需求落到默认领域。
        _is_reply = (
            _rc.parse_confirmation_response(payload.content or "")["resolution"]
            != "unclear"
            or bool(_rc.CANCEL_RE.search(payload.content or ""))
        )
        if _is_reply:
            _pending_domains = tuple(
                dict.fromkeys(_rc.domain_of(c) for c in _all_pendings)
            )
    # MC6（§7.4）：焦点领域与最近命中领域参与弱信号消歧。
    # 焦点取最近一次被明确命中的领域，『再来一版』这类短答复才不会落回短剧。
    from app.services import video_workflow as _vw

    _focus_domain = _vw.get_focus_domain(s)
    _recent_domains: tuple[str, ...] = ()
    _recent_rows = db.scalars(
        select(AgentMessage)
        .where(
            AgentMessage.session_id == session_id,
            AgentMessage.role == 'assistant',
        )
        .order_by(AgentMessage.seq.desc())
        .limit(3)
    ).all()
    for _row in _recent_rows:
        _d = str((_row.payload or {}).get('domain') or '')
        if _d in (DOMAIN_DRAMA, DOMAIN_MUSIC, DOMAIN_MV, DOMAIN_VOICE, DOMAIN_SERIES) and _d not in _recent_domains:
            _recent_domains = _recent_domains + (_d,)
    _domain_decision = decide_domain(
        payload.content,
        has_audio_attachment=_has_audio_attachment,
        mentions_video_or_picture=_mentions_media_visual,
        focus_domain=_focus_domain,
        pending_domains=_pending_domains,
        recent_domains=_recent_domains,
    )
    _trace["domain"] = _domain_decision.domain
    # RS3a：只读影子规则候选。只写 turn_trace.v2_rules，不参与任何路由裁决；
    # 失败只记日志，绝不改变本轮回复、提交或 v1 行为。
    turn.domain_decision = _domain_decision
    try:
        from app.services.chat.candidates import understand_dry_run as _understand_dry_run
        from app.services.chat.pending import pending_registry as _shadow_pending_registry

        _shadow_pendings = _shadow_pending_registry.list(
            db, session_id, session=s, commit=False
        )
        _understand_dry_run(turn, _shadow_pendings)
    except Exception:
        logging.getLogger("director-lab.chat_candidates").warning(
            "RS3a 影子规则候选抽取失败", exc_info=True
        )
    # 1.35-1.37 / 1.3.5 领域处理器分发（MC1b）：视频生成工作流 / 随手生成 /
    # 直生成三段在 chat.drama_handler，联网搜索在 chat.general_handler；
    # 处理器只产出结果，助手消息的取号与提交仍由这里统一负责（P5）。
    # 短剧与通用领域在分发前无条件注册，保证进程内首次与后续请求行为一致。
    import app.services.chat.drama_handler  # noqa: F401  触发短剧处理器注册
    import app.services.chat.general_handler  # noqa: F401  触发通用领域处理器注册
    import app.services.chat.series_handler  # noqa: F401  触发系列（连续集）处理器注册
    import app.services.chat.voice_handler  # noqa: F401  触发音色领域处理器注册
    from app.services.chat.context import ChatContext as _ChatContext
    from app.services.chat.handlers import (
        MEDIA_CHAT_DISABLED_MESSAGE as _MEDIA_CHAT_DISABLED_MESSAGE,
        registry as _chat_registry,
        sync_media_handlers as _sync_media_handlers,
    )

    # MC9：音乐 / MV 处理器是否注册由媒体对话总开关决定（默认关闭）。
    # 每次请求同步一次，设置页改动后无需重启进程即可生效；幂等，不会重复注册。
    # 关闭时不再往下走焦点切换、意图识别与 Runtime——否则用户会收到一段
    # 看似能办事、实际点不动任何媒体的回复，比直接说明「功能未开」更糟；
    # 焦点也不能切过去，否则下一轮「再来一版」会被带回这个关着的领域。
    _media_chat_enabled = _sync_media_handlers()
    if not _media_chat_enabled and _domain_decision.domain in (DOMAIN_MUSIC, DOMAIN_MV):
        assistant_msg = turn.commit(
            TurnResult(
                reply=_MEDIA_CHAT_DISABLED_MESSAGE,
                payload=_build_assistant_payload(
                    {
                        'route_action': 'media_chat_disabled',
                        'domain': _domain_decision.domain,
                        'turn_trace': {
                            **_trace_block(),
                            "handled_by": "media.disabled",
                            "intent": "media_chat_disabled",
                        },
                    }
                ),
                reply_to=user_msg.id,
                emit_event=True,
            )
        )
        return {
            'user_message': AgentMessageOut.model_validate(user_msg).model_dump(mode='json'),
            'assistant_message': AgentMessageOut.model_validate(assistant_msg).model_dump(
                mode='json'
            ),
        }

    # 强命中时把焦点切到该领域；commit=False：事务由本次请求统一提交（P26）。
    # RS2：flush=False 避免主 session 提前持写锁阻塞 tool_event 独立 side_tx。
    if _domain_decision.strong and _domain_decision.domain != _focus_domain:
        try:
            _vw.set_focus_domain(db, s, _domain_decision.domain, commit=False, flush=False)
        except Exception:  # noqa: BLE001 焦点记录失败不得影响本次请求
            pass
    # MC5：MV 已由 chat.mv_handler 接管，不再按「功能未开启」硬拦截；
    # 关闭内置开关时由处理器自己回提示语（mv_tool_disabled）。

    _ctx = _ChatContext(
        db=db,
        session=s,
        session_id=session_id,
        content=payload.content,
        user_msg=user_msg,
        attachments=attachments,
        domain_decision=_domain_decision,
        has_pending=has_pending,
        deadline=_chat_deadline,
    )
    # FX10a：处理器异常时回滚它已 flush 的写入并恢复焦点领域，避免半截写入落库
    _decided_domain = getattr(_ctx.domain_decision, "domain", None)

    def _on_handler_error(handler, exc) -> None:
        _handle_chat_handler_error(
            db, session_id, _decided_domain, handler, exc, turn=turn
        )

    _handled = _chat_registry.dispatch(_ctx, on_error=_on_handler_error)
    if _handled is None:
        # 领域判定默认短剧，不一定把联网请求归到 general，
        # 这里显式兜底一次，保住改造前『出现联网词必定走搜索』的行为
        _handled = _chat_registry.dispatch(
            _ctx, domain="general", on_error=_on_handler_error
        )
    if _handled is not None:
        _handled_payload = _build_assistant_payload(dict(_handled.payload or {}))
        # FX3：reply_to + 消息事件（幂等重放定位回复；迟到的回复能自动上屏）
        _handled_payload.setdefault("reply_to", user_msg.id)
        _mark(
            _handled.handler_name or "handler",
            domain=_domain_decision.domain,
            intent=(_handled.payload or {}).get("route_action"),
        )
        _handled_payload["turn_trace"] = _trace_block()
        # FX10a：post_commit 由 ChatTurn.commit 在事务提交之后执行（起后台线程等）
        assistant_msg = turn.commit(
            TurnResult(
                reply=_append_pending_hint(_handled.reply, s),
                payload=_handled_payload,
                reply_to=user_msg.id,
                post_commit=list(_handled.post_commit or []),
                emit_event=True,
            )
        )
        return {
            "user_message": AgentMessageOut.model_validate(user_msg).model_dump(mode="json"),
            "assistant_message": AgentMessageOut.model_validate(assistant_msg).model_dump(mode="json"),
        }

    # Phase B：项目风格配置修改自由文本（确定性拦截，不调用 LLM 分类）
    _style_turn = _try_style_update_request(db, s, session_id, payload.content)
    if _style_turn is not None:
        _style_reply, _style_payload = _style_turn
        _style_payload = _build_assistant_payload(dict(_style_payload or {}))
        _style_payload.setdefault("reply_to", user_msg.id)
        _mark("style.update", domain=_domain_decision.domain, intent="style_update_request")
        _style_payload["turn_trace"] = _trace_block()
        _style_assistant_msg = turn.commit(
            TurnResult(
                reply=_append_pending_hint(_style_reply, s),
                payload=_style_payload,
                reply_to=user_msg.id,
                emit_event=True,
            )
        )
        return {
            "user_message": AgentMessageOut.model_validate(user_msg).model_dump(mode="json"),
            "assistant_message": AgentMessageOut.model_validate(_style_assistant_msg).model_dump(
                mode="json"
            ),
        }

    # 1.4 意图路由（阶段 E：意图路由工具化，单 Agent 框架 P1-2）
    # 模型只做分类，路由策略由确定性代码执行；分类失败降级为 query 继续主对话
    from app.services.intent_router import (
        GENERATE_GUIDE_MESSAGE,
        UNSAFE_REJECT_MESSAGE,
        build_clarification_question,
        classify_intent,
        route_action,
    )
    from app.services.agent_governance import NextAction

    # 加载近期对话（当前消息之前，旧→新），供意图识别消解『它』『上一个』等指代
    recent = (
        db.scalars(
            select(AgentMessage)
            .where(
                AgentMessage.session_id == session_id,
                AgentMessage.role.in_(["user", "assistant"]),
                AgentMessage.seq <= max_seq,
            )
            .order_by(AgentMessage.seq.desc())
            .limit(10)
        )
        .unique()
        .all()
    )[::-1]
    # Context Manager（意图识别改造 Phase 2）：结构化焦点/操作上下文注入意图识别，
    # 供『重新生成』『继续修改』『它』等指代消解（焦点经数据库验证后才注入）
    from app.services import context_manager

    ctx = context_manager.load_context(s)
    focus = context_manager.validate_focus(db, s, current_seq=max_seq + 1)
    focus_hint = context_manager.build_focus_hint(focus, ctx.operation, ctx.execution)
    # Pending Confirmation 优先参与上下文解析：存在有效待确认事项时，
    # 把『正在等待确认什么』一并交给意图识别，用户的短回答不会因过短而丢失上下文
    _pending_hint = _rc.build_pending_hint(db, session_id, domain='drama')
    if _pending_hint:
        focus_hint = (_pending_hint + "\n" + focus_hint) if focus_hint else _pending_hint
    # 预算耗尽就先收尾：不把剩下的时间花在意图识别上，直接让前端重试
    if _remaining_budget() <= 1:
        raise biz_error(
            code="chat_budget_exceeded",
            http=504,
            message="本次请求超出时间预算，请重试",
        )
    _trace["llm_calls"] += 1
    intent = classify_intent(
        payload.content,
        recent_messages=[{"role": m.role, "content": m.content} for m in recent],
        session_summary=s.summary,
        focus_hint=focus_hint,
        # 上下文有效性以经数据库验证的焦点实体或有效待确认事项为准，
        # 不能用 focus_hint 是否为空判断（存在执行态即非空）
        has_valid_context=bool(focus is not None or _pending_hint),
        # FX3：意图识别的单次超时也受请求预算约束
        timeout=_llm_call_timeout(),
    )
    # Intent Resolver（意图识别改造 Phase 2）：融合意图结果与结构化上下文，
    # 实体引用解析优先级：显式 ID > 焦点上下文 > 澄清；实体 ID 一律数据库验证
    from app.services.intent_resolver import resolve_intent

    resolved = resolve_intent(db, s, payload.content, intent, current_seq=max_seq + 1)
    _trace["intent"] = intent.intent
    # Context Manager（Phase 1）：登记本轮执行态（意图/子类/置信度档位/目标/阶段），
    # 供下一轮指代消解与上下文重判；context_state 为 JSON 字段，无需数据库迁移
    context_manager.update_execution(
        s,
        intent=resolved.intent,
        subcategory=resolved.subcategory,
        confidence=resolved.confidence,
        confidence_tier=resolved.confidence_tier,
        target=resolved.target,
        stage="pending" if resolved.requires_clarification else "running",
        updated_seq=max_seq + 1,
    )
    if resolved.focus_updated:
        # 焦点更新随本轮事务持久化（context_state 变更）
        db.add(s)
    # Parent Agent（意图识别改造 Phase 3）：执行类意图创建任务运行时记录。
    # RS2（D5 建任务后移）：不再在此处预建任务；执行分支确定要执行时调用
    # _ensure_task() 经 ChatTurn.declare_task 声明，提交事务内才落库（seq 冲突可重放）。
    # CLARIFY / REJECT / 纯问答不建任务。
    from app.services import parent_agent, task_orchestrator

    task = None
    unified_task = None
    _task_ready: tuple | None = None

    def _ensure_task() -> tuple:
        nonlocal task, unified_task, _task_ready
        if _task_ready is not None:
            return _task_ready
        # v2 执行器可能已在本轮声明任务（如 GUIDE 回退主对话），避免重复声明
        if turn.declared_task is not None and turn.declared_task.live is not None:
            task, unified_task = turn.declared_task.live
            _task_ready = (task, unified_task)
            return _task_ready
        if resolved.intent not in parent_agent.TASK_INTENTS:
            _task_ready = (None, None)
            return _task_ready
        _task_goal = (
            resolved.source.goal
            if resolved.source is not None and getattr(resolved.source, "goal", None)
            else resolved.intent
        )
        task, unified_task = turn.declare_task(
            session_id=session_id,
            message_id=user_msg.id,
            intent=resolved.intent,
            intent_goal=_task_goal,
            risk_level=resolved.risk_level,
            confidence=resolved.confidence,
            success_criteria={
                "target": resolved.target,
                "resolution_path": resolved.resolution_path,
            },
            task_type=resolved.intent,
            title=_task_goal,
            project_id=s.project_id,
        )
        _task_ready = (task, unified_task)
        return _task_ready
    action = route_action(intent.intent, intent.subcategory)
    # Intent Resolver 判定需澄清：目标无法唯一定位时不猜测执行，向用户澄清
    # 但导航请求不在此列：导航只做页面跳转，不需要项目上下文就可以生效
    _nav_action = (intent.entities or {}).get("pipeline_action") if intent else None
    if (
        resolved.requires_clarification
        and action in (NextAction.GUIDE, NextAction.PIPELINE)
        and _nav_action != "navigate_workspace"
    ):
        action = NextAction.CLARIFY
    # 结构化意图（B 档）：ambiguous 且带缺失信息时向用户澄清，不进入主对话（不虚构目标）
    if intent.intent == "ambiguous" and intent.missing_information:
        action = NextAction.CLARIFY
    # 纯参考图消息（只上传图片、无文字）：按图生图直接出图，不要求用户再描述
    if attachments and not payload.content.strip():
        action = NextAction.GUIDE
    # Phase B B6：多步生产类请求交给 Agent Runtime（开关后面）。
    # should_use_runtime 在 agent_runtime_chat_enabled=False 时恒返回 None，
    # 因此开关关闭时本段不改变任何既有行为。
    from app.services.agent_runtime_router import detect_control, should_use_runtime

    _rt_route = None
    _rt_clarification = None
    if not resolved.requires_clarification and _nav_action != "navigate_workspace":
        # B9：暂停 / 继续 / 取消当前任务（仅在存在 active Goal 时接管）
        from app.services.goal_manager import get_active_goal as _get_active_goal

        _control = detect_control(
            payload.content, has_active_goal=_get_active_goal(db, session_id) is not None
        )
        if _control is not None:
            _ensure_task()
            turn.flush_declared()
            _control_response = _handle_agent_goal_control(
                db, s, session_id, user_msg, control=_control,
                task=task, unified_task=unified_task, intent=intent, resolved=resolved,
            )
            if _control_response is not None:
                return _control_response
        # C7：预算等待时，用户直接说「上限提高到 N」即可继续
        from app.services.agent_runtime_router import detect_budget_raise

        _budget_raise = detect_budget_raise(payload.content)
        if _budget_raise is not None:
            _ensure_task()
            turn.flush_declared()
            _budget_response = _handle_budget_raise(
                db, s, session_id, user_msg,
                field=_budget_raise[0], value=_budget_raise[1],
                task=task, unified_task=unified_task, intent=intent,
            )
            if _budget_response is not None:
                return _budget_response
        _rt_route = should_use_runtime(
            intent,
            resolved,
            payload.content,
            project_id=s.project_id,
            db=db,
            session=s,
        )
    if _rt_route is not None and _rt_route.goal_type == "clarify":
        # C2：目标解析需要澄清 → 走既有 CLARIFY 分支直接回复问题，不进入 Runtime
        _rt_clarification = _rt_route.clarification
        _rt_route = None
        action = NextAction.CLARIFY
    if _rt_route is not None:
        _ensure_task()
        turn.flush_declared()
        _rt_response = _handle_agent_runtime_route(
            db,
            s,
            session_id,
            user_msg,
            task=task,
            unified_task=unified_task,
            route=_rt_route,
            content=payload.content,
            intent=intent,
            resolved=resolved,
        )
        if isinstance(_rt_response, TurnResult):
            _rt_msg = turn.commit(_rt_response)
            return {
                "user_message": AgentMessageOut.model_validate(user_msg).model_dump(mode="json"),
                "assistant_message": AgentMessageOut.model_validate(_rt_msg).model_dump(
                    mode="json"
                ),
            }
        if _rt_response is not None:
            return _rt_response

    # 生成请求预解析：定位不到目标时不落固定文案，回落主对话由大模型结合上下文兜底
    guide_reply, guide_approval = None, None
    quick_generation = False
    quick_meta: dict | None = None
    # 导航请求单独承载（Phase 1.5）：导航是意图层产物，不能混进 approval 字段
    nav_request: dict | None = None
    if action == NextAction.GUIDE:
        _ensure_task()
        # 先尝试对话内随手生成（文生图/图生图）：真实建任务并回写结果图片，
        # 避免「无项目/无镜头」时回落到大模型编造『已提交任务』
        quick = _try_quick_generate(
            db, session_id, payload.content, attachments, unified_task
        )
        if quick is not None:
            guide_reply = quick["reply"]
            guide_approval = {"ok": True, "quick_generate": True, "job_id": quick["job_id"]}
            unified_task = quick["task"]
            quick_generation = True
            quick_meta = {
                "title": quick.get("title"),
                "project_id": quick.get("project_id"),
            }
        else:
            guide_reply, guide_approval = _try_create_generate_approval(
                db, s, session_id, payload.content
            )
            if guide_reply is None:
                action = None  # 回落主对话：大模型上下文兜底（规则不兜底）
    if action in (NextAction.REJECT, NextAction.GUIDE, NextAction.CLARIFY, NextAction.PIPELINE):
        # unsafe：直接拒绝；generate_request：不执行生成，引导到对应页面（P0：生成不在 Agent 直接执行范围）；
        # pipeline：流程节点操作，经状态机门禁执行流程工具（高风险操作只建审批申请）；
        # clarify：信息不足，向用户澄清缺失信息（确定性拼接，不调用模型）
        approval_info: dict | None = None
        if action == NextAction.REJECT:
            reply = UNSAFE_REJECT_MESSAGE
        elif action == NextAction.GUIDE:
            # 生成请求：能唯一定位到镜头/实体则落地为审批申请（复用预解析结果）
            reply, approval_info = guide_reply, guide_approval
        elif action == NextAction.PIPELINE:
            _ensure_task()
            turn.flush_declared()
            # 流程操作：意图识别流程节点，经状态机门禁执行（审核闸口/审批纪律不跳过）
            reply, approval_info = _handle_pipeline_action(
                db, s, session_id, intent, payload.content, unified_task=unified_task
            )
            # navigate_workspace 的产物是导航指令而不是审批申请：
            # 混在 approval 里前端读不到 route_action，导航会静默失效
            if (
                isinstance(approval_info, dict)
                and approval_info.get("route_action") == "navigate_workspace"
            ):
                nav_request = approval_info
                approval_info = None
        else:
            # Intent Resolver 判定需澄清时优先使用其确定性澄清问题（含目标定位失败原因）
            reply = (
                _rt_clarification
                or (
                    resolved.clarification_question
                    if resolved.requires_clarification and resolved.clarification_question
                    else build_clarification_question(intent.missing_information)
                )
            )
        # Parent Agent 任务状态流转（Phase 3）：本轮同步分支结束时按结果落终态。
        # FX2：抽成 pre_write —— seq 冲突回滚后会重新加载任务并重跑这一段，
        # 助手回复的取号也不再提前计算（由 append_session_message 写入时取号）。
        def _apply_task_flow(_task, _unified) -> None:
            # FX2/RS2 重放：_handle_pipeline_action / _try_quick_generate 对统一任务的
            # 字段改写与新建项目绑定发生在事务内；seq 冲突回滚重建任务后需重做。
            if _unified is not None and quick_generation and quick_meta is not None:
                if quick_meta.get("title"):
                    _unified.task_type = "generate"
                    _unified.title = str(quick_meta["title"])[:200]
                if quick_meta.get("project_id"):
                    _unified.project_id = quick_meta["project_id"]
            if (
                _unified is not None
                and action == NextAction.PIPELINE
                and isinstance(approval_info, dict)
                and approval_info.get("tool") == "analyze_script"
            ):
                _unified.task_type = "parse"
                _unified.title = "剧本解析"
            if (
                action == NextAction.PIPELINE
                and isinstance(approval_info, dict)
                and approval_info.get("created_project_id")
            ):
                _s = db.get(AgentSession, session_id)
                if _s is not None and not _s.project_id:
                    _s.project_id = approval_info["created_project_id"]
            if _task is not None:
                if quick_generation:
                    # 随手生成已入队：上层 AgentTask 完成（提交动作成功），
                    # 统一 Task 保持 queued/running，由 job 事件桥接闭环并回写结果图片
                    parent_agent.complete_task(db, _task, "已提交生成任务，等待出图")
                elif action == NextAction.GUIDE and approval_info:
                    # 生成请求落地为审批申请（P0 状态语义修复 2026-11-25）：
                    # 申请提交成功只代表『等待人工审批』，任务置 waiting_approval，
                    # 不再误标 completed（审批裁决/执行结果由 approvals 链路回写）；
                    # 提交失败则任务标 failed（摘要与事实一致，不虚报成功）
                    if approval_info.get("quick") or approval_info.get("auto_generate"):
                        # 对话即授权（随手生成/明确要求生成公共资产）：任务已直接入队。
                        # 提交动作本身完成；统一 Task 不在此闭环，而是挂上 Job 阶段，
                        # 等 Job 终态桥接后把结果图回写到会话气泡（否则气泡永远没有图）。
                        parent_agent.complete_task(db, _task, "已提交生成任务")
                        if _unified is not None:
                            task_orchestrator.attach_job_stage(
                                db,
                                _unified,
                                job_id=approval_info.get("job_id"),
                                stage_key="generate",
                                stage_name=(
                                    "生成图片" if approval_info.get("quick") else "生成资产"
                                ),
                            )
                    elif approval_info.get("ok"):
                        parent_agent.transition_task(db, _task, "waiting_approval", result_summary="已创建生成审批申请，等待人工审批")
                        if _unified is not None:
                            task_orchestrator.set_task_step(
                                db, _unified,
                                step="waiting_approval",
                                message="已创建生成审批申请，等待人工审批",
                            )
                    else:
                        parent_agent.fail_task(db, _task, str(reply)[:2000])
                        if _unified is not None:
                            task_orchestrator.fail_task(db, _unified, error_code="approval_submit_failed", error_msg=str(reply)[:2000])
                elif action == NextAction.PIPELINE:
                    parent_agent.complete_task(db, _task, str(reply)[:2000])
                    _pipeline_result = approval_info if isinstance(approval_info, dict) else {}
                    if _pipeline_result.get("async") and _pipeline_result.get("job_id"):
                        # 异步流程操作（剧本解析）：统一任务已挂上 Job 阶段，
                        # 终态由 Job 事件桥接闭环；此处标完成会让任务卡一提交就停在 100%
                        pass
                    elif _pipeline_result.get("ok") is False and _unified is not None:
                        task_orchestrator.fail_task(
                            db, _unified,
                            error_code=_pipeline_result.get("error_code") or "pipeline_action_failed",
                            error_msg=str(reply)[:2000],
                        )
                    elif _unified is not None:
                        task_orchestrator.complete_task(db, _unified, summary=str(reply)[:2000])
                else:
                    # 澄清/拒绝：任务取消（用户补充信息后将产生新任务）
                    parent_agent.cancel_task(db, _task, f"route={action}")
                    if _unified is not None:
                        task_orchestrator.cancel_task(db, _unified, reason=f"route={action}")

        def _payload(_task, _unified) -> dict:
            return _build_assistant_payload(
                {
                    "intent": intent.intent,
                    "intent_reason": intent.reason,
                    "intent_classified": intent.classified,
                    "route_action": action,
                    "intent_goal": intent.goal,
                    "risk_level": intent.risk_level,
                    "confidence": intent.confidence,
                    # 细粒度意图与分级置信度审计（Phase 1）：子类、档位、兜底出口
                    "intent_subcategory": intent.subcategory,
                    "confidence_tier": intent.confidence_tier,
                    "route_exit": intent.route_exit,
                    "approval": approval_info,
                    # Intent Resolver 审计（意图识别改造 Phase 2）：目标解析路径与结果
                    "intent_resolution": {
                        "resolution_path": resolved.resolution_path,
                        "target": resolved.target,
                        "requires_clarification": resolved.requires_clarification,
                        "clarification_code": resolved.clarification_code,
                        "subcategory": resolved.subcategory,
                        "confidence_tier": resolved.confidence_tier,
                    },
                    # Parent Agent 任务审计（Phase 3）：任务 ID 与终态。task_card 由统一构造注入
                    "task_id": _task.id if _task is not None else None,
                    "task_status": _task.status if _task is not None else None,
                    "reply_to": user_msg.id,
                    "turn_trace": _trace_block(),
                },
                unified_task=_unified,
                db=db,
                nav_request=nav_request,
            )

        _mark(str(action), domain=_domain_decision.domain, intent=intent.intent)
        assistant_msg = turn.commit(
            TurnResult(
                reply=_append_pending_hint(reply, s),
                payload=_payload,
                task=turn.declared_task,
                nav_request=nav_request,
                pre_write=_apply_task_flow,
                reply_to=user_msg.id,
                emit_event=True,
            )
        )
        return {
            "user_message": AgentMessageOut.model_validate(user_msg).model_dump(mode="json"),
            "assistant_message": AgentMessageOut.model_validate(assistant_msg).model_dump(mode="json"),
        }

    # 1.5 关联项目时注入真实项目上下文（只读工具查询，不触发任何生成）
    # 审计要求（单 Agent 方案 §10/§16）：每次工具调用落一条 role=tool_event 消息，
    # payload 记录 tool_name/args/ok/error_code/duration_ms；tool_event 不进入对话上下文
    # （历史窗口仅取 user/assistant），仅作审计与追踪用途
    system_prompt = get_prompt("director_system")
    # 本轮可展示的资产引用（供前端气泡内渲染缩略图；只含 asset_id 等元数据，
    # 不含文件系统路径，前端经 /api/assets/{id}/file?thumb=true 取图）
    asset_refs: list[dict] = []
    exposed_tools: list[str] | None = None
    budget = None
    _audit_cbs: list = []
    if s.project_id and _domain_decision.domain == DOMAIN_DRAMA:
        from app.services.agent_tools import execute_tool, get_allowed_tools
        from app.services.progress import derive_progress

        # 意图-工具映射（B 档）：只执行当前意图候选的工具，降低选错/越权/Token 消耗；
        # 识别失败降级为 query 时映射到全部只读工具，行为与阶段 E 一致
        # C6：按项目当前制作阶段裁剪尚不可用的只读工具；有运行中目标时额外暴露目标状态查询
        project = db.get(Project, s.project_id)
        _project_stage = derive_progress(db, project)[2] if project is not None else None
        has_active_goal = (
            db.scalars(
                select(AgentGoal.id)
                .where(AgentGoal.session_id == session_id, AgentGoal.status == "active")
                .limit(1)
            ).first()
            is not None
        )
        allowed_tools = get_allowed_tools(
            intent.intent,
            project_stage=_project_stage,
            has_active_goal=has_active_goal,
        )
        exposed_tools = list(allowed_tools)
        ctx_lines: list[str] = []
        base_tools = [
            ("project_overview", {"project_id": s.project_id}),
            ("asset_stats", {"project_id": s.project_id}),
            ("list_jobs", {"project_id": s.project_id, "limit": 5}),
        ]
        # 资产缩略图仅在用户明确想看图片/视频时注入，避免每条消息都附带缩略图（UI 噪音 +
        _asset_hint = ("图", "视频", "片段", "素材", "缩略", "画面", "看看", "长什么样")
        if any(k in payload.content for k in _asset_hint):
            base_tools.append(
                (
                    "list_assets",
                    {"project_id": s.project_id, "limit": 6},
                )
            )
        from app.services.agent_context_tools import build_read_tool_calls, format_tool_context

        tool_calls = []
        # 硬性预算（agent_governance）：单轮工具调用数/总耗时/上下文字符数上限，
        # 超限安全降级（跳过后续工具调用），违规记录进 violations 供审计
        from app.services.agent_governance import ToolBudget

        budget = ToolBudget()

        def _run(tool_name: str, tool_args: dict):
            """执行受控工具并记录（不在 allowed_tools 内或预算超限的不执行）。"""
            if tool_name not in allowed_tools:
                return None
            violation = budget.check_before(tool_name)
            if violation:
                budget.violations.append(violation)
                return None
            result = execute_tool(db, tool_name, **tool_args)
            budget.record(result.duration_ms)
            tool_calls.append((tool_name, tool_args, result))
            return result

        for tool_name, tool_args in base_tools:
            _run(tool_name, tool_args)
        # 读工具调用（意图驱动）：进度快照 / 解析状态 / 实体与镜头清单 / 失败任务诊断
        # 统一走注册表里的只读工具，保证 Agent 侧与页面接口同口径，不再重复实现统计逻辑
        for tool_name, tool_args in build_read_tool_calls(payload.content, s.project_id):
            result = _run(tool_name, tool_args)
            if result is not None and result.ok and result.data:
                ctx_lines.append(format_tool_context(tool_name, result))
        overview = next((r for n, _, r in tool_calls if n == "project_overview"), None)
        stats = next((r for n, _, r in tool_calls if n == "asset_stats"), None)
        jobs = next((r for n, _, r in tool_calls if n == "list_jobs"), None)
        assets = next((r for n, _, r in tool_calls if n == "list_assets"), None)
        # 工具调用审计落库（LLM 失败也不丢失审计记录）。
        # RS2：改走 TurnResult.side_tx —— ChatTurn.commit 在主事务之前用独立小事务
        # 逐条提交；LLM 失败分支同样通过 turn.commit(persist=False) 提交审计与任务失败态。
        from app.services.chat.messages import append_session_message as _append_audit

        for tool_name, tool_args, result in tool_calls:
            _audit_cbs.append(
                lambda _s, _tn=tool_name, _ta=tool_args, _r=result: _append_audit(
                    _s,
                    session_id,
                    role="tool_event",
                    content="",
                    payload={
                        "tool_name": _tn,
                        "args": _ta,
                        "ok": _r.ok,
                        "error_code": _r.error_code,
                        "duration_ms": _r.duration_ms,
                    },
                    emit_event=False,
                )
            )
        if overview is not None and overview.ok and overview.data:
            d = overview.data
            ctx_lines.append(
                f"当前关联项目：{d['name']}（{d['id']}），状态 {d['status']}，"
                f"制作阶段 {d['current_stage']}，镜头进度 {d['shot_done']}/{d['shot_total']}"
            )
        if stats is not None and stats.ok and stats.data:
            by_type = ", ".join(f"{k}×{v}" for k, v in stats.data["by_type"].items()) or "无"
            ctx_lines.append(f"项目资产统计：{by_type}（共 {stats.data['total']} 项）")
        if jobs is not None and jobs.ok and jobs.data and jobs.data["count"] > 0:
            job_lines = ", ".join(
                f"{j['job_type']}({j['status']}" + (f"/{j['error_code']}" if j.get("error_code") else "") + ")"
                for j in jobs.data["items"]
            )
            ctx_lines.append(f"最近任务（新→旧）：{job_lines}")
        if assets is not None and assets.ok and assets.data and assets.data["count"] > 0:
            # 资产清单：注入文本上下文，并收集 asset_refs 供前端气泡渲染缩略图
            asset_refs = [
                {
                    "asset_id": it["asset_id"],
                    "asset_type": it["asset_type"],
                    "name": it["name"],
                    "has_thumb": it["has_thumb"],
                }
                for it in assets.data["items"]
            ]
            asset_lines = ", ".join(
                f"{it['asset_type']}({it['name']} v{it['version']})"
                for it in assets.data["items"][:6]
            )
            ctx_lines.append(
                f"最近生成的资产（新→旧，本次展示 {assets.data['count']} 项）：{asset_lines}"
            )
        if ctx_lines:
            # 上下文预算：工具上下文总字符数超限时从尾部丢弃（保留高优先级的概览/统计），
            # 违规记录进 budget.violations 供审计
            kept: list[str] = []
            for line in ctx_lines:
                if budget.context_allowed(len(line) + 1):
                    kept.append(line)
                    budget.record_context(len(line) + 1)
                else:
                    budget.violations.append(f"context_overflow:dropped_line_chars={len(line)}")
            if kept:
                system_prompt += "\n以下是当前关联项目的真实状态（由系统查询提供，回答项目相关问题以此为准）：\n" + "\n".join(
                    kept
                )

    # 2. 加载历史窗口（仅 user/assistant 参与对话上下文）
    history = (
        db.scalars(
            select(AgentMessage)
            .where(
                AgentMessage.session_id == session_id,
                AgentMessage.role.in_(["user", "assistant"]),
                AgentMessage.seq <= max_seq + 1,
            )
            .order_by(AgentMessage.seq.desc())
            .limit(_CHAT_HISTORY_WINDOW)
        )
        .unique()
        .all()
    )[::-1]
    # 2.5 会话长期记忆：摘要注入系统提示词；窗口外未摘要消息达阈值时 LLM 压缩落库
    # （压缩失败不阻断对话：保留旧摘要，短期窗口照常工作；随主流程事务一起提交）
    from app.services.session_memory import build_summary_context, maybe_compress_session

    summary_ctx = build_summary_context(s)
    if summary_ctx:
        system_prompt += "\n\n" + summary_ctx
    # 2.6 长期记忆注入（记忆系统迭代一）：项目记忆/用户偏好/经验规则作为背景补充；
    # 记忆不得覆盖用户当前指令（注入文本中已显式声明，注入上限由确定性代码控制）
    from app.services.agent_memory import build_memory_context

    memory_ctx = build_memory_context(db, s.project_id)
    if memory_ctx:
        system_prompt += "\n\n" + memory_ctx
    if history and _remaining_budget() > 60:
        # FX3：剩余预算不足 60 秒时跳过摘要压缩（压缩本身是一次 LLM 调用），
        # 留到下一轮再做，避免压缩吃掉主回复的预算
        maybe_compress_session(db, s, history[0].seq)
    messages = [{"role": "system", "content": system_prompt}] + [
        {"role": m.role, "content": m.content} for m in history
    ]
    # 本轮参考图注入最后一条 user 消息：仅影响本次 LLM 上下文，不改写已持久化的消息正文
    if attachments:
        block = _attachment_context(attachments)
        for msg in reversed(messages):
            if msg["role"] == "user":
                msg["content"] = f"{msg['content']}\n\n{block}".strip()
                break

    # 3. 调用 LLM（会话 model 覆盖默认；网络调用在数据库事务之外）
    # 瞬态错误指数退避重试（单 Agent 框架 P2-1）：unreachable/timeout/llm_error 最多 3 次；
    # llm_unconfigured 等配置类错误不重试直接返回；用户消息已持久化，重试幂等安全
    import time as _time

    _LLM_RETRYABLE = {"llm_unreachable", "llm_timeout", "llm_error"}
    _LLM_MAX_ATTEMPTS = 3
    # FX3：单次超时取 min(配置超时, 剩余预算)，剩余预算不足以再跑一次时不再重试。
    # 主回复是唯一会跑满整个预算的调用，超预算时返回 504 而不是让前端先判失败。
    _llm_timeout_now = _llm_call_timeout()
    client = (
        LLMClient(model=s.model, timeout=_llm_timeout_now)
        if s.model
        else LLMClient(timeout=_llm_timeout_now)
    )
    reply: str | None = None
    last_err: LLMError | None = None
    for attempt in range(1, _LLM_MAX_ATTEMPTS + 1):
        if _remaining_budget() <= 1:
            break
        _trace["llm_calls"] += 1
        try:
            reply = client.chat_messages(messages)
            break
        except LLMError as e:
            last_err = e
            if e.code in _LLM_RETRYABLE and attempt < _LLM_MAX_ATTEMPTS:
                _backoff = 1.0 * (2 ** (attempt - 1))
                if _remaining_budget() <= _backoff + 5:
                    # 退避完就没预算了：不再重试，按当前错误收尾
                    break
                _time.sleep(_backoff)
                continue
            break
    if reply is None:
        if last_err is None:
            # 预算耗尽提前跳出循环，或模型未返回内容：统一按失败收尾
            last_err = LLMError("llm_error", "语言模型未返回内容")
        _budget_exhausted = _remaining_budget() <= 1
        _fail_reason = (
            "chat_budget_exceeded" if _budget_exhausted else f"llm_error: {last_err.code}"
        )
        _fail_error_code = "chat_budget_exceeded" if _budget_exhausted else "llm_error"
        _fail_error_msg = (
            f"超出 {_chat_budget:.0f} 秒请求预算" if _budget_exhausted else last_err.code
        )

        # Parent Agent：LLM 失败时任务落 failed 终态（不悬挂在 pending；
        # 用户重试会产生新消息与新任务，旧任务保留供审计）。
        # RS2：失败态与 side_tx 审计一并通过 ChatTurn.commit 提交（persist=False，
        # 不写助手消息）；seq 冲突重放同样由 Turn 保证幂等。
        def _fail_flow(_task, _unified) -> None:
            if _task is not None and _task.status not in ("completed", "failed", "cancelled"):
                parent_agent.fail_task(db, _task, _fail_reason)
            if _unified is not None and _unified.status not in ("completed", "failed", "cancelled"):
                task_orchestrator.fail_task(
                    db,
                    _unified,
                    error_code=_fail_error_code,
                    error_msg=_fail_error_msg,
                )

        turn.commit(
            TurnResult(
                reply="",
                payload={},
                task=turn.declared_task,
                persist=False,
                side_tx=_audit_cbs,
                pre_write=_fail_flow,
            )
        )
        if _budget_exhausted:
            raise biz_error(
                code="chat_budget_exceeded",
                http=504,
                message=f"本次请求超出 {_chat_budget:.0f} 秒时间预算，请重试",
            )
        http = 409 if last_err.code == "llm_unconfigured" else 502
        raise biz_error(code=last_err.code, http=http, message=last_err.message) from last_err

    # 4. 持久化助手回复（payload 记录意图分类结果，便于审计与效果评估）
    # 短剧回复带上「下一步」按钮数据（计划 §7.5）：前端在回复下方显示同一个主按钮；
    # 按钮构造失败只留空，不阻断主回复。
    _next_step_data = None
    if s.project_id and _domain_decision.domain == DOMAIN_DRAMA:
        try:
            from app.services.chat.next_step import next_step_button

            _next_step_data = next_step_button(db, s)
        except Exception:  # noqa: BLE001 - 按钮是附加信息，失败不影响对话
            _next_step_data = None
    def _payload(_task, _unified) -> dict:
        return _build_assistant_payload(
            {
                "intent": intent.intent,
                "next_step": _next_step_data,
                "intent_reason": intent.reason,
                "intent_classified": intent.classified,
                "route_action": action,
                "intent_goal": intent.goal,
                "risk_level": intent.risk_level,
                "confidence": intent.confidence,
                # 资产引用：前端据此渲染缩略图（assistant 气泡内）
                "asset_refs": asset_refs,
                # 预算审计（agent_governance）：本轮工具调用数/耗时/上下文字符数与违规记录
                "tool_budget": budget.audit_payload() if budget is not None else None,
                # C6：本轮实际暴露给模型的只读工具（阶段裁剪结果，供审计与效果评估）
                "exposed_tools": exposed_tools,
                # Parent Agent 任务审计（Phase 3）：任务 ID 与终态，task_card 由统一构造注入
                "task_id": _task.id if _task is not None else None,
                "task_status": _task.status if _task is not None else None,
                "reply_to": user_msg.id,
                "turn_trace": _trace_block(),
            },
            unified_task=_unified,
            db=db,
            nav_request=nav_request,
        )

    # FX2：助手消息取号在写入时完成；提交撞 seq 唯一索引时回滚重放，
    # 导航 outbox 与任务闭环同上（complete_summary 非空）。
    _mark("chat.main", domain=_domain_decision.domain, intent=intent.intent)
    assistant_msg = turn.commit(
        TurnResult(
            reply=_append_pending_hint(reply, s),
            payload=_payload,
            task=turn.declared_task,
            nav_request=nav_request,
            complete_summary=str(reply)[:2000],
            side_tx=_audit_cbs,
            reply_to=user_msg.id,
            emit_event=True,
        )
    )

    return {
        "user_message": AgentMessageOut.model_validate(user_msg).model_dump(mode="json"),
        "assistant_message": AgentMessageOut.model_validate(assistant_msg).model_dump(mode="json"),
    }


