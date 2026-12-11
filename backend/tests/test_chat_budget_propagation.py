"""RS0：请求预算下沉到处理器（P5 的真实机制）。

修复前：`/chat` 的 150s 预算只在 `classify_intent` 与主回复重试前检查，
处理器里的 LLM / 网页抓取用的是默认 600s（`LLMClient()`），
一次『搜索网页 → 生成剧本』就能把请求拖过前端 180s 超时。

本文件固定：处理器把「本请求剩余预算」一路传到 LLM 客户端与网页抓取。
"""
from __future__ import annotations

import time

import pytest

from app.core.database import make_engine
from app.models import Base
from app.models.agent import AgentSession


@pytest.fixture()
def db(tmp_path, monkeypatch):
    engine = make_engine(f"sqlite:///{tmp_path / 'budget.db'}")
    Base.metadata.create_all(engine)
    import app.core.database as db_mod
    from sqlalchemy.orm import sessionmaker

    factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    monkeypatch.setattr(db_mod, "engine", engine)
    monkeypatch.setattr(db_mod, "SessionLocal", factory)
    session = factory()
    try:
        yield session
    finally:
        session.close()


def _make_session(db, stage: str, **extra) -> AgentSession:
    state = {"stage": stage, "revision_count": 0}
    state.update(extra)
    s = AgentSession(id=f"ags_budget_{stage}", title="预算下沉测试", status="active")
    s.workflow_state = state
    db.add(s)
    db.commit()
    return s


class _Recorder:
    """替身 LLMClient：记录构造时拿到的 timeout。"""

    calls: list[float | None] = []

    def __init__(self, *args, **kwargs):
        self.timeout = kwargs.get("timeout")
        _Recorder.calls.append(self.timeout)

    def chat(self, *args, **kwargs):
        return "生成好的剧本正文"


def test_script_generation_and_revision_pass_timeout_to_llm(monkeypatch):
    import app.integrations.llm as llm_mod
    from app.services import video_workflow as vw

    # 先导入 agent：它在 import 期就把 LLMClient 绑进自己的命名空间，
    # 若在补丁生效后才导入，会把替身类固化进 agent 模块（污染后续用例）。
    import app.api.v1.agent  # noqa: F401
    import app.services.intent_router  # noqa: F401

    monkeypatch.setattr(llm_mod, "LLMClient", _Recorder)
    _Recorder.calls = []

    vw.generate_script_from_materials("小马过河", "资料", timeout=7.5)
    vw.revise_script("小马过河", "草稿", "改一下", timeout=3)

    assert _Recorder.calls == [7.5, 3]


def test_no_timeout_keeps_default_client(monkeypatch):
    """不传预算时保持旧行为（默认超时），避免影响非 /chat 调用方。"""
    import app.integrations.llm as llm_mod
    from app.services import video_workflow as vw

    # 先导入 agent：它在 import 期就把 LLMClient 绑进自己的命名空间，
    # 若在补丁生效后才导入，会把替身类固化进 agent 模块（污染后续用例）。
    import app.api.v1.agent  # noqa: F401
    import app.services.intent_router  # noqa: F401

    monkeypatch.setattr(llm_mod, "LLMClient", _Recorder)
    _Recorder.calls = []

    vw.generate_script_from_materials("小马过河", "资料")

    assert _Recorder.calls == [None]


def test_handler_forwards_remaining_budget_to_script_generation(db, monkeypatch):
    from app.api.v1.agent import _handle_video_workflow
    from app.services import video_workflow as vw

    captured: dict = {}

    def _fake_search(story, deadline=None):
        captured["search_deadline"] = deadline
        return "网页资料", ["https://example.com"]

    def _fake_generate(story, materials, style=None, orientation=None, timeout=None):
        captured["llm_timeout"] = timeout
        return "生成的剧本"

    monkeypatch.setattr(vw, "search_web_materials", _fake_search)
    monkeypatch.setattr(vw, "generate_script_from_materials", _fake_generate)

    s = _make_session(db, vw.STAGE_ASK_SOURCE, project_name="小马过河", project_id="prj_1")
    deadline = time.monotonic() + 5
    reply, payload = _handle_video_workflow(db, s, "2", deadline=deadline)

    assert payload["workflow"] == "script_draft"
    assert captured["search_deadline"] == deadline
    assert captured["llm_timeout"] is not None
    assert 0 < captured["llm_timeout"] <= 5


def test_handler_forwards_remaining_budget_to_script_revision(db, monkeypatch):
    from app.api.v1.agent import _handle_video_workflow
    from app.services import video_workflow as vw

    captured: dict = {}

    def _fake_revise(story, draft, advice, style=None, orientation=None, timeout=None):
        captured["llm_timeout"] = timeout
        return "改好的剧本"

    monkeypatch.setattr(vw, "revise_script", _fake_revise)

    s = _make_session(
        db,
        vw.STAGE_SCRIPT_DRAFT,
        project_name="小马过河",
        project_id="prj_2",
        script_draft="旧剧本",
    )
    deadline = time.monotonic() + 3
    _, payload = _handle_video_workflow(db, s, "改成小马先问妈妈", deadline=deadline)

    assert payload["workflow"] == "script_revised"
    assert captured["llm_timeout"] is not None
    assert 0 < captured["llm_timeout"] <= 3


def test_handler_without_deadline_keeps_legacy_behavior(db, monkeypatch):
    """直接调用处理器（测试、脚本）不传 deadline 时仍是默认超时。"""
    from app.api.v1.agent import _handle_video_workflow
    from app.services import video_workflow as vw

    captured: dict = {}
    monkeypatch.setattr(vw, "search_web_materials", lambda story, deadline=None: ("资料", ["u"]))
    monkeypatch.setattr(
        vw,
        "generate_script_from_materials",
        lambda *a, **kw: captured.setdefault("timeout", kw.get("timeout")) or "剧本",
    )

    s = _make_session(db, vw.STAGE_ASK_SOURCE, project_name="小马过河", project_id="prj_3")
    _handle_video_workflow(db, s, "2")

    assert captured["timeout"] is None


def test_search_clamps_per_request_timeout_to_remaining_budget(monkeypatch):
    """网页抓取按剩余预算收缩单次超时，而不是固定 15 秒 × 多个源。"""
    import httpx

    from app.services import video_workflow as vw

    seen: list[float] = []

    class _Client:
        def __init__(self, *args, **kwargs):
            seen.append(kwargs.get("timeout"))

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def get(self, url):
            raise httpx.HTTPError("blocked")

    monkeypatch.setattr(httpx, "Client", _Client)

    vw.search_web_materials("小马过河", deadline=time.monotonic() + 2)

    assert seen, "应当发起抓取"
    assert all(t is not None and t <= 15 for t in seen)
    # 剩余 2 秒时不能按 15 秒去等
    assert seen[0] <= 2.5


# --- 顺手修掉的 FX10a 缺陷：处理器异常收尾路径曾因未导入 logging 抛 NameError ---

def test_handler_error_path_does_not_mask_original_exception(db):
    """`_handle_chat_handler_error` 必须能正常收尾（回滚 + 记日志）。

    修复前该函数用了 `logging.getLogger(...)` 但模块没有 `import logging`，
    任何处理器异常都会在收尾时抛 NameError，把原始错误盖掉、也跳过了 rollback
    （实测由 test_chat_llm_call_budget 的桩签名变化触发暴露）。
    """
    from app.api.v1.agent import _handle_chat_handler_error
    from app.models.agent import AgentMessage

    leaked = AgentMessage(
        id="msg_leak_check", session_id="ags_missing", role="user", content="half", seq=1
    )
    db.add(leaked)
    db.flush()

    class _H:
        name = "drama.video_workflow"

    # 不抛异常 = 收尾路径可用；同时未提交的 flush 必须被回滚
    _handle_chat_handler_error(db, "ags_missing", None, _H(), RuntimeError("boom"))

    assert db.get(AgentMessage, "msg_leak_check") is None
