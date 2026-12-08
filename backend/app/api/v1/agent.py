"""导演台 Agent 会话接口：会话管理与消息持久化。

契约要点：
- 会话创建返回 201；project_id 若提供须真实存在（404 project_not_found）
- 会话删除为物理删除：级联清理消息、任务、计划、审批等对话上下文，不可恢复
- 会话归档为软删除（status=archived），消息保留，可从归档列表恢复
- 消息追加：seq 会话内自增（max+1），并发安全由唯一索引 (session_id, seq) 兜底
- 消息列表按 seq 升序分页，支持 after_seq 增量加载
- 归档会话只读：追加消息返回 409 session_archived
"""
import mimetypes
import re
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
    "可导航页面：剧本/评估/解析/分镜图/分镜/资产/合成导出/项目列表/设置/任务/系列/工作台。\n"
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


@router.delete("/{session_id}")
def delete_session(session_id: str, db: Session = Depends(get_db)) -> dict:
    """物理删除会话及其全部对话上下文，不可恢复。

    清理范围：消息、意图任务与计划步骤、确认事项、目标/计划/执行日志。
    项目、资产、生成产物等业务数据不级联删除（与归档语义保持一致）。
    """
    s = _get_session(db, session_id)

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
    max_seq = (
        db.scalar(
            select(func.max(AgentMessage.seq)).where(AgentMessage.session_id == session_id)
        )
        or 0
    )
    m = AgentMessage(
        id=agent_message_id(),
        session_id=session_id,
        role=payload.role,
        content=payload.content,
        payload=payload.payload,
        attachment_id=payload.attachment_id,
        seq=max_seq + 1,
        created_at=datetime.now(),
    )
    db.add(m)
    s.updated_at = datetime.now()
    db.commit()
    db.refresh(m)
    return AgentMessageOut.model_validate(m)


@router.get("/{session_id}/messages")
def list_messages(
    session_id: str,
    after_seq: int = Query(default=0, ge=0),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=50, ge=1, le=200),
    db: Session = Depends(get_db),
) -> dict:
    _get_session(db, session_id)
    q = select(AgentMessage).where(
        AgentMessage.session_id == session_id, AgentMessage.seq > after_seq
    )
    total = db.scalar(select(func.count()).select_from(q.subquery())) or 0
    items = (
        db.scalars(q.order_by(AgentMessage.seq.asc()).offset((page - 1) * page_size).limit(page_size))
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
    # 流程工具（合成/导出等）：批准后经流程工具执行通道执行（含状态机门禁）
    if confirmation is not None and confirmation.tool_name in PIPELINE_TOOL_REGISTRY:
        result = execute_pipeline_tool(db, confirmation.tool_name, approved=True, **(confirmation.args or {}))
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
    db.commit()
    return {
        "confirmation_id": confirmation_id,
        "verified": True,
        "job_status": verification.job_status,
        **(result.data or {}),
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
    if action not in rc.RESOLUTION_STATUS:
        raise biz_error(
            code='invalid_resolution',
            http=400,
            message='action 须为 approve / reject / revise / defer 之一',
        )
    resolved = rc.resolve(
        db,
        confirmation,
        resolution=action,
        user_response=payload.comment or action,
        comment=payload.comment,
        matched_by='button',
    )
    return rc.to_card(resolved)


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


def _approve_and_run_generate(db: Session, confirmation_id: str, comment: str):
    """对话即授权：审批记录留痕后立即放行并入队（与随手生成同一纪律）。"""
    from app.services import approvals
    from app.services.agent_tools import execute_tool

    approvals.resolve_confirmation(
        db, confirmation_id=confirmation_id, approve=True, comment=comment
    )
    return execute_tool(db, "run_generate", approved=True, confirmation_id=confirmation_id)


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
            failed.append(f"{name}（{executed.error_message}）")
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
    return reply, {
        "ok": bool(started),
        "auto_generate": True,
        "job_ids": [item["job_id"] for item in started if item.get("job_id")],
        "task_ids": [item["task_id"] for item in started if item.get("task_id")],
        "started": started,
        "failed": failed,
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

    from app.services.agent_tools import execute_tool

    started: list[dict] = []
    failed: list[str] = []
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
            failed.append(f"{label}（{executed.error_message}）")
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
        return (
            "分镜生成未能入队：" + "；".join(failed[:3]) + "。",
            {"ok": False, "auto_generate": True, "target": target, "failed": failed},
        )
    kind = "分镜视频" if target == "clip" else "分镜图"
    names = "、".join(item["name"] for item in started)
    reply = (
        f"已开始生成 {len(started)} 个镜头的{kind}：{names}。\n"
        "任务已入队，进度会显示在任务卡片；每张生成完成后图片会直接回写到本对话。"
    )
    if failed:
        reply += "\n以下镜头提交失败：" + "；".join(failed) + "。"
    return reply, {
        "ok": True,
        "auto_generate": True,
        "target": target,
        "job_ids": [item["job_id"] for item in started if item.get("job_id")],
        "task_ids": [item["task_id"] for item in started if item.get("task_id")],
        "started": started,
        "failed": failed,
    }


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
            return f"生成任务提交失败：{executed.error_message}", {
                "ok": False,
                "error_code": executed.error_code,
            }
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


# ── 对话内随手生成（文生图 / 图生图） ──
# 用户直接说「生成一张小狗的图片」或只上传参考图时，不落审批、不要求先建项目，
# 直接创建真实生成任务；结果由任务桥接回写为会话消息，在气泡内展示图片。
_QUICK_VIDEO_RE = re.compile(r"(视频|短片|片段|动画|音频|配音|音乐)")
# 管线语义（分镜/资产/合成/解析）不能当随手生成，必须走原审批或流程链路
_QUICK_PIPELINE_RE = re.compile(
    r"(镜头|分镜|第\s*\d+\s*镜|定妆|基准图|锚定图|资产|合成|导出|解析)"
)
_QUICK_IMAGE_RE = re.compile(r"(图片|图像|画面|插画|海报|壁纸|头像|出图|画一张|画一幅)")
_QUICK_PROJECT_NAME = "随手生成"


def _wants_quick_generation(text: str, has_refs: bool) -> bool:
    """判断是否为『直接出图』请求（排除视频与分镜/资产等管线语义）。"""
    t = (text or "").strip()
    if _QUICK_VIDEO_RE.search(t) or _QUICK_PIPELINE_RE.search(t):
        return False
    if not t:
        # 只上传参考图、无文字：按图生图处理
        return bool(has_refs)
    if has_refs:
        return True
    return bool(_QUICK_IMAGE_RE.search(t))


def _pick_quick_workflow(db: Session, *, need_reference: bool):
    """挑选随手生成用的图片工作流：有参考图选图生图，否则选纯文生图。"""
    from app.models import Workflow
    from app.services.workflow.capabilities import declared_reference_slots

    mode = "image_to_image" if need_reference else "text_to_image"
    candidates = (
        db.query(Workflow)
        .filter(Workflow.workflow_type == "image", Workflow.status == "published")
        .order_by(
            Workflow.is_default.desc(),
            Workflow.is_builtin.desc(),
            Workflow.created_at.asc(),
        )
        .all()
    )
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


def _try_quick_generate(
    db: Session,
    session_id: str,
    text: str,
    attachments: list[dict],
    unified_task=None,
) -> dict | None:
    """对话内随手生成：真实创建生成任务（文生图 / 图生图），结果回写气泡。

    返回 {"reply", "job_id", "task"}；未命中随手生成（或缺少可用工作流）时返回 None，
    由调用方回落到原有审批/主对话链路。
    """
    from app.models import Job, ids
    from app.services import task_orchestrator

    has_refs = bool(attachments)
    if not _wants_quick_generation(text, has_refs):
        return None
    workflow = _pick_quick_workflow(db, need_reference=has_refs)
    if workflow is None:
        return None

    media: dict[str, str] = {}
    if has_refs:
        root = _attachment_root(session_id)
        slots = _quick_reference_slots(workflow.capabilities, len(attachments))
        for slot, item in zip(slots, attachments):
            path = root / item["id"]
            if path.is_file():
                media[slot] = str(path)
        if not media:
            return None

    prompt = (text or "").strip() or "以参考图为主体，保持主体一致，生成一张高质量图片"
    project = _ensure_quick_project(db)
    job = Job(
        id=ids.job_id(),
        project_id=project.id,
        shot_id=None,
        job_type="generate_keyframe",
        workflow_id=workflow.id,
        workflow_version=workflow.version,
        params={
            "__quick_generate__": True,
            "prompt": prompt,
            **({"__media__": media} if media else {}),
        },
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
    return {"reply": reply, "job_id": job.id, "task": unified_task}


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

    @model_validator(mode="after")
    def _require_content_or_attachments(self):
        if not self.content.strip() and not self.attachments:
            raise ValueError("content 与 attachments 至少提供一项")
        return self


# 聊天参考图：单次最多 9 张（对应 H3 的 ref_image_0..8），单张 ≤20MB，仅常见图片格式
_ATTACH_MAX_FILES = 9
_ATTACH_MAX_BYTES = 20 * 1024 * 1024
_ATTACH_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".gif"}
_ATTACH_NAME_RE = re.compile(r"^[0-9a-f]{32}\.(?:png|jpe?g|webp|gif)$")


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
    """把本轮附件写进 LLM 上下文（只描述引用，不伪造图片内容）。"""
    lines = [
        "【本轮用户附带的参考图（按上传顺序，可作为多图参考生图/生视频的参考素材）】",
    ]
    for idx, item in enumerate(attachments, 1):
        lines.append(f"{idx}. {item['name']} → {item['url']}")
    lines.append("你无法直接查看图片像素内容，只能按序号/名称引用这些参考图，不要虚构图片内容。")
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


def _handle_video_workflow(db: Session, s: AgentSession, text: str) -> tuple[str | None, dict | None]:
    """视频生成工作流（『生成XX视频』端到端流程）。

    命中工作流时返回 (回复, 附加payload)；未命中返回 (None, None)，交回主流程处理。
    流程：项目查重（存在则提示继续对话）→ 自动创建项目 → 询问剧本来源（自输/搜索网页）
    → 生成剧本 → 确认循环（可以则保存，否则按建议修改后再次确认）。
    状态存 AgentSession.workflow_state，流转由确定性代码执行。
    """
    from app.services import video_workflow as vw

    state = vw.get_workflow_state(s)
    stage = state.get("stage") or vw.STAGE_IDLE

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
            materials, urls = vw.search_web_materials(project_name)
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
        if confirm == "revise":
            try:
                revised = vw.revise_script(
                    state.get("project_name") or "",
                    state.get("script_draft") or "",
                    text,
                    style=state.get("style"),
                    orientation=state.get("orientation"),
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
            _stale = rc.get_pending(db, s.id)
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


def _pending_label(confirmation) -> str:
    '''待确认事项的中文称谓（带版本号），不混用不同版本的审核状态。

    剧本尚未保存（无 ScriptVersion 行）时版本号为 0/空，此时称『剧本草稿』，
    不展示『第 0 版』这类不存在的版本，避免误导用户。
    '''
    base = '剧本' if (confirmation.target_type or '') == 'script' else '对象'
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
    db: Session, s: AgentSession, session_id: str, text: str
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

    pendings = rc.list_pending_all(db, session_id)
    if not pendings:
        return None, None

    parsed = rc.parse_confirmation_response(text)
    resolution = parsed['resolution']
    if resolution == 'unclear':
        # 不猜测：回落主对话，由上下文注入的待确认提示辅助理解
        return None, None

    if len(pendings) > 1 and not _mentions_pending_target(text, pendings):
        lines = [
            f'{i}. {_pending_label(c)}（待确认问题：{c.question or "未记录"}）'
            for i, c in enumerate(pendings, 1)
        ]
        return (
            '当前有多个待确认事项，请明确您指的是哪一项：\n' + '\n'.join(lines),
            {'route_action': 'confirmation_clarify', 'pending_count': len(pendings)},
        )

    confirmation = pendings[-1]
    label = _pending_label(confirmation)
    revision_request = parsed.get('revision_request')

    confirmation = rc.resolve(
        db,
        confirmation,
        resolution=resolution,
        user_response=text,
        comment=revision_request,
        matched_by='pending_confirmation',
    )
    base_payload = {
        'route_action': 'confirmation_resolved',
        'resolution': resolution,
        'confirmation': rc.to_card(confirmation),
    }

    if resolution == 'approve':
        # 剧本确认通过必须在此处完成『保存剧本 + 阶段推进』。
        # 若只回一句『准备进入下一阶段』就直接 return，会出现两个缺陷：
        # 1) 阶段永远停在 script_draft，_handle_video_workflow 的 script_draft
        #    分支不会再被调用，后续制作流程永不启动；
        # 2) script_draft 未被清除，下一轮对话再次命中草稿分支，
        #    导致同一份剧本被重复发送。
        from app.services import video_workflow as vw
        state = vw.get_workflow_state(s)
        if (
            (confirmation.target_type or '') == 'script'
            and state.get('stage') == vw.STAGE_SCRIPT_DRAFT
            and state.get('project_id')
        ):
            from app.services.pipeline_tools import tool_save_script
            try:
                result = tool_save_script(
                    db, state['project_id'], state.get('script_draft') or ''
                )
            except Exception as e:  # noqa: BLE001
                return (
                    f'剧本保存失败：{e}。请重试，或直接说明修改方向。',
                    {**base_payload, 'workflow': 'script_save_failed'},
                )
            version = result.get('version') if isinstance(result, dict) else None
            project_id = state['project_id']
            state['stage'] = vw.STAGE_SCRIPT_CONFIRMED
            state.pop('script_draft', None)
            vw.set_workflow_state(db, s, state)
            if version is not None:
                rc.record_script_approval(
                    db, project_id=project_id, version=version
                )
            vlabel = version if version is not None else '最新'
            base_payload['workflow'] = 'script_saved'
            base_payload['script_version'] = version
            return (
                f'收到，当前{label}已审核通过，剧本已保存（版本 v{vlabel}）。'
                '下一步只能先做剧本解析：解析完成后才能确定角色、场景、道具与分镜数量，'
                '之后才进入资产库环节。回复『开始解析』我将发起剧本分析。',
                base_payload,
            )
        return (
            f'收到，当前{label}已审核通过。我将检查后续依赖条件，准备进入下一阶段。',
            base_payload,
        )

    if resolution == 'defer':
        return (
            f'好的，当前{label}继续保持待审核状态，不会启动后续生成。'
            '你可以继续提出修改意见。',
            base_payload,
        )

    # reject / revise：均进入修改流程，且不启动后续依赖任务
    if revision_request:
        from app.services import video_workflow as vw

        state = vw.get_workflow_state(s)
        if state.get('stage') == vw.STAGE_SCRIPT_DRAFT and state.get('project_id'):
            try:
                revised = vw.revise_script(
                    state.get('project_name') or '',
                    state.get('script_draft') or '',
                    revision_request,
                    style=state.get('style'),
                    orientation=state.get('orientation'),
                )
            except Exception as e:  # noqa: BLE001
                return (
                    f'剧本修改失败：{e}。请重试或直接说明修改方向。',
                    {**base_payload, 'workflow': 'revise_failed'},
                )
            state['script_draft'] = revised
            state['revision_count'] = int(state.get('revision_count') or 0) + 1
            vw.set_workflow_state(db, s, state)
            # 新版本重新提交审核：版本号递增、轮次递增；旧版本的拒绝结论保留
            latest = rc.latest_script_version(db, state['project_id'])
            base_version = max(
                int(confirmation.target_version or 0),
                latest.version if latest is not None else 0,
            )
            next_version = base_version + 1
            question = (
                '请确认新版本剧本是否可以？回复『可以』我将保存；'
                '如需继续修改，请直接提出改进建议。'
            )
            new_confirmation = rc.create_script_review(
                db,
                session_id=session_id,
                project_id=state['project_id'],
                question=question,
                target_version=next_version,
                round_no=int(confirmation.round or 1) + 1,
            )
            return (
                f'收到，当前{label}审核未通过。已按您的要求调整（第 '
                f'{state["revision_count"]} 次修改），修改后剧本如下：\n\n{revised}\n\n'
                f'这是一份新版本（第 {next_version} 版）。{question}',
                {
                    **base_payload,
                    'workflow': 'script_revised',
                    'confirmation': rc.to_card(new_confirmation),
                },
            )
        return (
            f'收到，当前{label}审核未通过。我会重点按您的要求调整：{revision_request}。'
            '修改完成后重新提交审核，在此之前不会启动后续资产生成任务。',
            base_payload,
        )

    return (
        f'收到，当前{label}暂不通过。我不会继续执行后续资产生成任务。'
        '请告诉我需要修改的内容，我会修改后重新提交审核。',
        base_payload,
    )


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
        raise biz_error(code="invalid_request", http=422, message="请选择要上传的图片")
    if len(files) > _ATTACH_MAX_FILES:
        raise biz_error(
            code="invalid_request",
            http=422,
            message=f"单次最多上传 {_ATTACH_MAX_FILES} 张参考图",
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
                message=f"仅支持 PNG/JPG/WEBP/GIF 图片：{original or '未命名文件'}",
            )
        data = await upload.read()
        if not data:
            raise biz_error(code="invalid_attachment", http=422, message=f"文件为空：{original}")
        if len(data) > _ATTACH_MAX_BYTES:
            raise biz_error(
                code="invalid_attachment",
                http=422,
                message=f"单张图片不能超过 20MB：{original}",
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
            tick_result = agent_runtime.tick(None, goal.goal_id, trigger="chat", db=db)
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

    _seq = (
        db.scalar(select(func.max(AgentMessage.seq)).where(AgentMessage.session_id == session_id))
        or 0
    ) + 1
    assistant_msg = AgentMessage(
        id=agent_message_id(),
        session_id=session_id,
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
            },
            unified_task=unified_task,
            db=db,
        ),
        seq=_seq,
        created_at=datetime.now(),
    )
    db.add(assistant_msg)
    s.updated_at = datetime.now()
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
        tick_result = agent_runtime.tick(None, goal.goal_id, trigger="chat", db=db)
        reply = tick_result.message or "已提高预算上限，正在继续推进。"

    from app.services import parent_agent, task_orchestrator

    if task is not None and task.status == "pending":
        parent_agent.transition_task(db, task, "running", result_summary=reply[:2000])
    if unified_task is not None:
        task_orchestrator.set_task_step(db, unified_task, step="running", message=reply[:500])

    _seq = (
        db.scalar(select(func.max(AgentMessage.seq)).where(AgentMessage.session_id == session_id))
        or 0
    ) + 1
    assistant_msg = AgentMessage(
        id=agent_message_id(),
        session_id=session_id,
        role="assistant",
        content=reply,
        payload=_build_assistant_payload(
            {
                "intent": intent.intent,
                "route_action": "agent_runtime_budget",
                "goal_id": goal.goal_id,
                "budget": budget_payload_by_id(db, goal.goal_id),
            },
            unified_task=unified_task,
            db=db,
        ),
        seq=_seq,
        created_at=datetime.now(),
    )
    db.add(assistant_msg)
    s.updated_at = datetime.now()
    db.commit()
    db.refresh(assistant_msg)
    return {
        "user_message": AgentMessageOut.model_validate(user_msg).model_dump(mode="json"),
        "assistant_message": AgentMessageOut.model_validate(assistant_msg).model_dump(mode="json"),
    }


def _handle_chat_review(
    db: Session, s: AgentSession, session_id: str, text: str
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
    tick_view = agent_runtime.tick(None, goal.goal_id, trigger="chat", db=db)
    # 审核通过后计划会继续往下走；若本次 tick 仍可推进则再补推（最多 3 次）
    for _ in range(2):
        if getattr(tick_view, "busy", False):
            break
        state = getattr(tick_view, "lifecycle_state", "") or getattr(
            tick_view, "status", ""
        )
        if state != "running":
            break
        tick_view = agent_runtime.tick(None, goal.goal_id, trigger="chat", db=db)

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
) -> dict | None:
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
        tick_result = agent_runtime.tick(None, active.goal_id, trigger="chat", db=db)
        goal_id, plan_id = active.goal_id, tick_result.plan_id
        tick_view = tick_result
    else:
        import time as _time

        settings = get_settings()
        # C2：GoalSpec 是计划生成的唯一输入（指纹、成功标准都由它推导）
        _spec = getattr(route, "spec", None)
        loop_result = agent_runtime.run_agent_loop(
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

    # 任务状态流转：只按真实结果流转（与现有 GUIDE 分支口径一致）
    from app.services import parent_agent, task_orchestrator

    if task is not None:
        if lifecycle == "completed":
            parent_agent.complete_task(db, task, reply[:2000])
        elif lifecycle == "failed":
            parent_agent.fail_task(db, task, reply[:2000])
        elif lifecycle == "cancelled":
            parent_agent.cancel_task(db, task, "agent_runtime_cancelled")
        elif lifecycle == "waiting_approval":
            parent_agent.transition_task(db, task, "waiting_approval", result_summary=reply[:2000])
        elif task.status == "pending":
            parent_agent.transition_task(db, task, "running", result_summary=reply[:2000])
    if unified_task is not None:
        if lifecycle == "completed":
            task_orchestrator.complete_task(db, unified_task, summary=reply[:2000])
        elif lifecycle == "failed":
            task_orchestrator.fail_task(
                db, unified_task, error_code="agent_runtime_failed", error_msg=reply[:2000]
            )
        elif lifecycle == "cancelled":
            task_orchestrator.cancel_task(db, unified_task, reason="agent_runtime_cancelled")
        else:
            task_orchestrator.set_task_step(
                db, unified_task, step=lifecycle or "running", message=reply[:500]
            )

    # 本分支可能已写入审批/工具审计消息占用 seq，助手回复按当前最大值取号
    _assistant_seq = (
        db.scalar(select(func.max(AgentMessage.seq)).where(AgentMessage.session_id == session_id))
        or 0
    ) + 1
    assistant_msg = AgentMessage(
        id=agent_message_id(),
        session_id=session_id,
        role="assistant",
        content=reply,
        payload=_build_assistant_payload(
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
                "task_id": task.id if task is not None else None,
                "task_status": task.status if task is not None else None,
                # Agent Runtime 载荷（B8：前端据此展示目标卡片与计划步骤）
                "goal_id": goal_id,
                "plan_id": plan_id,
                "lifecycle_state": lifecycle,
                "tick": tick_payload,
                # D7：等待审核时展示的目标快照（asset_id + version）
                "review": review_payload,
            },
            unified_task=unified_task,
            db=db,
        ),
        seq=_assistant_seq,
        created_at=datetime.now(),
    )
    db.add(assistant_msg)
    s.updated_at = datetime.now()
    db.commit()
    db.refresh(assistant_msg)
    return {
        "user_message": AgentMessageOut.model_validate(user_msg).model_dump(mode="json"),
        "assistant_message": AgentMessageOut.model_validate(assistant_msg).model_dump(mode="json"),
    }


@router.post("/{session_id}/chat")
def chat(session_id: str, payload: ChatRequest, db: Session = Depends(get_db)) -> dict:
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
            content=payload.content,
            payload={"attachments": attachments} if attachments else None,
            seq=max_seq + 1,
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

    # 1.30 待确认事项优先解析（Confirmation Intent Resolver）
    # 存在有效待确认事项时，用户的『可以 / 不可以 / 退回 / 再改改 / 再看看』
    # 必须先按该事项解释，不能因回答过短就当普通闲聊；解析结论直接改业务状态。
    # V2 修正：导航请求（如「去分镜页」）不走确认裁决，避免有挂起审批时导航被短路（坑 4）。
    from app.services.intent_router import _pipeline_action_of as _fast_pipeline
    _fast_action = _fast_pipeline(payload.content)
    if _fast_action == "navigate_workspace":
        pending_reply, pending_payload = None, None
    else:
        pending_reply, pending_payload = _handle_pending_confirmation(
            db, s, session_id, payload.content
        )
    if pending_reply is not None:
        # 裁决会额外写入 role=approval 审计消息占用 seq；统一走 append_session_message 取号（P5）
        pending_msg = append_session_message(
            db,
            session_id,
            role="assistant",
            content=pending_reply or "",
            payload=pending_payload or {},
            session=s,
            emit_event=False,
        )
        db.commit()
        db.refresh(pending_msg)
        return {
            "user_message": AgentMessageOut.model_validate(user_msg).model_dump(mode="json"),
            "assistant_message": AgentMessageOut.model_validate(pending_msg).model_dump(mode="json"),
        }

    # 1.32 对话内审核（D7）：Goal 停在 review_gate 等待时，先尝试把本条消息
    # 当作审核答复（「都通过」「角色A 重做」「第 3 镜不行」）。不命中则继续原有链路。
    if _fast_action != "navigate_workspace":
        review_reply, review_result_payload = _handle_chat_review(
            db, s, session_id, payload.content
        )
    else:
        review_reply, review_result_payload = None, None
    if review_reply is not None:
        review_msg = append_session_message(
            db,
            session_id,
            role="assistant",
            content=review_reply or "",
            payload=review_result_payload or {},
            session=s,
            emit_event=False,
        )
        db.commit()
        db.refresh(review_msg)
        return {
            "user_message": AgentMessageOut.model_validate(user_msg).model_dump(mode="json"),
            "assistant_message": AgentMessageOut.model_validate(review_msg).model_dump(mode="json"),
        }

    # 存在待确认事项且本条不是可判定的答复：跳过视频工作流，避免再次抛出
    # 同一个『请确认剧本是否可以』问题（重复询问是本次整改要消除的缺陷）
    from app.services import review_confirmation as _rc

    has_pending = _rc.get_pending(db, session_id) is not None

    # 1.34 领域路由门（媒体对话 MC1a，P3/P18）：音乐和 MV 请求不进入短剧链路。
    # 媒体处理器在 MC4/MC5 接入，此前按「功能未开启」口径回复提示；
    # 关键是不能落进视频生成工作流、随手生成、直生成和项目上下文注入。
    from app.services.chat.domain_router import (
        DOMAIN_DRAMA,
        DOMAIN_MUSIC,
        DOMAIN_MV,
        decide_domain,
    )
    _has_audio_attachment = any(
        str(a.get("mime") or "").startswith("audio/") for a in attachments
    )
    _mentions_media_visual = bool(re.search(r"视频|画面|短片", payload.content or ""))
    _domain_decision = decide_domain(
        payload.content,
        has_audio_attachment=_has_audio_attachment,
        mentions_video_or_picture=_mentions_media_visual,
    )
    if _domain_decision.domain in (DOMAIN_MUSIC, DOMAIN_MV):
        _media_reply = "音乐和 MV 对话功能未开启，可以到 /music、/mv 页面使用。"
        assistant_msg = append_session_message(
            db,
            session_id,
            role="assistant",
            content=_media_reply,
            payload=_build_assistant_payload(
                {
                    "route_action": "media_chat_disabled",
                    "domain": _domain_decision.domain,
                }
            ),
            session=s,
            emit_event=False,
        )
        db.commit()
        db.refresh(assistant_msg)
        return {
            "user_message": AgentMessageOut.model_validate(user_msg).model_dump(mode="json"),
            "assistant_message": AgentMessageOut.model_validate(assistant_msg).model_dump(mode="json"),
        }

    # 1.35 视频生成工作流（『生成XX视频』端到端流程：项目查重/创建 → 剧本来源 → 生成 → 确认循环）
    # 命中工作流时直接落助手消息返回，不进入意图路由与主对话
    if has_pending or _domain_decision.domain != DOMAIN_DRAMA:
        wf_reply, wf_payload = None, None
    else:
        wf_reply, wf_payload = _handle_video_workflow(db, s, payload.content)
    if wf_reply is not None:
        assistant_msg = append_session_message(
            db,
            session_id,
            role="assistant",
            content=wf_reply,
            payload=_build_assistant_payload({"route_action": "video_workflow", **(wf_payload or {})}),
            session=s,
            emit_event=False,
        )
        db.commit()
        db.refresh(assistant_msg)
        return {
            "user_message": AgentMessageOut.model_validate(user_msg).model_dump(mode="json"),
            "assistant_message": AgentMessageOut.model_validate(assistant_msg).model_dump(mode="json"),
        }

    # 1.36 随手生成（A 方案）：会话已绑定草稿项目「随手生成」时，明确的出图请求
    # 继续走随手出图，不要求对象 ID（草稿项目没有分镜/实体，普通生成路径会追问对象）
    if s.project_id and _domain_decision.domain == DOMAIN_DRAMA:
        _quick_proj = db.get(Project, s.project_id)
        if _quick_proj is not None and (_quick_proj.settings or {}).get("origin") == "quickgen":
            from app.services.quickgen import try_quick_image

            quick_reply, quick_payload = try_quick_image(db, s, payload.content)
            if quick_reply is not None:
                # 随手生成会写审批/工具事件消息占用 seq；统一走 append_session_message 取号（P5）
                assistant_msg = append_session_message(
                    db,
                    session_id,
                    role="assistant",
                    content=quick_reply,
                    payload=_build_assistant_payload(
                        {"route_action": "quick_image", "approval": quick_payload}
                    ),
                    session=s,
                    emit_event=False,
                )
                db.commit()
                db.refresh(assistant_msg)
                return {
                    "user_message": AgentMessageOut.model_validate(user_msg).model_dump(mode="json"),
                    "assistant_message": AgentMessageOut.model_validate(assistant_msg).model_dump(mode="json"),
                }

    # 1.37 对话内公共资产直生成：在意图路由之前确定性接管。
    # - 「全部/继续/剩下…生成」→ 补齐缺失的公共资产
    # - 消息带明确实体 ID + 生成意图 → 只生成该实体
    # 意图模型会把这些判为范围不明而要求澄清，但结合当前项目可直接执行；
    # 用户明确要求即视为授权，直接入队并回写进度与产物。
    if s.project_id and not has_pending and _domain_decision.domain == DOMAIN_DRAMA:
        # Agent Runtime 开启时，目标型请求统一由 Runtime 规划执行（Goal/Plan/审批）；
        # 对话直生成只在 Runtime 关闭时作为兜底通道，避免两套编排互相抢占。
        from app.core.config import get_settings as _get_settings

        _runtime_chat_on = bool(
            getattr(_get_settings(), "agent_runtime_chat_enabled", False)
        )
        direct = None
        if not _runtime_chat_on:
            direct = _try_batch_generate_assets(db, s, session_id, payload.content)
            if direct is None:
                direct = _try_batch_generate_shots(db, s, session_id, payload.content)
            if direct is None and _is_entity_generate_request(payload.content):
                candidate = _try_create_generate_approval(db, s, session_id, payload.content)
                if candidate is not None and (candidate[1] or {}).get("auto_generate"):
                    direct = candidate
        if direct is not None:
            direct_reply, direct_payload = direct
            # 生成会写审批/工具事件消息占用 seq；统一走 append_session_message 取号（P5）
            assistant_payload = {"route_action": "generate_assets", "approval": direct_payload}
            task_cards = _task_cards_for(direct_payload.get("task_ids") or [], db)
            if task_cards:
                assistant_payload["task_cards"] = task_cards
            assistant_msg = append_session_message(
                db,
                session_id,
                role="assistant",
                content=direct_reply,
                payload=_build_assistant_payload(assistant_payload),
                session=s,
                emit_event=False,
            )
            db.commit()
            db.refresh(assistant_msg)
            return {
                "user_message": AgentMessageOut.model_validate(user_msg).model_dump(mode="json"),
                "assistant_message": AgentMessageOut.model_validate(assistant_msg).model_dump(mode="json"),
            }

    # 1.3.5 联网搜索分支（联网搜索整改 Phase 3）：
    # 确定性识别搜索请求（『搜索/搜一下/查一下/联网查』等指令前缀），
    # 执行真实搜索（SearchRun 状态机 + 日志先行 + 结果验证 + 网页读取），
    # 再由 LLM 基于真实搜索结果总结（不伪装搜索、不编造结果、保留来源 URL）
    # P2 修正（MC1a）：只有出现明确联网词才触发，『查一下/查询/查查』不再算联网。
    # 判定统一放在 chat.domain_router.is_web_search_request，避免两处正则漂移。
    from app.services.chat.domain_router import is_web_search_request as _is_web_search

    if _is_web_search(payload.content):
        from app.services.search_service import run_web_search

        search_record = run_web_search(
            db,
            payload.content,
            session_id=session_id,
            project_id=s.project_id,
        )
        if search_record["status"] in ("failed", "empty"):
            # 搜索失败/空结果：如实反馈，不编造结果
            fail_reply = (
                f"联网搜索失败（{search_record.get('error') or '无有效结果'}）。"
                "您可以调整关键词后重试，或直接描述您想了解的内容。"
                if search_record["status"] == "failed"
                else f"搜索『{search_record['query']}』没有找到有效结果。"
                "建议调整关键词后重试，或直接描述您想了解的内容。"
            )
            assistant_msg = append_session_message(
                db,
                session_id,
                role="assistant",
                content=fail_reply,
                payload=_build_assistant_payload({"route_action": "web_search", "search": search_record}),
                session=s,
                emit_event=False,
            )
            db.commit()
            db.refresh(assistant_msg)
            return {
                "user_message": AgentMessageOut.model_validate(user_msg).model_dump(mode="json"),
                "assistant_message": AgentMessageOut.model_validate(assistant_msg).model_dump(mode="json"),
            }
        # 搜索成功/partial：组装真实搜索结果上下文，LLM 基于此总结
        from app.services.search_service import get_search_run_detail

        search_detail = get_search_run_detail(db, search_record["search_run_id"])
        result_lines = []
        for i, item in enumerate((search_detail or {}).get("results") or [], 1):
            content_part = f" 正文摘要：{item.get('content')[:1500]}" if item.get("content") else ""
            result_lines.append(
                f"{i}. {item['title']}（{item['domain']}，读取状态 {item['fetch_status']}）"
                f"\n   链接：{item['url']}"
                f"\n   摘要：{item['snippet'][:300]}{content_part}"
            )
        search_context = (
            f"以下是系统刚执行的真实联网搜索结果（关键词：{search_record['query']}，"
            f"引擎：{search_record['provider']}，{search_record['valid_result_count']} 条有效结果，"
            f"耗时 {search_record['duration_ms']}ms）。请只基于这些结果回答用户问题，"
            "重要事实保留来源链接，读取失败的来源不要引用其正文：\n\n" + "\n\n".join(result_lines)
        )
        from app.integrations.llm import LLMClient as _SearchLLMClient

        try:
            search_reply = _SearchLLMClient().chat_messages(
                [
                    {"role": "system", "content": get_prompt("director_system")},
                    {
                        "role": "user",
                        "content": f"{payload.content}\n\n{search_context}",
                    },
                ],
                json_mode=False,
            ).strip()
        except Exception as e:
            # LLM 总结失败：直接返回搜索结果列表（真实结果仍然可用，不因总结失败丢弃）
            search_reply = (
                f"已为您完成联网搜索（关键词：{search_record['query']}，"
                f"{search_record['valid_result_count']} 条有效结果）。结果摘要总结失败（{e}），"
                "以下是来源列表：\n\n" + "\n".join(
                    f"- {item['title']}：{item['url']}"
                    for item in (search_detail or {}).get("results") or []
                )
            )
        assistant_msg = append_session_message(
            db,
            session_id,
            role="assistant",
            content=search_reply,
            payload=_build_assistant_payload({"route_action": "web_search", "search": search_record}),
            session=s,
            emit_event=False,
        )
        db.commit()
        db.refresh(assistant_msg)
        return {
            "user_message": AgentMessageOut.model_validate(user_msg).model_dump(mode="json"),
            "assistant_message": AgentMessageOut.model_validate(assistant_msg).model_dump(mode="json"),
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
    _pending_hint = _rc.build_pending_hint(db, session_id)
    if _pending_hint:
        focus_hint = (_pending_hint + "\n" + focus_hint) if focus_hint else _pending_hint
    intent = classify_intent(
        payload.content,
        recent_messages=[{"role": m.role, "content": m.content} for m in recent],
        session_summary=s.summary,
        focus_hint=focus_hint,
        # 上下文有效性以经数据库验证的焦点实体或有效待确认事项为准，
        # 不能用 focus_hint 是否为空判断（存在执行态即非空）
        has_valid_context=bool(focus is not None or _pending_hint),
    )
    # Intent Resolver（意图识别改造 Phase 2）：融合意图结果与结构化上下文，
    # 实体引用解析优先级：显式 ID > 焦点上下文 > 澄清；实体 ID 一律数据库验证
    from app.services.intent_resolver import resolve_intent

    resolved = resolve_intent(db, s, payload.content, intent, current_seq=max_seq + 1)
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
    # Parent Agent（意图识别改造 Phase 3）：执行类意图创建任务运行时记录
    # （AgentTask 落库：goal/risk_level/confidence/success_criteria 快照），
    # 任务状态由各执行分支流转（completed/failed），query/analysis/ambiguous 不建任务
    from app.services import parent_agent

    task = parent_agent.create_task_from_intent(db, session_id, user_msg, resolved)
    # 统一任务编排层（Phase 2）：执行类意图同步创建统一 Task（幂等：同一 agent_task_id 复用已有 Task）
    from app.services import task_orchestrator
    unified_task = None
    if task is not None:
        unified_task = task_orchestrator.create_task(
            db,
            session_id=session_id,
            task_type=resolved.intent,
            title=task.intent_goal,
            agent_task_id=task.id,
            project_id=s.project_id,
        )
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
        if _rt_response is not None:
            return _rt_response

    # 生成请求预解析：定位不到目标时不落固定文案，回落主对话由大模型结合上下文兜底
    guide_reply, guide_approval = None, None
    quick_generation = False
    # 导航请求单独承载（Phase 1.5）：导航是意图层产物，不能混进 approval 字段
    nav_request: dict | None = None
    if action == NextAction.GUIDE:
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
        # Parent Agent 任务状态流转（Phase 3）：本轮同步分支结束时按结果落终态
        if task is not None:
            if quick_generation:
                # 随手生成已入队：上层 AgentTask 完成（提交动作成功），
                # 统一 Task 保持 queued/running，由 job 事件桥接闭环并回写结果图片
                parent_agent.complete_task(db, task, "已提交生成任务，等待出图")
            elif action == NextAction.GUIDE and approval_info:
                # 生成请求落地为审批申请（P0 状态语义修复 2026-11-25）：
                # 申请提交成功只代表『等待人工审批』，任务置 waiting_approval，
                # 不再误标 completed（审批裁决/执行结果由 approvals 链路回写）；
                # 提交失败则任务标 failed（摘要与事实一致，不虚报成功）
                if approval_info.get("quick") or approval_info.get("auto_generate"):
                    # 对话即授权（随手生成/明确要求生成公共资产）：任务已直接入队。
                    # 提交动作本身完成；统一 Task 不在此闭环，而是挂上 Job 阶段，
                    # 等 Job 终态桥接后把结果图回写到会话气泡（否则气泡永远没有图）。
                    parent_agent.complete_task(db, task, "已提交生成任务")
                    if unified_task is not None:
                        task_orchestrator.attach_job_stage(
                            db,
                            unified_task,
                            job_id=approval_info.get("job_id"),
                            stage_key="generate",
                            stage_name=(
                                "生成图片" if approval_info.get("quick") else "生成资产"
                            ),
                        )
                elif approval_info.get("ok"):
                    parent_agent.transition_task(db, task, "waiting_approval", result_summary="已创建生成审批申请，等待人工审批")
                    if unified_task is not None:
                        task_orchestrator.set_task_step(
                            db, unified_task,
                            step="waiting_approval",
                            message="已创建生成审批申请，等待人工审批",
                        )
                else:
                    parent_agent.fail_task(db, task, str(reply)[:2000])
                    if unified_task is not None:
                        task_orchestrator.fail_task(db, unified_task, error_code="approval_submit_failed", error_msg=str(reply)[:2000])
            elif action == NextAction.PIPELINE:
                parent_agent.complete_task(db, task, str(reply)[:2000])
                _pipeline_result = approval_info if isinstance(approval_info, dict) else {}
                if _pipeline_result.get("async") and _pipeline_result.get("job_id"):
                    # 异步流程操作（剧本解析）：统一任务已挂上 Job 阶段，
                    # 终态由 Job 事件桥接闭环；此处标完成会让任务卡一提交就停在 100%
                    pass
                elif _pipeline_result.get("ok") is False and unified_task is not None:
                    task_orchestrator.fail_task(
                        db, unified_task,
                        error_code=_pipeline_result.get("error_code") or "pipeline_action_failed",
                        error_msg=str(reply)[:2000],
                    )
                elif unified_task is not None:
                    task_orchestrator.complete_task(db, unified_task, summary=str(reply)[:2000])
            else:
                # 澄清/拒绝：任务取消（用户补充信息后将产生新任务）
                parent_agent.cancel_task(db, task, f"route={action}")
                if unified_task is not None:
                    task_orchestrator.cancel_task(db, unified_task, reason=f"route={action}")
        # 本分支内可能已写入审批/工具审计消息（如随手生成的自动审批留痕）占用 seq，
        # 助手回复必须按当前最大 seq 取号，否则撞 (session_id, seq) 唯一索引
        _assistant_seq = (
            db.scalar(
                select(func.max(AgentMessage.seq)).where(AgentMessage.session_id == session_id)
            )
            or 0
        ) + 1
        assistant_msg = AgentMessage(
            id=agent_message_id(),
            session_id=session_id,
            role="assistant",
            content=reply,
            payload=_build_assistant_payload(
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
                    "task_id": task.id if task is not None else None,
                    "task_status": task.status if task is not None else None,
                },
                unified_task=unified_task,
                db=db,
                nav_request=nav_request,
            ),
            seq=_assistant_seq,
            created_at=datetime.now(),
        )
        db.add(assistant_msg)
        # 导航事实落 outbox（与消息同事务提交，避免事件先于数据可见）
        _write_nav_workspace_event(db, session_id, s, nav_request)
        s.updated_at = datetime.now()
        db.commit()
        db.refresh(assistant_msg)
        return {
            "user_message": AgentMessageOut.model_validate(user_msg).model_dump(mode="json"),
            "assistant_message": AgentMessageOut.model_validate(assistant_msg).model_dump(mode="json"),
        }

    # 1.5 关联项目时注入真实项目上下文（只读工具查询，不触发任何生成）
    # 审计要求（单 Agent 方案 §10/§16）：每次工具调用落一条 role=tool_event 消息，
    # payload 记录 tool_name/args/ok/error_code/duration_ms；tool_event 不进入对话上下文
    # （历史窗口仅取 user/assistant），仅作审计与追踪用途
    system_prompt = get_prompt("director_system")
    tool_event_seq = max_seq + 1  # user 消息为 max_seq+1，tool_event 从 max_seq+2 起
    # 本轮可展示的资产引用（供前端气泡内渲染缩略图；只含 asset_id 等元数据，
    # 不含文件系统路径，前端经 /api/assets/{id}/file?thumb=true 取图）
    asset_refs: list[dict] = []
    exposed_tools: list[str] | None = None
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
        # 工具调用审计落库（LLM 失败也不丢失审计记录，故在此即提交）
        for tool_name, tool_args, result in tool_calls:
            tool_event_seq += 1
            db.add(
                AgentMessage(
                    id=agent_message_id(),
                    session_id=session_id,
                    role="tool_event",
                    content="",
                    payload={
                        "tool_name": tool_name,
                        "args": tool_args,
                        "ok": result.ok,
                        "error_code": result.error_code,
                        "duration_ms": result.duration_ms,
                    },
                    seq=tool_event_seq,
                    created_at=datetime.now(),
                )
            )
        db.commit()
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
    if history:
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
    client = LLMClient(model=s.model) if s.model else LLMClient()
    reply: str | None = None
    last_err: LLMError | None = None
    for attempt in range(1, _LLM_MAX_ATTEMPTS + 1):
        try:
            reply = client.chat_messages(messages)
            break
        except LLMError as e:
            last_err = e
            if e.code in _LLM_RETRYABLE and attempt < _LLM_MAX_ATTEMPTS:
                _time.sleep(1.0 * (2 ** (attempt - 1)))
                continue
            break
    if reply is None:
        assert last_err is not None
        # Parent Agent：LLM 失败时任务落 failed 终态（不悬挂在 pending；
        # 用户重试会产生新消息与新任务，旧任务保留供审计）
        if task is not None:
            parent_agent.fail_task(db, task, f"llm_error: {last_err.code}")
            if unified_task is not None:
                task_orchestrator.fail_task(db, unified_task, error_code="llm_error", error_msg=last_err.code)
            db.commit()
        http = 409 if last_err.code == "llm_unconfigured" else 502
        raise biz_error(code=last_err.code, http=http, message=last_err.message) from last_err

    # 4. 持久化助手回复（payload 记录意图分类结果，便于审计与效果评估）
    assistant_msg = AgentMessage(
        id=agent_message_id(),
        session_id=session_id,
        role="assistant",
        content=reply,
        payload=_build_assistant_payload(
            {
                "intent": intent.intent,
            "intent_reason": intent.reason,
            "intent_classified": intent.classified,
            "route_action": action,
            "intent_goal": intent.goal,
            "risk_level": intent.risk_level,
            "confidence": intent.confidence,
                # 资产引用：前端据此渲染缩略图（assistant 气泡内）
                "asset_refs": asset_refs,
                # 预算审计（agent_governance）：本轮工具调用数/耗时/上下文字符数与违规记录
                "tool_budget": budget.audit_payload() if s.project_id else None,
                # C6：本轮实际暴露给模型的只读工具（阶段裁剪结果，供审计与效果评估）
                "exposed_tools": exposed_tools,
                # Parent Agent 任务审计（Phase 3）：任务 ID 与终态，task_card 由统一构造注入
                "task_id": task.id if task is not None else None,
                "task_status": task.status if task is not None else None,
            },
            unified_task=unified_task,
            db=db,
            nav_request=nav_request,
        ),
        seq=tool_event_seq + 1,
        created_at=datetime.now(),
    )
    db.add(assistant_msg)
    # 导航事实落 outbox（与消息同事务提交）
    _write_nav_workspace_event(db, session_id, s, nav_request)
    # Parent Agent：主对话分支闭环任务（GUIDE 回落/CHAT 的执行类意图由主对话完成）
    if task is not None:
        parent_agent.complete_task(db, task, str(reply)[:2000])
        if unified_task is not None:
            task_orchestrator.complete_task(db, unified_task, summary=str(reply)[:2000])
    s.updated_at = datetime.now()
    db.commit()
    db.refresh(assistant_msg)

    return {
        "user_message": AgentMessageOut.model_validate(user_msg).model_dump(mode="json"),
        "assistant_message": AgentMessageOut.model_validate(assistant_msg).model_dump(mode="json"),
    }


