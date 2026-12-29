"""待确认事项管理器（Pending Confirmation Manager）+ 确认答复解析器。

核心原则：
1. 确认事项必须持久化，页面刷新 / Agent 重启 / 会话恢复后可重新读取；
2. 用户简短答复优先按当前待确认事项解释；
3. 用户拒绝后不重复询问同一问题，也不继续执行依赖审核通过的任务；
4. 审核结论绑定明确对象与版本（通过第 3 版不等于通过第 4 版）；
5. 不确定时只澄清，绝不默认通过；
6. 幂等：重复提交同一答复不重复改业务状态、不重复建修改任务；
7. 业务状态由确定性代码裁决，LLM 只负责措辞。

与 approvals.py 分工：approvals 管 kind=tool_approval 的工具审批门禁，
本模块管 kind=artifact_review 的业务对象人工审核，共用 agent_confirmation 表。
"""
from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import AgentConfirmation, Project, ScriptVersion
from app.models.ids import agent_confirmation_id

KIND_TOOL_APPROVAL = "tool_approval"
KIND_ARTIFACT_REVIEW = "artifact_review"

STATUS_PENDING = "pending"
STATUS_APPROVED = "approved"
STATUS_REJECTED = "rejected"
STATUS_REVISION_REQUESTED = "revision_requested"
STATUS_DEFERRED = "deferred"
STATUS_EXPIRED = "expired"
STATUS_CANCELLED = "cancelled"

VALID_STATUSES = (
    STATUS_PENDING,
    STATUS_APPROVED,
    STATUS_REJECTED,
    STATUS_REVISION_REQUESTED,
    STATUS_DEFERRED,
    STATUS_EXPIRED,
    STATUS_CANCELLED,
)

# 阻断依赖审核通过的后续任务的状态
BLOCKING_STATUSES = (STATUS_REJECTED, STATUS_REVISION_REQUESTED)

# 答复类型 -> 业务状态（确定性映射，禁止 LLM 自行决定）
RESOLUTION_STATUS = {
    "approve": STATUS_APPROVED,
    "reject": STATUS_REJECTED,
    "revise": STATUS_REVISION_REQUESTED,
    "defer": STATUS_DEFERRED,
}
ALLOWED_RESPONSES = ["approve", "reject", "revise", "defer"]
# 待确认事项有效期：超过后惰性过期（读取时判定），避免遗忘的 pending 长期阻塞视频工作流
PENDING_TTL = timedelta(hours=24)

TARGET_SCRIPT = "script"
TYPE_SCRIPT_REVIEW = "script_review"
_SCRIPT_REVIEW_KEY = "script_review"

# 领域标签（前端卡片标题用，MC2 / D3）
_DOMAIN_LABELS = {
    'drama': '📝 短剧',
    'music': '🎵 音乐',
    'mv': '🎬 MV',
    'talking': '🗣️ 数字人口播',
    'sing': '🎤 数字人唱歌',
    'voice': '🎙️ 音色配置',
    'general': '💬 对话',
}

# 扩展动作（MC2）：在 approve / reject / revise / defer 之外支持
# - regenerate：要求重做（落 revision_requested，与 revise 同状态）
# - cancel：取消该确认事项（终态 cancelled）
# - overwrite：确认覆盖已有产物（落 approved，语义是「覆盖」）
EXTENDED_RESOLUTION_STATUS = {
    **RESOLUTION_STATUS,
    'regenerate': STATUS_REVISION_REQUESTED,
    'cancel': STATUS_CANCELLED,
    'overwrite': STATUS_APPROVED,
}
EXTENDED_ALLOWED_RESPONSES = [
    'approve',
    'reject',
    'revise',
    'defer',
    'regenerate',
    'cancel',
    'overwrite',
]


def domain_of(
    confirmation: AgentConfirmation | None = None,
    target_type: str | None = None,
) -> str:
    '''确认事项所属领域：music_* / mv_* 前缀推断，其余一律视为短剧。

    与 chat.domain_router.domain_of_target_type 使用同一份规则；这里延迟导入，
    避免 review_confirmation（被 agent.py 顶层导入）与 chat 包形成导入环。
    '''
    from app.services.chat.domain_router import domain_of_target_type

    tt = target_type if target_type is not None else getattr(confirmation, 'target_type', None)
    return domain_of_target_type(tt)

# 判定顺序：暂缓 -> 否定（含修改要求）-> 单独修改诉求 -> 肯定 -> 不确定
# 『不可以』内含『可以』，必须先判否定，否则会被误判为通过。
_DEFER_RE = re.compile(r"再看看|先等等|暂时不|等一下|稍后再|待定|再议|先放着|回头再|等等再说")
_NEG_RE = re.compile(
    r"不可以|不行|不合适|不通过|不同意|不满意|不好|不对|不准确|有误|错误|不符合|不够|不太行|不能通过"
)
_REVISE_RE = re.compile(
    r"修改|改一下|改改|调整|再改|重写|重新写|重来|重新生成|补充|增加|删掉|去掉|换个|换一|"
    r"太长|太短|加强|强化|弱化|突出|淡化|优化"
)
# 『取消当前这条』不属于通过/否定/修改/暂缓，单独识别。
# 待确认裁决的领域判定与音乐处理器共用这一份词表，避免两处漂移。
CANCEL_RE = re.compile(r"取消|算了|不做了|先不做|不要了|不用了")
_APPROVE_RE = re.compile(
    r"^(可以|可以了|行|好的|好|没问题|确认|确认保存|同意|通过|保存|ok|okay|就这样|就这个|按这个来)",
    re.IGNORECASE,
)
_LEAD_NOISE_RE = re.compile(r"^[\s,，.。!！?？、:：;；~]+")
_SELF_NOISE_RE = re.compile(r"^(这个|这份|这版|剧本|但是|但|不过|就是|我觉得|感觉|有点|还是)+")


def _extract_revision_request(text: str) -> str | None:
    """从否定语句中提取具体修改要求（用户已给要求就不再追问改什么）。"""
    cleaned = _NEG_RE.sub("", text or "")
    cleaned = _LEAD_NOISE_RE.sub("", cleaned)
    cleaned = _SELF_NOISE_RE.sub("", cleaned)
    cleaned = cleaned.strip(" \t\r\n,，.。!！?？~")
    return cleaned if len(cleaned) >= 4 else None


def parse_confirmation_response(text: str) -> dict:
    """把用户消息解析为对当前待确认事项的答复。

    返回 resolution=approve/reject/revise/defer/unclear，只做语义归类，
    是否真正关联某条待确认事项由调用方决定。
    """
    raw = (text or "").strip()
    if not raw:
        return {"resolution": "unclear", "revision_request": None, "reason": "empty"}

    if _DEFER_RE.search(raw):
        return {"resolution": "defer", "revision_request": None, "reason": "defer_keyword"}

    neg = _NEG_RE.search(raw)
    revise_hit = _REVISE_RE.search(raw)
    if neg:
        return {
            "resolution": "reject",
            "revision_request": _extract_revision_request(raw),
            "reason": "negation_keyword",
        }

    approve_hit = _APPROVE_RE.search(raw)
    if approve_hit and revise_hit:
        return {
            "resolution": "unclear",
            "revision_request": None,
            "reason": "approve_and_revise_conflict",
        }

    if revise_hit:
        return {"resolution": "revise", "revision_request": raw, "reason": "revision_keyword"}

    if approve_hit:
        tail = raw[approve_hit.end():].strip(" \t\r\n,，.。!！?？~")
        if len(tail) > 8:
            return {
                "resolution": "unclear",
                "revision_request": None,
                "reason": "approve_with_long_tail",
            }
        return {"resolution": "approve", "revision_request": None, "reason": "approve_prefix"}

    return {"resolution": "unclear", "revision_request": None, "reason": "no_keyword"}


def _now() -> datetime:
    return datetime.now()


def build_idempotency_key(
    *,
    session_id: str,
    project_id: str | None,
    target_type: str,
    target_version: int | None,
    round_no: int = 1,
    confirmation_type: str = TYPE_SCRIPT_REVIEW,
) -> str:
    """同一会话 + 项目 + 对象 + 版本 + 轮次 + 类型 = 同一确认事项。"""
    payload = json.dumps(
        {
            "session": session_id,
            "project": project_id or "",
            "target_type": target_type,
            "target_version": target_version,
            "round": round_no,
            "type": confirmation_type,
        },
        sort_keys=True,
        ensure_ascii=False,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:32]


def latest_script_version(db: Session, project_id: str) -> ScriptVersion | None:
    return (
        db.query(ScriptVersion)
        .filter(ScriptVersion.project_id == project_id)
        .order_by(ScriptVersion.version.desc())
        .first()
    )


def script_review_state(project: Project | None) -> dict:
    """读取项目中持久化的剧本审核状态（无记录时返回空 dict）。"""
    if project is None:
        return {}
    settings = project.settings or {}
    state = settings.get(_SCRIPT_REVIEW_KEY) or {}
    return dict(state) if isinstance(state, dict) else {}


def is_downstream_blocked(state: dict) -> bool:
    """剧本被拒 / 待修改时阻断依赖审核通过的后续制作任务。"""
    return (state or {}).get("status") in BLOCKING_STATUSES


def _write_script_state(
    db: Session,
    project: Project,
    *,
    status: str,
    version: int | None,
) -> dict:
    """把审核结论写回业务数据（Project.settings.script_review），不只留在聊天里。"""
    current = script_review_state(project)
    approved_version = current.get("approved_version")
    if status == STATUS_APPROVED:
        approved_version = version
    new_state = dict(current)
    new_state.update(
        {
            "status": status,
            "review_status": status,
            "reviewed_version": version,
            "updated_at": _now().isoformat(timespec="seconds"),
        }
    )
    if approved_version is not None:
        new_state["approved_version"] = approved_version
    settings = dict(project.settings or {})
    settings[_SCRIPT_REVIEW_KEY] = new_state
    project.settings = settings  # 重新赋值，保证 JSON 字段变更被检测到
    db.add(project)
    return new_state


def _pending_ttl_hours() -> float:
    """挂起事项有效期（小时）：读 agent_pending_ttl_hours，默认 24（RS1）。"""
    try:
        from app.core.config import get_settings

        value = getattr(get_settings(), "agent_pending_ttl_hours", 24.0)
        hours = float(value)
    except (TypeError, ValueError, ImportError):
        return 24.0
    return hours if hours > 0 else 24.0


def expire_stale_pending(db: Session, session_id: str, *, commit: bool = True) -> int:
    """惰性过期：把超过有效期的 pending 确认置为 expired 并落审计消息。
    - 只在读取入口调用（get_pending / list_pending_all），不引入定时任务
    - 过期不改业务审核结论（未通过仍是未通过），只解除对会话的阻塞
    - commit=False 时只 flush，供 PendingRegistry 在匹配阶段只读枚举
    """
    ttl_hours = _pending_ttl_hours()
    deadline = _now() - timedelta(hours=ttl_hours)
    candidates = list(
        db.scalars(
            select(AgentConfirmation).where(
                AgentConfirmation.kind == KIND_ARTIFACT_REVIEW,
                AgentConfirmation.session_id == session_id,
                AgentConfirmation.status == STATUS_PENDING,
                AgentConfirmation.created_at < deadline,
            )
        ).all()
    )
    # P14：音乐 / MV 卡不参与 24 小时过期，是否失效以任务实际状态为准（MC4/MC5 接入）
    stale = [c for c in candidates if domain_of(c) == 'drama']
    if not stale:
        return 0
    from app.services.chat.messages import append_session_message

    for confirmation in stale:
        confirmation.status = STATUS_EXPIRED
        confirmation.resolved_at = _now()
        confirmation.resolution = {
            'resolution': 'expire',
            'matched_by': 'ttl',
            'note': f'pending confirmation expired after {ttl_hours:g}h',
        }
        append_session_message(
            db,
            session_id,
            role='approval',
            content='',
            payload={
                'confirmation_id': confirmation.id,
                'kind': confirmation.kind,
                'confirmation_type': confirmation.confirmation_type,
                'target_type': confirmation.target_type,
                'target_id': confirmation.target_id,
                'target_version': confirmation.target_version,
                'action': STATUS_EXPIRED,
                'resolution': 'expire',
                'comment': None,
                'user_response': None,
            },
            emit_event=True,
        )
    if commit:
        db.commit()
    else:
        db.flush()
    return len(stale)


def get_pending(
    db: Session, session_id: str, domain: str | None = None, *, commit: bool = True
) -> AgentConfirmation | None:
    '''当前会话最新的有效待确认事项（domain 指定时只看该领域）。

    - domain=None 保持旧行为（不限领域）；
    - 短剧链路固定传 'drama'（P12），音乐 / MV 卡挂起时不再影响短剧链路。
    '''
    expire_stale_pending(db, session_id, commit=commit)
    rows = db.scalars(
        select(AgentConfirmation)
        .where(
            AgentConfirmation.kind == KIND_ARTIFACT_REVIEW,
            AgentConfirmation.session_id == session_id,
            AgentConfirmation.status == STATUS_PENDING,
        )
        .order_by(AgentConfirmation.created_at.desc())
    ).all()
    for item in rows:
        if domain is None or domain_of(item) == domain:
            return item
    return None


def list_pending_all(
    db: Session, session_id: str, domain: str | None = None, *, commit: bool = True
) -> list[AgentConfirmation]:
    '''会话内全部待确认事项（用于多对象歧义判定；可按领域过滤）。'''
    expire_stale_pending(db, session_id, commit=commit)
    rows = list(
        db.scalars(
            select(AgentConfirmation)
            .where(
                AgentConfirmation.kind == KIND_ARTIFACT_REVIEW,
                AgentConfirmation.session_id == session_id,
                AgentConfirmation.status == STATUS_PENDING,
            )
            .order_by(AgentConfirmation.created_at.asc())
        ).all()
    )
    if domain is None:
        return rows
    return [c for c in rows if domain_of(c) == domain]


def latest_review(
    db: Session, session_id: str, domain: str | None = None
) -> AgentConfirmation | None:
    '''会话内最近一条确认事项（含已裁决），用于修改后按版本递增重新提交。'''
    rows = db.scalars(
        select(AgentConfirmation)
        .where(
            AgentConfirmation.kind == KIND_ARTIFACT_REVIEW,
            AgentConfirmation.session_id == session_id,
        )
        .order_by(AgentConfirmation.created_at.desc())
    ).all()
    for item in rows:
        if domain is None or domain_of(item) == domain:
            return item
    return None


def list_reviews(db: Session, session_id: str, limit: int = 20) -> list[AgentConfirmation]:
    """会话内确认事项历史（新的在前），供前端确认卡片渲染。"""
    return list(
        db.scalars(
            select(AgentConfirmation)
            .where(
                AgentConfirmation.kind == KIND_ARTIFACT_REVIEW,
                AgentConfirmation.session_id == session_id,
            )
            .order_by(AgentConfirmation.created_at.desc())
            .limit(limit)
        ).all()
    )


def create_script_review(
    db: Session,
    *,
    session_id: str,
    project_id: str,
    question: str,
    target_version: int | None = None,
    round_no: int = 1,
) -> AgentConfirmation:
    """创建剧本审核确认事项（幂等）：同版本同轮次已有 pending 时直接复用。"""
    version = target_version
    if version is None:
        sv = latest_script_version(db, project_id)
        version = sv.version if sv is not None else 0
    key = build_idempotency_key(
        session_id=session_id,
        project_id=project_id,
        target_type=TARGET_SCRIPT,
        target_version=version,
        round_no=round_no,
    )
    existing = db.scalars(
        select(AgentConfirmation).where(
            AgentConfirmation.idempotency_key == key,
            AgentConfirmation.status == STATUS_PENDING,
        )
    ).first()
    if existing is not None:
        return existing

    confirmation = AgentConfirmation(
        id=agent_confirmation_id(),
        kind=KIND_ARTIFACT_REVIEW,
        task_id=None,
        tool_name="",
        args=None,
        status=STATUS_PENDING,
        comment=None,
        created_at=_now(),
        session_id=session_id,
        project_id=project_id,
        target_type=TARGET_SCRIPT,
        target_id=project_id,
        target_version=version,
        round=round_no,
        confirmation_type=TYPE_SCRIPT_REVIEW,
        question=question,
        allowed_responses=ALLOWED_RESPONSES,
        idempotency_key=key,
    )
    db.add(confirmation)

    project = db.get(Project, project_id)
    if project is not None:
        _write_script_state(db, project, status=STATUS_PENDING, version=version)
    db.commit()
    db.refresh(confirmation)
    return confirmation


def resolve(
    db: Session,
    confirmation: AgentConfirmation,
    *,
    resolution: str,
    user_response: str | None = None,
    comment: str | None = None,
    matched_by: str = "rule",
) -> AgentConfirmation:
    '''裁决确认事项：更新状态 + 写业务状态 + 落审计消息（幂等）。

    P26：本函数不再自行提交事务，提交由调用方负责；审计消息统一走
    append_session_message 取号并发 session.message.created，保证按钮路径
    与文字路径产生一致的可见结果。
    '''
    if confirmation.status != STATUS_PENDING:
        return confirmation

    new_status = EXTENDED_RESOLUTION_STATUS.get(resolution)
    if new_status is None:
        # 不确定：保持 pending，只记录原始答复，交由调用方澄清
        confirmation.user_response = user_response
        db.flush()
        return confirmation

    confirmation.status = new_status
    confirmation.user_response = user_response
    if comment:
        confirmation.comment = comment
    confirmation.resolution = {
        "resolution": resolution,
        "matched_by": matched_by,
        "note": comment or "",
    }
    confirmation.resolved_at = _now()

    session_id = confirmation.session_id
    if confirmation.target_type == TARGET_SCRIPT and confirmation.project_id:
        project = db.get(Project, confirmation.project_id)
        if project is not None:
            _write_script_state(
                db,
                project,
                status=new_status,
                version=confirmation.target_version,
            )

    if session_id:
        from app.services.chat.messages import append_session_message

        append_session_message(
            db,
            session_id,
            role='approval',
            content='',
            payload={
                'confirmation_id': confirmation.id,
                'kind': confirmation.kind,
                'confirmation_type': confirmation.confirmation_type,
                'target_type': confirmation.target_type,
                'target_id': confirmation.target_id,
                'target_version': confirmation.target_version,
                'domain': domain_of(confirmation),
                'action': new_status,
                'resolution': resolution,
                'comment': comment,
                'user_response': user_response,
            },
            emit_event=True,
        )
    db.flush()
    return confirmation


def record_script_approval(db: Session, *, project_id: str, version: int) -> None:
    """上游已保存剧本（如视频工作流）后登记审核通过，绑定明确版本。"""
    project = db.get(Project, project_id)
    if project is None:
        return None
    _write_script_state(db, project, status=STATUS_APPROVED, version=version)
    db.commit()
    return None


def build_pending_hint(
    db: Session, session_id: str, domain: str | None = None
) -> str | None:
    '''生成注入 LLM 的待确认事项提示（优先于普通意图识别参与上下文解析）。

    domain 指定时只看该领域（短剧链路传 'drama'，P12）。
    '''
    from app.services.chat.pending import pending_registry

    items = pending_registry.list(db, session_id, domain=domain, commit=True)
    if not items:
        return None
    parts = [
        "【当前待确认事项】存在等待用户确认或处理的挂起事项，用户的简短回答"
        "（可以 / 不可以 / 通过 / 退回 / 再改改 / 再看看 / 取消）应理解为对这些事项的答复。"
    ]
    for item in items:
        line = "- 挂起对象：" + (item.label or item.kind)
        if item.question:
            line += "；待确认问题：" + item.question
        if not item.answerable:
            line += "（进行中，本条消息不能当答复，仅可取消）"
        parts.append(line)
    if len(items) > 1:
        parts.append(
            "- 注意：当前共有 " + str(len(items)) + " 个挂起事项，"
            "若用户没有明确指认，必须请用户澄清针对哪一个，不要擅自选择。"
        )
    return "\n".join(parts)


def to_card(confirmation: AgentConfirmation) -> dict:
    """前端确认卡片结构：按版本展示，不混用不同版本的审核状态。"""
    args = confirmation.args or {}
    # 参数类卡片（口播/唱歌）把结构化参数透传给前端做 key-value 展示；
    # 其余卡片（含修订稿正文）不透传，避免把大字段塞进卡片。
    params = args.get("params") if isinstance(args, dict) else None
    return {
        "confirmation_id": confirmation.id,
        "kind": confirmation.kind,
        "confirmation_type": confirmation.confirmation_type,
        "target_type": confirmation.target_type,
        "target_id": confirmation.target_id,
        "target_version": confirmation.target_version,
        "round": confirmation.round,
        "status": confirmation.status,
        "question": confirmation.question,
        "params": params if isinstance(params, dict) else None,
        "allowed_responses": confirmation.allowed_responses or ALLOWED_RESPONSES,
        "user_response": confirmation.user_response,
        "comment": confirmation.comment,
        "resolution": confirmation.resolution,
        "created_at": confirmation.created_at.isoformat() if confirmation.created_at else None,
        "resolved_at": confirmation.resolved_at.isoformat() if confirmation.resolved_at else None,
        # 领域标签（MC2）：卡片标题显示「🎵 音乐」「🎬 MV」「📝 短剧」
        "domain": domain_of(confirmation),
        "domain_label": _DOMAIN_LABELS.get(domain_of(confirmation), '📝 短剧'),
    }
