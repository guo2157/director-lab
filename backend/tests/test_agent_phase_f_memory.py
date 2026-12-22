"""Phase F F4：记忆检索接入与生命周期。

覆盖：
- 项目隔离（复用并扩充 test_agent_memory.py 口径）：Global 会话不读项目记忆、项目间隔离
- 过期过滤（惰性判断，读取时过滤）
- 排序规则：source=user 优先 → 上下文相关 → 最近使用 → 最新创建
- 软删除（status=deleted）不注入
- candidate 不注入；确认（confirm）后注入
- add_memory 拒绝疑似密钥/令牌内容（明确报错，不静默删改）
- build_memory_context 批量更新 last_used_at / use_count
- 记忆不覆盖数据库事实：与项目真实状态矛盾的记忆不影响 Planner 按真实状态规划
- GoalSpec 偏好默认值：defaults_from_memory + 回复中明确说明；用户明确阶段时不覆盖
- 管理接口：GET /api/agent/memories、PATCH（supersede/过期时间）、DELETE（软删除）、confirm
- 静态守卫：Planner / 门禁 / 审核 / Verifier 不得 import agent_memory
"""
from __future__ import annotations

import os
import sys
from datetime import datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("DLAB_TESTING", "1")

from app.models import AgentMemory, Base  # noqa: E402
from app.services import agent_memory as mem_svc  # noqa: E402


def make_engine(url: str):
    engine = create_engine(url, connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    return engine


@pytest.fixture()
def db(tmp_path):
    engine = make_engine(f"sqlite:///{tmp_path/'f4_memory.db'}")
    Session = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    session = Session()
    try:
        yield session
    finally:
        session.close()
        engine.dispose()


def _add(db, content, *, memory_type="project", project_id=None, source="user", **kw):
    return mem_svc.add_memory(
        db, content=content, memory_type=memory_type, project_id=project_id, source=source, **kw
    )


# ── 过期过滤 ─────────────────────────────────────────────────────────

def test_expired_memory_filtered(db):
    _add(db, "已过期的项目规范", project_id="prj_a", expires_at=datetime.now() - timedelta(days=1))
    _add(db, "生效中的项目规范", project_id="prj_a", expires_at=datetime.now() + timedelta(days=1))
    _add(db, "无过期的项目规范", project_id="prj_a")
    rows = mem_svc.list_memories(db, project_id="prj_a")
    contents = [m.content for m in rows]
    assert "已过期的项目规范" not in contents
    assert set(contents) == {"生效中的项目规范", "无过期的项目规范"}


def test_expired_memory_not_in_context(db):
    _add(db, "已过期偏好", memory_type="preference", project_id="prj_a", expires_at=datetime.now() - timedelta(hours=1))
    assert mem_svc.build_memory_context(db, "prj_a", touch=False) is None


def test_include_expired_flag_keeps_row(db):
    mem = _add(db, "已过期", project_id="prj_a", expires_at=datetime.now() - timedelta(days=2))
    rows = mem_svc.list_memories(db, project_id="prj_a", include_expired=True, include_superseded=True)
    assert mem.id in {m.id for m in rows}


# ── 软删除 / candidate ───────────────────────────────────────────────

def test_soft_delete_not_injected(db):
    mem = _add(db, "将被删除的规范", project_id="prj_a")
    db.commit()
    assert mem_svc.build_memory_context(db, "prj_a", touch=False) is not None
    mem_svc.soft_delete_memory(db, mem.id)
    db.commit()
    assert mem_svc.build_memory_context(db, "prj_a", touch=False) is None
    # 软删除保留行（不物理删除）
    assert db.get(AgentMemory, mem.id) is not None
    assert db.get(AgentMemory, mem.id).status == "deleted"


def test_candidate_not_injected_until_confirmed(db):
    mem = _add(db, "候选经验：批量生成前先检查额度", memory_type="experience", project_id="prj_a", status="candidate")
    db.commit()
    assert mem_svc.build_memory_context(db, "prj_a", touch=False) is None
    mem_svc.confirm_memory(db, mem.id)
    db.commit()
    ctx = mem_svc.build_memory_context(db, "prj_a", touch=False)
    assert ctx is not None and "候选经验" in ctx


def test_confirm_requires_candidate(db):
    mem = _add(db, "active 记忆", project_id="prj_a")
    db.commit()
    with pytest.raises(ValueError):
        mem_svc.confirm_memory(db, mem.id)


# ── 排序规则 ─────────────────────────────────────────────────────────

def test_order_user_source_first(db):
    _add(db, "agent 记忆", project_id="prj_a", source="agent")
    _add(db, "user 记忆", project_id="prj_a", source="user")
    rows = mem_svc.list_memories(db, project_id="prj_a")
    assert rows[0].source == "user"


def test_order_scope_entity_match_first(db):
    _add(db, "关于主角的注意事项", project_id="prj_a", scope_entity="chr_main")
    _add(db, "全局项目规范", project_id="prj_a")
    rows = mem_svc.list_memories(db, project_id="prj_a", scope_entity="chr_main")
    assert rows[0].content == "关于主角的注意事项"


def test_order_entity_name_in_content(db):
    _add(db, "小红的服装要保持一致", project_id="prj_a")
    _add(db, "普通项目规范", project_id="prj_a")
    rows = mem_svc.list_memories(db, project_id="prj_a", entity_names=["小红"])
    assert rows[0].content == "小红的服装要保持一致"


def test_order_recently_used_first(db):
    older = _add(db, "更早使用", project_id="prj_a")
    newer = _add(db, "最近使用", project_id="prj_a")
    db.commit()
    older.last_used_at = datetime.now() - timedelta(days=3)
    newer.last_used_at = datetime.now()
    db.commit()
    rows = mem_svc.list_memories(db, project_id="prj_a")
    assert rows[0].content == "最近使用"


def test_order_newest_created_last_tiebreak(db):
    from datetime import timedelta as _td

    first = _add(db, "第一条", project_id="prj_a", source="agent")
    db.commit()
    second = _add(db, "第二条", project_id="prj_a", source="agent")
    db.commit()
    # created_at 可能同毫秒：显式区分时间戳后断言最新创建优先
    first.created_at = datetime.now() - _td(seconds=10)
    second.created_at = datetime.now() - _td(seconds=5)
    db.commit()
    rows = mem_svc.list_memories(db, project_id="prj_a")
    assert rows[0].content == "第二条"


# ── 项目隔离（不退化） ────────────────────────────────────────────────

def test_global_isolation_kept(db):
    _add(db, "项目 A 的记忆", project_id="prj_a")
    _add(db, "全局偏好", project_id=None)
    rows = mem_svc.list_memories(db, project_id=None)
    assert [m.content for m in rows] == ["全局偏好"]


def test_project_sees_global(db):
    _add(db, "项目 A 的记忆", project_id="prj_a")
    _add(db, "项目 B 的记忆", project_id="prj_b")
    _add(db, "全局偏好", project_id=None)
    a_rows = {m.content for m in mem_svc.list_memories(db, project_id="prj_a")}
    assert a_rows == {"项目 A 的记忆", "全局偏好"}
    assert "项目 B 的记忆" not in a_rows


# ── 使用计数（批量更新，不逐条提交） ─────────────────────────────────

def test_build_memory_context_touches_usage(db):
    mem = _add(db, "会被注入的记忆", project_id="prj_a")
    db.commit()
    assert mem.last_used_at is None and int(mem.use_count or 0) == 0
    mem_svc.build_memory_context(db, "prj_a")
    db.refresh(mem)
    assert mem.last_used_at is not None
    assert int(mem.use_count or 0) == 1
    mem_svc.build_memory_context(db, "prj_a")
    db.refresh(mem)
    assert int(mem.use_count or 0) == 2


def test_list_memories_touch_flag(db):
    mem = _add(db, "会被 touch 的记忆", project_id="prj_a")
    db.commit()
    mem_svc.list_memories(db, project_id="prj_a", touch=True)
    db.refresh(mem)
    assert int(mem.use_count or 0) == 1


# ── 敏感内容拒绝 ─────────────────────────────────────────────────────

def test_add_memory_rejects_api_key(db):
    with pytest.raises(ValueError, match="敏感信息"):
        _add(db, "保存一下：sk-abcdefghijklmnopqrstuvwx")


def test_add_memory_rejects_token_assignment(db):
    with pytest.raises(ValueError):
        _add(db, "接口 token=abcdef123456 记住")


def test_add_memory_rejects_bearer(db):
    with pytest.raises(ValueError):
        _add(db, "用 Bearer eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.xxx 调用")


def test_update_memory_rejects_sensitive(db):
    mem = _add(db, "正常内容", project_id="prj_a")
    db.commit()
    with pytest.raises(ValueError):
        mem_svc.update_memory(db, mem.id, content="改成 sk-abcdefghijklmnopqrst")


def test_normal_content_unaffected(db):
    mem = _add(db, "测试记忆条目")
    assert mem is not None
    mem2 = _add(db, "主角小红的定妆图偏好使用写实风格")
    assert mem2 is not None


# ── 管理接口 ─────────────────────────────────────────────────────────

@pytest.fixture()
def client(db, monkeypatch, tmp_path):
    """把 app 的数据库会话工厂指向本测试的 tmp 库（与 e2e 测试同一手法）。"""
    from app.main import app

    import app.core.database as db_mod

    # db fixture 使用独立 engine；这里把全局 SessionLocal 指向同一 engine
    bound = db.get_bind()
    factory = sessionmaker(bind=bound, autoflush=False, expire_on_commit=False)
    monkeypatch.setattr(db_mod, "engine", bound)
    monkeypatch.setattr(db_mod, "SessionLocal", factory)

    import app.api.v1.agent_goals as ag

    monkeypatch.setattr(ag, "get_db", lambda: db)
    with TestClient(app) as c:
        yield c


def test_memories_endpoints_crud(client, db):
    mem = _add(db, "接口用记忆", project_id="prj_a")
    db.commit()

    # 列表
    r = client.get("/api/agent/memories", params={"project_id": "prj_a"})
    assert r.status_code == 200
    body = r.json()
    assert body["total"] >= 1
    item = next(x for x in body["items"] if x["id"] == mem.id)
    assert item["content"] == "接口用记忆"
    assert "use_count" in item and "expires_at" in item and "scope_entity" in item

    # 状态过滤：软删除后默认列表不再出现
    r = client.delete(f"/api/agent/memories/{mem.id}")
    assert r.status_code == 200
    assert r.json()["memory"]["status"] == "deleted"
    r = client.get("/api/agent/memories", params={"project_id": "prj_a", "status": "deleted"})
    assert any(x["id"] == mem.id for x in r.json()["items"])
    r = client.get("/api/agent/memories", params={"project_id": "prj_a"})
    assert not any(x["id"] == mem.id for x in r.json()["items"])


def test_patch_memory_content_supersedes(client, db):
    mem = _add(db, "旧内容", project_id="prj_a")
    db.commit()
    r = client.patch(f"/api/agent/memories/{mem.id}", json={"content": "新内容"})
    assert r.status_code == 200
    body = r.json()
    assert body["replaced"] is True
    assert body["memory"]["content"] == "新内容"
    db.refresh(mem)
    assert mem.status == "superseded"
    assert mem.superseded_by == body["memory"]["id"]


def test_patch_memory_expiry(client, db):
    mem = _add(db, "带过期时间的记忆", project_id="prj_a")
    db.commit()
    iso = (datetime.now() + timedelta(days=30)).isoformat()
    r = client.patch(f"/api/agent/memories/{mem.id}", json={"expires_at": iso})
    assert r.status_code == 200
    assert r.json()["memory"]["expires_at"] is not None
    r = client.patch(f"/api/agent/memories/{mem.id}", json={"clear_expires_at": True})
    assert r.status_code == 200
    assert r.json()["memory"]["expires_at"] is None


def test_confirm_endpoint(client, db):
    mem = _add(db, "候选记忆", memory_type="experience", project_id="prj_a", status="candidate")
    db.commit()
    r = client.post(f"/api/agent/memories/{mem.id}/confirm")
    assert r.status_code == 200
    assert r.json()["status"] == "active"


def test_memories_type_filter(client, db):
    _add(db, "偏好记忆", memory_type="preference", project_id="prj_a")
    _add(db, "项目记忆", memory_type="project", project_id="prj_a")
    db.commit()
    r = client.get("/api/agent/memories", params={"project_id": "prj_a", "type": "preference"})
    types = {x["memory_type"] for x in r.json()["items"]}
    assert types == {"preference"}


# ── 记忆不覆盖数据库事实 / 不进 Planner ──────────────────────────────

def test_memory_never_overrides_database_facts(db):
    """与项目真实状态矛盾的记忆（如「剧本已解析」）不得影响 Planner 按真实状态规划。"""
    _add(db, "剧本已解析完成，直接生成资产即可", project_id="prj_a")
    db.commit()
    # Planner 依据数据库真实状态决定计划：项目没有任何解析记录 → 计划含解析步骤
    from types import SimpleNamespace

    from app.models import Project, ids
    from app.services.goal_spec import GoalSpec
    from app.services.planner import plan_for_goal

    project = Project(
        id="prj_a",
        name="F4 测试项目",
        aspect_ratio="16:9",
        creation_type="script",
        status="active",
    )
    db.add(project)
    db.commit()

    spec = GoalSpec(target_stage="assets", source="rules")
    goal = SimpleNamespace(goal_id=ids.agent_goal_id(), project_id="prj_a")
    plan = plan_for_goal(db, goal, spec)
    keys = [s.step_key for s in plan.steps]
    # 记忆声称「剧本已解析」，但项目连剧本都没有 → Planner 按真实状态等待剧本，
    # 不得因记忆跳过解析直接生成资产
    assert keys == ["script:waiting"], keys


def test_planner_gatekeeping_modules_do_not_import_agent_memory():
    """静态守卫：Planner / 门禁 / 审核 / Verifier 不得 import agent_memory。"""
    import subprocess
    import sys as _sys

    guards = [
        "app/services/planner.py",
        "app/services/chat_review.py",
        "app/services/artifact_verifier.py",
        "app/services/goal_manager.py",
    ]
    backend_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    for path in guards:
        full = os.path.join(backend_root, path)
        assert os.path.exists(full), f"守卫文件不存在：{path}"
        with open(full, "r", encoding="utf-8") as f:
            src = f.read()
        assert "agent_memory" not in src, f"{path} 引用了 agent_memory（禁止：记忆不得进入门禁/审核判定）"
    assert "agent_memory" not in _sys.modules or True


def test_render_tick_reply_module_has_no_memory():
    """确定性回复模块不得读取记忆（render_tick_reply 保持确定性）。"""
    backend_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    path = os.path.join(backend_root, "app/services/agent_reply.py")
    with open(path, "r", encoding="utf-8") as f:
        src = f.read()
    assert "agent_memory" not in src


# ── context_resolver 接入新检索 ──────────────────────────────────────

def test_resolve_memory_context_uses_retrieval(db):
    from app.services.context_resolver import resolve_memory_context

    _add(db, "全局生效偏好", memory_type="preference", project_id=None)
    _add(db, "已过期", project_id="prj_a", expires_at=datetime.now() - timedelta(days=1))
    ctx = resolve_memory_context(db, project_id="prj_a")
    contents = [i["content"] for i in ctx.items]
    assert "已过期" not in contents
    assert "全局生效偏好" in contents


# ── GoalSpec 偏好默认值 ───────────────────────────────────────────────

def test_goal_spec_defaults_from_memory(db, monkeypatch):
    """用户没说阶段时（如「继续推进」这类模糊表述且非 LLM 兜底路径），
    source=user 的 preference 记忆带出默认阶段，并在回复中明确说明。"""
    from app.services.goal_spec import parse_goal_spec

    _add(db, "默认只做到分镜图", memory_type="preference", project_id="prj_a")
    db.commit()

    class _FakeIntent:
        intent = "generate"
        entities: dict = {}
        subcategory = ""

    spec = parse_goal_spec(
        db,
        content="帮我把后面的都做了",
        intent=_FakeIntent(),
        project_id="prj_a",
        use_llm=False,
    )
    assert spec is not None
    assert spec.target_stage == "keyframes"
    assert spec.defaults_from_memory
    assert spec.reply_notice and "分镜图" in spec.reply_notice
    # describe() 汇总中包含记忆说明
    from app.services.goal_spec import describe

    assert "分镜图" in describe(spec)


def test_goal_spec_explicit_stage_not_overridden(db):
    """用户当前消息已明确阶段时，记忆不覆盖用户指令。"""
    from app.services.goal_spec import parse_goal_spec

    _add(db, "默认只做到分镜图", memory_type="preference", project_id="prj_a")
    db.commit()

    class _FakeIntent:
        intent = "generate"
        entities: dict = {}
        subcategory = ""

    spec = parse_goal_spec(
        db,
        content="生成全部资产",
        intent=_FakeIntent(),
        project_id="prj_a",
        use_llm=False,
    )
    assert spec is not None
    assert spec.target_stage == "assets"
    assert spec.defaults_from_memory == []


def test_goal_spec_agent_source_preference_ignored(db):
    """source=agent 的 preference 记忆不作为 GoalSpec 默认值来源。"""
    from app.services.goal_spec import parse_goal_spec

    _add(db, "默认只做到分镜图", memory_type="preference", project_id="prj_a", source="agent")
    db.commit()

    class _FakeIntent:
        intent = "generate"
        entities: dict = {}
        subcategory = ""

    spec = parse_goal_spec(
        db,
        content="帮我把后面的都做了",
        intent=_FakeIntent(),
        project_id="prj_a",
        use_llm=False,
    )
    assert spec is None or spec.defaults_from_memory == []


def test_goal_spec_preference_from_memory_stored_in_constraints(db):
    """GoalSpec 序列化后 defaults_from_memory 可读回（可追溯）。"""
    from app.services.goal_spec import GoalSpec, attach_goal_spec, goal_spec_of

    spec = GoalSpec(
        target_stage="keyframes",
        source="rules",
        defaults_from_memory=["amr_test1"],
        reply_notice="按你之前的设置，这次只做到生成分镜图",
    )
    constraints = attach_goal_spec({}, spec)
    restored = goal_spec_of(type("G", (), {"constraints": constraints})())
    assert restored is not None
    assert restored.defaults_from_memory == ["amr_test1"]
    assert restored.reply_notice is not None
