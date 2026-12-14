"""FX10a：处理器半截写入与「commit 之后才允许起线程」。

改造前 HandlerRegistry.dispatch 吞掉处理器异常后继续执行，但处理器已经 flush 的
任务/阶段会在后续 commit 时一起落库（半截写入）；start_lyrics_job 这类还会直接
起线程，线程只能靠「最多等 10 秒轮询任务是否可见」兜底。

本文件固定两点：
1. on_error 回调在处理器异常后执行（chat() 传 db.rollback + 恢复焦点领域），
   处理器 flush 的任务不会落库；
2. HandlerResult.post_commit 只在 commit 之后执行，执行时任务已经可见。
"""
from __future__ import annotations

from dataclasses import dataclass, field

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import sessionmaker

from app.models import AgentSession, Base, Task
from app.services import task_orchestrator as orch
from app.services.chat.context import ChatContext, HandlerResult
from app.services.chat.domain_router import decide_domain
from app.services.chat.handlers import HandlerRegistry


@pytest.fixture()
def client(tmp_path, monkeypatch):
    import app.core.database as db_mod
    from app.core.config import clear_settings_cache
    from app.main import app

    monkeypatch.setenv("DLAB_MEDIA_DIR", str(tmp_path / "media"))
    clear_settings_cache()
    engine = db_mod.make_engine("sqlite:///" + str(tmp_path / "fx10a.db"))
    Base.metadata.create_all(engine)
    monkeypatch.setattr(db_mod, "engine", engine)
    monkeypatch.setattr(
        db_mod,
        "SessionLocal",
        sessionmaker(bind=engine, autoflush=False, expire_on_commit=False),
    )
    yield TestClient(app)
    clear_settings_cache()


@pytest.fixture()
def db(client):
    import app.core.database as db_mod

    session = db_mod.SessionLocal()
    yield session
    session.close()


@pytest.fixture()
def other_session():
    """新开一个独立 session，用来验证「是否真的落库」。"""
    import app.core.database as db_mod

    created = []

    def _factory():
        s = db_mod.SessionLocal()
        created.append(s)
        return s

    yield _factory
    for s in created:
        s.close()


@dataclass
class _ExplodingHandler:
    """匹配后先建任务再抛异常：模拟「处理器写了半截再失败」。"""

    name: str = "fx10a-exploding"
    domain: str = "drama"
    priority: int = 1
    seen_errors: list[Exception] = field(default_factory=list)

    def match(self, ctx: ChatContext) -> bool:
        return True

    def handle(self, ctx: ChatContext) -> HandlerResult | None:
        orch.create_task(
            ctx.db,
            session_id=ctx.session_id,
            task_type="fx10a_probe",
            title="半截写入的任务",
        )
        raise RuntimeError("boom after flush")


@dataclass
class _PostCommitHandler:
    name: str = "fx10a-post-commit"
    domain: str = "drama"
    priority: int = 1
    observed: list[int] = field(default_factory=list)
    session_factory: object | None = None

    def match(self, ctx: ChatContext) -> bool:
        return True

    def handle(self, ctx: ChatContext) -> HandlerResult | None:
        task = orch.create_task(
            ctx.db,
            session_id=ctx.session_id,
            task_type="fx10a_post_commit",
            title="提交后才可见的任务",
        )
        observed = self.observed
        factory = self.session_factory

        def _after_commit() -> None:
            # 新开一个 session：只有真正 commit 过才看得见这条任务
            probe = factory()
            try:
                observed.append(
                    probe.query(Task).filter(Task.task_type == "fx10a_post_commit").count()
                )
            finally:
                probe.close()

        return HandlerResult(reply="已安排", payload={}, post_commit=[_after_commit])


def _session(db) -> AgentSession:
    s = AgentSession(id="ags_fx10a", title="FX10a")
    db.add(s)
    db.commit()
    return s


def test_处理器异常后回滚半截写入(db):
    session = _session(db)
    errors: list[Exception] = []
    registry = HandlerRegistry()
    registry.register(_ExplodingHandler())

    ctx = ChatContext(db=db, session=session, session_id=session.id, content="x", user_msg=None)  # type: ignore[arg-type]
    def _on_error(handler, exc) -> None:
        errors.append(exc)
        db.rollback()

    result = registry.dispatch(ctx, domain="drama", on_error=_on_error)

    assert result is None
    assert len(errors) == 1 and str(errors[0]) == "boom after flush"
    # 关键：处理器 flush 的任务被回滚掉，没有落库
    assert db.query(Task).filter(Task.task_type == "fx10a_probe").count() == 0


def test_没有on_error时保持旧行为_异常被吞(db):
    session = _session(db)
    registry = HandlerRegistry()
    registry.register(_ExplodingHandler())
    ctx = ChatContext(db=db, session=session, session_id=session.id, content="x", user_msg=None)  # type: ignore[arg-type]

    assert registry.dispatch(ctx, domain="drama") is None
    # 不传 on_error 就不回滚（兼容旧调用方），此时半截写入仍在事务里
    assert db.query(Task).filter(Task.task_type == "fx10a_probe").count() == 1


def test_post_commit在提交之后执行且能看到任务(db, other_session):
    session = _session(db)
    handler = _PostCommitHandler(session_factory=other_session)
    registry = HandlerRegistry()
    registry.register(handler)
    ctx = ChatContext(db=db, session=session, session_id=session.id, content="x", user_msg=None)  # type: ignore[arg-type]

    result = registry.dispatch(ctx, domain="drama")
    assert result is not None and len(handler.observed) == 0  # 还没 commit，不该执行

    db.commit()
    for cb in result.post_commit:
        cb()
    assert handler.observed == [1]


def test_接口层_处理器异常不影响主链路回复(client: TestClient, other_session):
    r = client.post("/api/agent/sessions", json={"title": "FX10a 接口层"})
    assert r.status_code == 201, r.text
    sid = r.json()["id"]

    content = "导出成片"
    domain = decide_domain(content).domain
    exploding = _ExplodingHandler(domain=domain)
    from app.services.chat.handlers import registry as chat_registry

    chat_registry.register(exploding)
    try:
        r = client.post(f"/api/agent/sessions/{sid}/chat", json={"content": content})
        assert r.status_code == 200, r.text
        assert r.json()["assistant_message"]["content"]
    finally:
        # 先记住该领域此刻的全部处理器（chat() 在请求内才 import drama_handler，
        # 提前捕获会漏掉它们），drop_domain 整域注销后原样登记回去。
        # 不恢复会污染同进程后续用例：短剧处理器全部消失，视频工作流不再触发。
        current_handlers = [
            h for h in chat_registry.handlers_for(domain) if h is not exploding
        ]
        chat_registry.drop_domain(domain)
        for handler in current_handlers:
            chat_registry.register(handler)

    probe = other_session()
    try:
        assert probe.query(Task).filter(Task.task_type == "fx10a_probe").count() == 0
    finally:
        probe.close()
