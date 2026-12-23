"""对话上下文与处理器结果（媒体对话计划 MC1b）。

ChatContext 只承载一次 /chat 请求里各处理器共用的只读事实：
会话、消息正文、附件、领域判定、待确认状态。处理器不得写回 ctx 字段。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from sqlalchemy.orm import Session

from app.models.agent import AgentMessage, AgentSession
from app.services.chat.domain_router import DomainDecision


@dataclass
class HandlerResult:
    """处理器产出：一段助手回复 + 该分支的 payload 附加字段。"""

    reply: str
    payload: dict[str, Any] = field(default_factory=dict)
    # 该分支的 payload 是否经 _build_assistant_payload 统一包装。
    # 改造前只有「下一步」直达分支包装过，待确认裁决与对话内审核没有；
    # 保留这个差异是为了搬迁前后返回结构逐字段一致。
    wrap_payload: bool = False
    # 实际接管本轮的处理器名（由 dispatch 统一回填，RS0 的 turn_trace 用）。
    # 处理器自己不用填，也不该填。
    handler_name: str = ""
    # FX10a：必须等事务提交之后才能执行的动作（例如起后台线程）。
    # 处理器不提交事务（P26），在 handle() 里直接起线程会让线程读不到自己的任务，
    # 只能靠轮询可见性兜底；改为把启动器挂在这里，由 chat() 在 commit 之后调用。
    post_commit: list[Any] = field(default_factory=list)
    # RS4：处理器给 v2 仲裁/执行层附带的只读元信息（如 quickgen 任务类型）。
    meta: dict[str, Any] = field(default_factory=dict)
    # RS5：超预算慢步骤的异步声明（处理器 v2 路径产出，由 ChatTurn.commit 入队）。
    async_spec: Any = None


@dataclass
class ChatContext:
    """一次对话请求的共享上下文（只读事实）。"""

    db: Session
    session: AgentSession
    session_id: str
    content: str
    user_msg: AgentMessage
    attachments: list[dict] = field(default_factory=list)
    # 领域判定（chat.domain_router.decide_domain 的结果）
    domain_decision: DomainDecision | None = None
    # 本会话是否挂着待确认卡（短剧口径，has_pending 只看短剧卡）
    has_pending: bool = False
    # L43 前置处理器所需：请求携带的按钮动作与预期阶段（「下一步」直达）
    action: str | None = None
    expected_stage: str | None = None
    # 请求显式带的项目 id（可能覆盖会话上的项目，与 project_id 属性区分）
    request_project_id: str | None = None
    # 意图路由的快速动作判定（导航请求不走裁决与审核，坑 4）
    fast_action: str = ""
    # 本次请求的截止时间（time.monotonic() 绝对时间点，RS0 预算下沉）。
    # 处理器内的 LLM / 网络调用必须取 min(配置超时, 剩余预算)，不得裸用默认超时。
    deadline: float | None = None
    # RS5：是否走 v2 管道（处理器据此把慢步骤改为产出 AsyncSpec）
    v2: bool = False

    @property
    def domain(self) -> str:
        return self.domain_decision.domain if self.domain_decision else "drama"

    @property
    def project_id(self) -> str | None:
        return getattr(self.session, "project_id", None)
