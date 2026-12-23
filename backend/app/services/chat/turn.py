"""ChatTurn：导演台 /chat 单次请求的单一提交点（RS2）。

约定：
- chat() 所有出口只构造 ``TurnResult``，由 ``ChatTurn.commit`` 统一落库；
- ``side_tx`` 是独立小事务（如 tool_event 审计），在业务事务之前逐条提交，
  保证 LLM 失败 / 业务事务失败时审计仍保留；
- 任务创建后移：执行期按需通过 ``declare_task`` 声明任务，``commit`` 在每次
  seq 冲突重放事务内按声明重建，避免回滚后任务丢失；
- 业务事务（助手消息 + 任务终态 + 导航事件）一次提交；提交成功后再执行
  ``post_commit``（线程启动等不可回滚副作用）。
"""
from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Callable

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models.agent import AgentMessage, AgentSession
from app.services.chat.messages import append_session_message
from app.services.errors import biz_error

logger = logging.getLogger("director-lab.chat_turn")

_SEQ_REPLAY_ATTEMPTS = 3
_TERMINAL_TASK_STATUSES = ("completed", "failed", "cancelled")


@dataclass
class AsyncSpec:
    """RS5 超预算慢步骤的异步声明：由 ChatTurn.commit 在业务事务内幂等落库 Job。

    - ``create_job(db, unified_task)``：不存在则按预分配 ID 创建 Job 并 flush；
      事务因 seq 冲突重放时同一闭包可重建，不会重复入队；
    - ``payload``：合并进本轮助手消息 payload 的附加字段（如 route_action）。
    """

    kind: str = ""
    ref_id: str | None = None
    payload: dict = field(default_factory=dict)
    job_type: str = ""
    create_job: Callable[..., Any] | None = None
    live: Any = None
    # RS5：Job 入队所需上下文（session / 项目 / 业务参数 / 统一任务卡描述）
    session_id: str | None = None
    reply_to: str | None = None
    project_id: str | None = None
    job_params: dict = field(default_factory=dict)
    task_def: dict = field(default_factory=dict)
    # 挂到本轮已声明的统一 Task（如 Runtime tick 的 _task_pair）
    link_task: bool = False

    def ensure(self, db: Session, unified_task: Any = None) -> Any:
        from sqlalchemy.orm import object_session

        if self.create_job is None:
            from app.services.chat.async_steps import ensure_async_job

            job = ensure_async_job(db, self, unified_task=unified_task)
            self.live = job
            return job
        if self.live is not None and object_session(self.live) is db:
            return self.live
        job = self.create_job(db, unified_task)
        self.live = job
        return job


@dataclass(frozen=True)
class Understanding:
    """一次请求的规则理解结果（RS3a 影子输出；字段只增不删）。"""

    domain: str
    intent_key: str
    action: str | None = None
    target: dict | None = None
    reply_to: str | None = None
    control: str | None = None
    confidence: float = 0.0
    source: str = "fallback"
    missing: list[str] = field(default_factory=list)
    candidates: list[dict] = field(default_factory=list)
    fallback_to: str | None = None
    # RS3b：LLM 同一次分类与解析结果（仅走 LLM 时非空），供执行器复用
    intent: Any = None
    resolved: Any = None
    control_payload: Any = None
    requested_key: str | None = None


@dataclass
class TaskSpec:
    """声明式任务：可在事务回滚重放时按预分配 ID 幂等重建。

    - ``create(db)``：不存在则创建 AgentTask / 统一 Task 并 flush，返回二元组；
    - ``apply(db, agent_task, unified_task)``：状态流转（可选），每次重放都会重跑。
    """

    agent_task_id: str | None = None
    unified_task_id: str | None = None
    create: Callable[[Session], tuple[Any, Any]] | None = None
    apply: Callable[[Session, Any, Any], None] | None = None
    # 声明时创建的未 flush 对象（SQLite 下避免在 side_tx 前持写锁）；
    # 事务回滚后对象脱离 session，ensure 会按预分配 ID 重新创建。
    live: tuple[Any, Any] | None = None

    def ensure(self, db: Session) -> tuple[Any, Any]:
        from sqlalchemy.orm import object_session

        if self.create is None:
            return None, None
        if self.live is not None and object_session(self.live[0]) is db:
            return self.live
        pair = self.create(db)
        self.live = pair
        return pair


@dataclass
class TurnResult:
    """单轮对话的处理结果（chat() 各出口统一返回该结构给 turn.commit）。"""

    reply: str = ""
    payload: Any = field(default_factory=dict)
    task: Any = None
    async_spec: AsyncSpec | None = None
    fallback_to: str | None = None
    side_tx: list[Callable[[Session], None]] = field(default_factory=list)
    post_commit: list[Callable[[], None]] = field(default_factory=list)
    # 以下为 RS2 实现扩展字段（计划允许字段可增不可删）
    nav_request: dict | None = None
    emit_event: bool = True
    reply_to: str | None = None
    pre_write: Callable[[Any, Any], None] | None = None
    complete_summary: str | None = None
    persist: bool = True


class ChatTurn:
    """一次 /chat 请求的提交上下文：时间预算 + 任务声明 + 单一提交点。"""

    def __init__(
        self,
        db: Session,
        session: AgentSession,
        session_id: str,
        deadline: float,
        *,
        budget: float = 150.0,
        llm_timeout_cap: float = 600.0,
        content: str = "",
        attachments: list | None = None,
        trace: dict | None = None,
    ) -> None:
        self.db = db
        self.session = session
        self.session_id = session_id
        self.deadline = deadline
        self.budget = budget
        self.llm_timeout_cap = llm_timeout_cap
        self.content = content
        self.attachments = list(attachments or [])
        self.trace = trace
        self.domain_decision: Any = None
        # 按钮请求动作（/chat 的 action 字段），供 understand 规则判定使用
        self.action: str | None = None
        self._task_specs: list[TaskSpec] = []
        self._declared_task: TaskSpec | None = None

    # ------------------------------------------------------------------
    # 时间预算
    # ------------------------------------------------------------------
    def remaining_budget(self) -> float:
        return max(0.0, self.deadline - time.monotonic())

    def llm_timeout(self) -> float:
        return max(1.0, min(self.llm_timeout_cap, self.remaining_budget()))

    # ------------------------------------------------------------------
    # 任务声明（D5 建任务后移）
    # ------------------------------------------------------------------
    @property
    def declared_task(self) -> TaskSpec | None:
        return self._declared_task

    def flush_declared(self) -> None:
        """把声明任务立即写入当前事务（仅用于会自行查询任务的运行时/审批分支）。

        主对话链路在 side_tx 提交前不得调用：SQLite 写锁会阻塞独立审计事务。
        """
        self.db.flush()

    def declare_task(
        self,
        *,
        session_id: str,
        message_id: str | None,
        intent: str,
        intent_goal: str,
        risk_level: str,
        confidence: float,
        success_criteria: dict | None,
        task_type: str,
        title: str,
        project_id: str | None = None,
        apply: Callable[[Session, Any, Any], None] | None = None,
    ) -> tuple[Any, Any]:
        """声明本轮任务（当前事务内创建，不提交）。

        为避免 SQLite 下未提交写入阻塞 side_tx 独立事务，声明阶段只 db.add
        不 flush；需要查询任务的分支显式调用 flush_declared()。commit 每次
        重放都会调用同一 create 闭包按预分配 ID 重建任务。
        """
        from app.models.agent import AgentTask
        from app.models.ids import agent_task_id, task_id
        from app.models.task import Task as TaskModel
        from app.services import task_orchestrator

        at_id = agent_task_id()
        ut_id = task_id()

        def _create(db: Session, *, flush: bool) -> tuple[Any, Any]:
            at = db.get(AgentTask, at_id)
            if at is None:
                at = AgentTask(
                    id=at_id,
                    session_id=session_id,
                    message_id=message_id,
                    intent=intent,
                    intent_goal=intent_goal,
                    risk_level=risk_level,
                    confidence=confidence,
                    success_criteria=success_criteria,
                    status="pending",
                    created_at=datetime.now(),
                )
                db.add(at)
                if flush:
                    db.flush()
            ut = db.get(TaskModel, ut_id)
            if ut is None:
                ut = task_orchestrator.create_task(
                    db,
                    session_id=session_id,
                    task_type=task_type,
                    title=title,
                    agent_task_id=at.id,
                    project_id=project_id,
                    task_id_value=ut_id,
                    flush=flush,
                )
            return at, ut

        spec = TaskSpec(
            agent_task_id=at_id,
            unified_task_id=ut_id,
            create=lambda db: _create(db, flush=True),
            apply=apply,
        )
        self._task_specs.append(spec)
        self._declared_task = spec
        pair = _create(self.db, flush=False)
        spec.live = pair
        return pair

    # ------------------------------------------------------------------
    # 回滚到用户消息已提交状态
    # ------------------------------------------------------------------
    def rollback_to_user_msg(self) -> AgentSession | None:
        """丢弃本轮已 flush 的写入，仅保留独立提交的用户消息。"""
        self.db.rollback()
        self.db.expire_all()
        self._task_specs.clear()
        self._declared_task = None
        s = self.db.get(AgentSession, self.session_id)
        if s is not None:
            self.session = s
        return s

    # ------------------------------------------------------------------
    # 单一提交点
    # ------------------------------------------------------------------
    def commit(self, result: TurnResult) -> AgentMessage | None:
        """side_tx → 业务事务（seq 冲突可重放）→ post_commit。"""
        from app.core import database as db_mod
        from app.services import parent_agent, task_orchestrator
        from app.services.workspace_event import write_workspace_event

        # 1) 审计类独立小事务：逐条提交（失败即抛出，避免静默丢审计）
        for callback in list(result.side_tx or []):
            side_db = db_mod.SessionLocal()
            try:
                callback(side_db)
                side_db.commit()
            except Exception:
                side_db.rollback()
                raise
            finally:
                side_db.close()

        specs: list[TaskSpec] = list(self._task_specs)
        if isinstance(result.task, TaskSpec) and result.task not in specs:
            specs.append(result.task)

        # 2) 业务事务：seq 冲突时整段重放
        for _attempt in range(_SEQ_REPLAY_ATTEMPTS):
            try:
                db = self.db
                session = db.get(AgentSession, self.session_id)
                if session is None:
                    raise biz_error(
                        code="agent_session_not_found", http=404, message="会话不存在"
                    )
                ensured: list[tuple[TaskSpec, Any, Any]] = []
                for spec in specs:
                    at, ut = spec.ensure(db)
                    ensured.append((spec, at, ut))

                task_obj: Any = None
                unified_obj: Any = None
                if isinstance(result.task, TaskSpec):
                    for spec, at, ut in ensured:
                        if spec is result.task:
                            task_obj, unified_obj = at, ut
                            break
                elif isinstance(result.task, dict):
                    from app.models.agent import AgentTask
                    from app.models.task import Task as TaskModel

                    agent_task_id = result.task.get("agent_task_id") or result.task.get(
                        "task_id"
                    )
                    unified_task_id = result.task.get("unified_task_id")
                    if agent_task_id:
                        task_obj = db.get(AgentTask, agent_task_id)
                    if unified_task_id:
                        unified_obj = db.get(TaskModel, unified_task_id)

                for spec, at, ut in ensured:
                    if spec.apply is not None:
                        spec.apply(db, at, ut)
                if result.pre_write is not None:
                    result.pre_write(task_obj, unified_obj)

                # RS5：慢步骤异步声明 → 业务事务内幂等创建 Job（随消息一并提交）
                async_job: Any = None
                if result.async_spec is not None:
                    if not result.async_spec.reply_to:
                        result.async_spec.reply_to = result.reply_to
                    async_job = result.async_spec.ensure(db, unified_obj)

                msg: AgentMessage | None = None
                if result.persist:
                    if callable(result.payload):
                        payload = result.payload(task_obj, unified_obj)
                    else:
                        payload = dict(result.payload or {})
                    if async_job is not None:
                        # 任务卡由 ensure_async_job 写入 spec.payload（含 task_card 等）
                        payload.setdefault("job_id", async_job.id)
                        payload.setdefault("async_job_id", async_job.id)
                        payload.setdefault("async_job_type", async_job.job_type)
                    if result.async_spec is not None:
                        for _k, _v in dict(result.async_spec.payload or {}).items():
                            payload.setdefault(_k, _v)
                    if result.reply_to:
                        payload.setdefault("reply_to", result.reply_to)
                    msg = append_session_message(
                        db,
                        self.session_id,
                        role="assistant",
                        content=result.reply,
                        payload=payload,
                        session=session,
                        emit_event=result.emit_event,
                    )
                    if result.nav_request:
                        try:
                            route_name = result.nav_request.get("route_name")
                            write_workspace_event(
                                db,
                                "workspace.navigate",
                                session_id=self.session_id,
                                project_id=getattr(session, "project_id", None),
                                route_name=route_name
                                if isinstance(route_name, str)
                                else None,
                                payload={
                                    "route_action": result.nav_request.get(
                                        "route_action"
                                    )
                                    or "navigate_workspace",
                                    "route_name": route_name,
                                },
                            )
                        except Exception as exc:  # 事件写入失败不影响导航
                            logger.warning(
                                "write workspace.navigate event failed: %s", exc
                            )
                    if result.complete_summary is not None and task_obj is not None:
                        parent_agent.complete_task(
                            db, task_obj, result.complete_summary
                        )
                        if unified_obj is not None:
                            task_orchestrator.complete_task(
                                db, unified_obj, summary=result.complete_summary
                            )

                db.commit()
                if msg is not None:
                    db.refresh(msg)
                self.session = session
                # 3) post_commit：提交成功后执行，异常只记日志
                for callback in list(result.post_commit or []):
                    try:
                        callback()
                    except Exception:
                        logger.exception("chat post_commit callback failed")
                return msg
            except IntegrityError:
                self.db.rollback()
                self.db.expire_all()
                continue

        # 3 次仍冲突：把本轮任务置 failed（不得悬挂），再抛 503
        try:
            self.db.rollback()
            from app.models.agent import AgentTask
            from app.models.task import Task as TaskModel

            fail_ids = []
            fail_unified_ids = []
            if isinstance(result.task, TaskSpec):
                if result.task.agent_task_id:
                    fail_ids.append(result.task.agent_task_id)
                if result.task.unified_task_id:
                    fail_unified_ids.append(result.task.unified_task_id)
            elif isinstance(result.task, dict):
                if result.task.get("agent_task_id"):
                    fail_ids.append(result.task["agent_task_id"])
                if result.task.get("unified_task_id"):
                    fail_unified_ids.append(result.task["unified_task_id"])
            for spec in specs:
                if spec.agent_task_id:
                    fail_ids.append(spec.agent_task_id)
                if spec.unified_task_id:
                    fail_unified_ids.append(spec.unified_task_id)
            message = "消息序号冲突，本轮回复未能落库，请重试"
            for tid in dict.fromkeys(fail_ids):
                row = self.db.get(AgentTask, tid)
                if row is not None and row.status not in _TERMINAL_TASK_STATUSES:
                    parent_agent.fail_task(self.db, row, message[:2000])
            for uid in dict.fromkeys(fail_unified_ids):
                row = self.db.get(TaskModel, uid)
                if row is not None and row.status not in _TERMINAL_TASK_STATUSES:
                    task_orchestrator.fail_task(
                        self.db,
                        row,
                        error_code="seq_conflict",
                        error_msg=message[:2000],
                    )
            self.db.commit()
        except Exception:
            self.db.rollback()
            logger.warning("mark task failed after seq conflict failed", exc_info=True)
        raise biz_error(code="seq_conflict", http=503, message="消息序号冲突，请重试")


__all__ = ["AsyncSpec", "ChatTurn", "TaskSpec", "TurnResult", "Understanding"]
