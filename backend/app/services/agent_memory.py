"""Agent 记忆服务：跨会话持久化记忆的写入、检索与上下文注入。

设计约束（AGENTS.md P0）：
- 记忆只作上下文补充，不得覆盖用户当前明确指令（注入提示词中显式声明）
- 记忆必须可追溯：source（user/agent）+ source_ref（message_id/task_id）
- 记忆有生命周期：superseded 保留记录不物理删除，superseded_by 指向新记忆；
  deleted（软删除）不再注入但保留行；candidate（候选经验，F5 写入）确认前不注入
- 注入条数与字符数有上限，防止记忆膨胀挤占对话窗口
- 记忆写入为确定性代码执行，LLM 只负责提炼内容，不直接操作数据库

Phase F F4（检索与生命周期）：
- 过滤：status=active 且（expires_at 为空或晚于当前时间）；作用域隔离沿用既有规则
- 排序：source=user 优先 → 与当前上下文相关（scope_entity 命中聚焦实体，或内容包含
  当前项目实体名/别名）→ 最近使用（last_used_at / use_count）→ 最新创建
- 相关性只用确定性字符串匹配，不引入 embedding；不使用 SQLite FTS5（默认不启用，
  当前数据量下 LIKE 字符串匹配足够，结论记录在 docs/DECISIONS.md）
- 被注入的记忆批量更新 last_used_at / use_count（不逐条提交）
- 写入时拒绝疑似密钥/令牌内容（明确报错，不静默删改）
"""
from __future__ import annotations

from datetime import datetime

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models import AgentMemory, ids
from app.services.redaction import find_sensitive_content, redact_text

# 注入上下文的记忆条数与总字符数上限（防膨胀）
MEMORY_INJECT_LIMIT = 20
_MEMORY_INJECT_MAX_CHARS = 3000
# 单条记忆正文上限（写入时截断保护）
_MEMORY_CONTENT_MAX_CHARS = 500

_MEMORY_TYPE_LABELS = {
    "project": "项目记忆",
    "preference": "用户偏好",
    "experience": "经验规则",
}

# 合法状态：active（生效）/ superseded（被替代）/ deleted（软删除）/ candidate（候选）
MEMORY_STATUSES = ("active", "superseded", "deleted", "candidate")


def add_memory(
    db: Session,
    *,
    content: str,
    memory_type: str = "project",
    project_id: str | None = None,
    source: str = "agent",
    source_ref: dict | None = None,
    status: str = "active",
    expires_at: datetime | None = None,
    scope_entity: str | None = None,
) -> AgentMemory:
    """写入一条记忆（调用方负责 commit）。
    - content 超长截断保护
    - memory_type 白名单校验，非法值抛 ValueError
    - 疑似密钥/令牌内容直接拒绝（ValueError，不静默删改）
    - status 仅允许 active / candidate（写入新记忆时不能直接写 deleted / superseded）
    """
    if memory_type not in _MEMORY_TYPE_LABELS:
        raise ValueError(f"非法记忆类型：{memory_type}")
    if status not in ("active", "candidate"):
        raise ValueError(f"非法记忆状态：{status}")
    if not content or not content.strip():
        raise ValueError("记忆内容不能为空")
    cleaned = content.strip()
    hits = find_sensitive_content(cleaned)
    if hits:
        raise ValueError(
            f"记忆内容疑似包含敏感信息（{', '.join(hits)}），已拒绝写入；请删除密钥/令牌后再保存"
        )
    mem = AgentMemory(
        id=ids.agent_memory_id(),
        memory_type=memory_type,
        project_id=project_id,
        content=cleaned[:_MEMORY_CONTENT_MAX_CHARS],
        source=source if source in ("user", "agent") else "agent",
        source_ref=source_ref,
        status=status,
        expires_at=expires_at,
        scope_entity=scope_entity,
        use_count=0,
    )
    db.add(mem)
    db.flush()
    return mem


def _scope_conds(project_id: str | None) -> list:
    """作用域隔离条件（既有规则，不退化）：
    - project_id 非空：项目记忆 + 全局偏好（project_id IS NULL）
    - project_id 为空（Global 会话）：只读全局记忆，不得泄漏任何项目记忆
    """
    if project_id is not None:
        return [
            (AgentMemory.project_id == project_id) | (AgentMemory.project_id.is_(None))
        ]
    return [AgentMemory.project_id.is_(None)]


def _not_expired_cond(now: datetime | None = None) -> list:
    ref = now or datetime.now()
    return [(AgentMemory.expires_at.is_(None)) | (AgentMemory.expires_at > ref)]


def list_memories(
    db: Session,
    *,
    project_id: str | None = None,
    memory_type: str | None = None,
    include_superseded: bool = False,
    limit: int = 50,
    status: str | None = None,
    include_deleted: bool = False,
    include_expired: bool = False,
    scope_entity: str | None = None,
    entity_names: list[str] | tuple[str, ...] | None = None,
    touch: bool = False,
    now: datetime | None = None,
) -> list[AgentMemory]:
    """查询记忆列表（默认仅 active 且未过期）。

    - status 显式指定时按该状态过滤（管理接口用；deleted 需 include_deleted=True）
    - 排序：source=user 优先 → 相关（scope_entity 命中 / 内容含实体名）→ 最近使用 → 最新创建
    - touch=True 时对返回的记忆批量更新 last_used_at / use_count（不 commit）
    """
    ref = now or datetime.now()
    q = select(AgentMemory)
    conds: list = []
    if status is not None:
        if status not in MEMORY_STATUSES:
            raise ValueError(f"非法记忆状态：{status}")
        if status == "deleted" and not include_deleted:
            # 显式查 deleted 时默认仍可过滤：只有 include_deleted=True 才返回软删除行
            return []
        conds.append(AgentMemory.status == status)
    elif include_superseded:
        if include_deleted:
            pass  # 全量（管理/审计）
        else:
            conds.append(AgentMemory.status != "deleted")
    else:
        conds.append(AgentMemory.status == "active")
    if status is None and not include_expired and not include_superseded:
        conds.extend(_not_expired_cond(ref))
    if project_id is not None:
        conds.extend(_scope_conds(project_id))
    else:
        conds.extend(_scope_conds(None))
    if memory_type is not None:
        conds.append(AgentMemory.memory_type == memory_type)
    if conds:
        q = q.where(*conds)
    rows = list(db.scalars(q).unique().all())
    if not rows:
        return []

    names = [n for n in (entity_names or []) if n and str(n).strip()]

    def _relevance(m: AgentMemory) -> int:
        if scope_entity and m.scope_entity and m.scope_entity == scope_entity:
            return 2
        if names and m.content and any(n in m.content for n in names):
            return 1
        return 0

    def _used_key(m: AgentMemory) -> tuple:
        ts = m.last_used_at.timestamp() if m.last_used_at else 0.0
        return (ts, int(m.use_count or 0))

    # 排序说明：last_used_at 较大者优先；use_count 较大者次之；created_at 较大者第三；
    # id 升序作确定性兜底。
    rows.sort(
        key=lambda m: (
            m.source != "user",
            -_relevance(m),
            -_used_key(m)[0],
            -_used_key(m)[1],
            -(m.created_at.timestamp() if m.created_at else 0.0),
            m.id,
        )
    )
    picked = rows[: max(0, int(limit))]
    if touch and picked:
        for m in picked:
            m.last_used_at = ref
            m.use_count = int(m.use_count or 0) + 1
        # 批量更新单条 SQL（不逐条 commit；调用方决定提交时机）
        db.execute(
            AgentMemory.__table__.update()
            .where(AgentMemory.__table__.c.id.in_([m.id for m in picked]))
            .values(last_used_at=ref, use_count=AgentMemory.__table__.c.use_count + 1)
        )
    return picked


def supersede_memory(db: Session, memory_id: str, *, new_content: str | None = None) -> AgentMemory | None:
    """替代一条记忆：旧记忆置 superseded，new_content 提供时写入新记忆并回填 superseded_by。
    返回新记忆（无 new_content 时返回 None）。目标不存在或已非 active 时抛 ValueError。"""
    old = db.get(AgentMemory, memory_id)
    if old is None:
        raise ValueError(f"记忆不存在：{memory_id}")
    if old.status != "active":
        raise ValueError(f"记忆已非 active，不可替代：{memory_id}")
    old.status = "superseded"
    if new_content and new_content.strip():
        new_mem = add_memory(
            db,
            content=new_content,
            memory_type=old.memory_type,
            project_id=old.project_id,
            source="user" if old.source == "user" else "agent",
            source_ref={"supersedes": memory_id},
            scope_entity=old.scope_entity,
        )
        old.superseded_by = new_mem.id
        db.flush()
        return new_mem
    db.flush()
    return None


def soft_delete_memory(db: Session, memory_id: str) -> AgentMemory:
    """软删除一条记忆：status=deleted（保留行），不再参与注入。已删除抛 ValueError。"""
    mem = db.get(AgentMemory, memory_id)
    if mem is None:
        raise ValueError(f"记忆不存在：{memory_id}")
    if mem.status == "deleted":
        raise ValueError(f"记忆已删除：{memory_id}")
    mem.status = "deleted"
    db.flush()
    return mem


def confirm_memory(db: Session, memory_id: str) -> AgentMemory:
    """确认候选记忆：candidate → active（F5 候选经验生效入口）。非 candidate 抛 ValueError。"""
    mem = db.get(AgentMemory, memory_id)
    if mem is None:
        raise ValueError(f"记忆不存在：{memory_id}")
    if mem.status != "candidate":
        raise ValueError(f"记忆不是候选状态，不可确认：{memory_id}")
    mem.status = "active"
    db.flush()
    return mem


def update_memory(
    db: Session,
    memory_id: str,
    *,
    content: str | None = None,
    expires_at: datetime | None = None,
    clear_expires_at: bool = False,
) -> tuple[AgentMemory, bool]:
    """管理接口 PATCH：修改内容 = supersede 旧记忆（走 supersede_memory）；
    修改过期时间直接更新 expires_at。返回 (当前生效记忆, 是否发生了替代)。"""
    mem = db.get(AgentMemory, memory_id)
    if mem is None:
        raise ValueError(f"记忆不存在：{memory_id}")
    if mem.status == "deleted":
        raise ValueError(f"记忆已删除，不可修改：{memory_id}")
    replaced = False
    if clear_expires_at:
        mem.expires_at = None
    elif expires_at is not None:
        mem.expires_at = expires_at
    result = mem
    if content is not None and content.strip() and content.strip() != (mem.content or "").strip():
        if mem.status == "candidate":
            # 候选记忆改内容：直接更新正文（尚未生效，不需要留存替代链）
            cleaned = content.strip()
            hits = find_sensitive_content(cleaned)
            if hits:
                raise ValueError(
                    f"记忆内容疑似包含敏感信息（{', '.join(hits)}），已拒绝写入；请删除密钥/令牌后再保存"
                )
            mem.content = cleaned[:_MEMORY_CONTENT_MAX_CHARS]
        else:
            new_mem = supersede_memory(db, memory_id, new_content=content)
            if new_mem is not None:
                result = new_mem
                replaced = True
    db.flush()
    return result, replaced


def collect_context_entities(
    db: Session,
    project_id: str | None,
    scope_entity: str | None = None,
) -> list[str]:
    """收集当前上下文相关实体名（用于内容相关性匹配，确定性字符串匹配）：
    1. scope_entity 对应的实体规范名（若存在）
    2. 当前项目下角色/场景/道具的规范名与别名
    """
    names: list[str] = []
    seen: set[str] = set()

    def _add(value: object) -> None:
        if not value:
            return
        text = str(value).strip()
        if text and text not in seen:
            seen.add(text)
            names.append(text)

    if scope_entity:
        try:
            from app.models import Character, Prop, Scene

            row = None
            id_map = (
                ("chr_", Character),
                ("scn_", Scene),
                ("prp_", Prop),
            )
            for prefix, model in id_map:
                if scope_entity.startswith(prefix):
                    row = db.get(model, scope_entity)
                    break
            if row is not None:
                # 角色有 name/aliases；场景与道具有 title/name，无 aliases 列
                names_present = False
                for attr in ("name", "title"):
                    val = getattr(row, attr, None)
                    if val:
                        names_present = True
                        _add(val)
                if not names_present:
                    _add(scope_entity)
                for alias in (getattr(row, "aliases", None) or []):
                    _add(alias)
        except Exception:
            pass
    if project_id:
        try:
            from sqlalchemy import select as _select

            from app.models import Character, Prop, Scene

            for model in (Character, Scene, Prop):
                rows = db.scalars(
                    _select(model).where(model.project_id == project_id)
                ).all()
                for row in rows:
                    for attr in ("name", "title"):
                        val = getattr(row, attr, None)
                        if val:
                            _add(val)
                    for alias in (getattr(row, "aliases", None) or []):
                        _add(alias)
        except Exception:
            pass
    return names


def build_memory_context(
    db: Session,
    project_id: str | None,
    *,
    scope_entity: str | None = None,
    entity_names: list[str] | tuple[str, ...] | None = None,
    touch: bool = True,
) -> str | None:
    """构建注入对话系统提示词的记忆文本（无可用记忆时返回 None）。
    - 项目记忆按 project_id 过滤；全局偏好（project_id 为空）始终注入
    - 过滤过期 / 软删除 / 候选记忆
    - 排序：用户明确保存优先 → 上下文相关 → 最近使用 → 最新创建
    - 条数与字符数双重上限，超出截断
    - 显式声明：记忆仅供参考，与用户当前指令冲突时以用户指令为准
    - 被注入的记忆批量更新 last_used_at / use_count（调用方负责 commit）
    """
    names = list(entity_names) if entity_names else collect_context_entities(
        db, project_id, scope_entity
    )
    memories = list_memories(
        db,
        project_id=project_id,
        limit=MEMORY_INJECT_LIMIT,
        scope_entity=scope_entity,
        entity_names=names,
        touch=False,
    )
    if not memories:
        return None
    lines: list[str] = []
    used: list[AgentMemory] = []
    total = 0
    for m in memories:
        label = _MEMORY_TYPE_LABELS.get(m.memory_type, m.memory_type)
        line = f"- [{label}] {redact_text(m.content)}"
        if total + len(line) > _MEMORY_INJECT_MAX_CHARS:
            break
        lines.append(line)
        used.append(m)
        total += len(line)
    if not lines:
        return None
    if touch:
        ref = datetime.now()
        for m in used:
            m.last_used_at = ref
            m.use_count = int(m.use_count or 0) + 1
        db.execute(
            AgentMemory.__table__.update()
            .where(AgentMemory.__table__.c.id.in_([m.id for m in used]))
            .values(last_used_at=ref, use_count=AgentMemory.__table__.c.use_count + 1)
        )
    return (
        "以下是长期记忆（项目规范/用户偏好/历史经验，仅供参考；"
        "如与用户当前指令冲突，以用户当前指令为准）：\n" + "\n".join(lines)
    )


def build_preference_hints(db: Session, project_id: str | None) -> list[AgentMemory]:
    """GoalSpec 解析用的用户偏好提示：source=user 的 preference 类记忆（active、未过期）。
    只作为提示上下文，不直接覆盖用户当前指令；命中产生的默认值由调用方记录 defaults_from_memory。
    """
    rows = list_memories(
        db,
        project_id=project_id,
        memory_type="preference",
        limit=MEMORY_INJECT_LIMIT,
    )
    return [m for m in rows if m.source == "user"]
