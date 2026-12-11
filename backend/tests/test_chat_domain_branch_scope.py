"""MC1b：领域分支作用范围（P18）。

固定四类短剧分支只作用于 drama 领域：
- 视频工作流、随手生成、直生成只注册在 drama；
- music / mv 在 MC4/MC5 接入前没有任何处理器，请求不会落进短剧分支；
- general 只承载联网搜索，不会接走短剧请求；
- 处理器 match 条件与改造前分支条件一致（待确认、项目来源、Runtime 开关）。
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

# 导入即注册（模块级 registry.register）
import app.services.chat.drama_handler  # noqa: F401
import app.services.chat.general_handler  # noqa: F401
from app.services.chat.context import ChatContext
from app.services.chat.drama_handler import (
    DirectGenerateHandler,
    QuickGenHandler,
    VideoWorkflowHandler,
)
from app.services.chat.general_handler import WebSearchHandler
from app.services.chat.handlers import registry


class _FakeDb:
    """只实现处理器用到的 db.get。"""

    def __init__(self, project):
        self._project = project

    def get(self, model, pk):
        return self._project


def _ctx(
    *,
    content: str = "",
    project_id: str | None = None,
    has_pending: bool = False,
    db=None,
) -> ChatContext:
    return ChatContext(
        db=db,
        session=SimpleNamespace(project_id=project_id),
        session_id="s_test",
        content=content,
        user_msg=None,
        has_pending=has_pending,
    )


class TestRegistrationScope:
    def test_短剧处理器只注册在drama(self):
        names = [h.name for h in registry.handlers_for("drama")]
        assert names == [
            "drama.video_workflow",
            "drama.quick_image",
            "drama.direct_generate",
        ]

    def test_通用领域只注册联网搜索(self):
        names = [h.name for h in registry.handlers_for("general")]
        assert names == ["general.web_search"]

    def test_媒体领域处理器注册范围(self):
        """MC4/MC5：音乐与 MV 领域都已接入对话处理器。

        MC9 起不再「import 即注册」：注册由 sync_media_handlers() 按总开关决定，
        否则任何一次 import 都会让关闭状态下的开关形同虚设。因此这里显式同步一次，
        不依赖别的测试先打开开关（否则单文件运行会红）。
        """
        from app.services.chat.handlers import sync_media_handlers

        assert sync_media_handlers(enabled=True) is True
        assert [h.name for h in registry.handlers_for("music")] == ["music.song"]
        assert [h.name for h in registry.handlers_for("mv")] == ["mv.video"]

    def test_跨领域分发不命中短剧处理器(self):
        ctx = _ctx(content="帮我生成一个小马过河的视频")
        assert registry.dispatch(ctx, domain="music") is None
        assert registry.dispatch(ctx, domain="mv") is None


class TestMatchConditions:
    def test_视频工作流在有pending时跳过(self):
        handler = VideoWorkflowHandler()
        assert handler.match(_ctx(has_pending=False)) is True
        assert handler.match(_ctx(has_pending=True)) is False

    def test_随手生成只对quickgen项目生效(self):
        handler = QuickGenHandler()
        assert handler.match(_ctx(project_id=None)) is False
        assert handler.match(_ctx(project_id="p1", db=_FakeDb(None))) is False
        normal = _ctx(
            project_id="p2", db=_FakeDb(SimpleNamespace(settings={"origin": "script"}))
        )
        assert handler.match(normal) is False
        quick = _ctx(
            project_id="p3",
            db=_FakeDb(SimpleNamespace(settings={"origin": "quickgen"})),
        )
        assert handler.match(quick) is True

    def test_直生成需要项目且无pending(self):
        handler = DirectGenerateHandler()
        assert handler.match(_ctx(project_id=None)) is False
        assert handler.match(_ctx(project_id="p1", has_pending=True)) is False
        assert handler.match(_ctx(project_id="p1", has_pending=False)) is True

    def test_Runtime开启时直生成让位(self, monkeypatch):
        # 处理器是延迟导入 get_settings 的，这里必须返回真实配置的派生副本：
        # 裸 SimpleNamespace 缺 media_dir 等字段，一旦补丁影响到同文件后续
        # 的请求链路，不相干的用例会以 AttributeError 形式失败。
        from app.core.config import get_settings as _real_get_settings

        patched = _real_get_settings().model_copy(
            update={"agent_runtime_chat_enabled": True}
        )
        monkeypatch.setattr("app.core.config.get_settings", lambda: patched)
        handler = DirectGenerateHandler()
        assert handler.handle(_ctx(project_id="p1")) is None

    def test_联网处理器只认明确联网词(self):
        handler = WebSearchHandler()
        assert handler.match(_ctx(content="联网搜一下 MiniMax Music 3 是什么")) is True
        assert handler.match(_ctx(content="帮我查一下第3镜为什么失败")) is False
        assert handler.match(_ctx(content="帮我写一首夏天的歌")) is False


@pytest.fixture()
def client(tmp_path, monkeypatch):
    from sqlalchemy.orm import sessionmaker

    import app.core.database as db_mod
    from app.core.config import clear_settings_cache
    from app.main import app

    engine = db_mod.make_engine(f"sqlite:///{tmp_path / 'branch_scope.db'}")
    from app.models import Base

    Base.metadata.create_all(engine)
    monkeypatch.setattr(db_mod, "engine", engine)
    monkeypatch.setattr(
        db_mod,
        "SessionLocal",
        sessionmaker(bind=engine, autoflush=False, expire_on_commit=False),
    )
    clear_settings_cache()
    yield TestClient(app)
    clear_settings_cache()


@pytest.fixture()
def stub_llm(monkeypatch):
    import app.api.v1.agent as agent_mod
    import app.services.intent_router as ir_mod
    from app.services.intent_router import IntentResult

    monkeypatch.setattr(
        ir_mod,
        "classify_intent",
        lambda *a, **k: IntentResult(
            "query", "测试桩", risk_level="low", confidence=1.0, source="test_stub"
        ),
    )
    monkeypatch.setattr(
        agent_mod.LLMClient, "chat_messages", lambda self, messages, **k: "普通回复"
    )


def test_quickgen项目上的音乐请求不触发随手生成(client, stub_llm, monkeypatch):
    """音乐请求即使落在随手生成项目里，也必须被领域门截走，走音乐处理器。"""
    # 屏蔽后台写歌词线程：本用例只验证路由归属，不触发真实模型调用
    import app.services.chat.music_handler as mh

    class _NoThread:
        def __init__(self, *args, **kwargs):
            pass

        def start(self):
            return None

    monkeypatch.setattr(mh.threading, "Thread", _NoThread)
    from datetime import datetime

    import app.core.database as db_mod
    from app.models import Project, ids

    db = db_mod.SessionLocal()
    now = datetime.now()
    project = Project(
        id=ids.project_id(),
        name="随手生成项目",
        aspect_ratio="9:16",
        creation_type="script",
        status="active",
        settings={"origin": "quickgen"},
        created_at=now,
        updated_at=now,
    )
    db.add(project)
    db.commit()
    project_id = project.id
    db.close()

    resp = client.post(
        "/api/agent/sessions",
        json={"title": "分支范围会话", "project_id": project_id},
    )
    assert resp.status_code == 201, resp.text
    session_id = resp.json()["id"]

    resp = client.post(
        f"/api/agent/sessions/{session_id}/chat",
        json={"content": "帮我写一首夏天的歌"},
    )
    assert resp.status_code == 200, resp.text
    payload = (resp.json().get("assistant_message") or {}).get("payload") or {}
    # MC4：音乐请求由音乐处理器接管，不再回「功能未开启」，也没有落进随手生成出图
    assert payload.get("route_action") != "quick_image"
    assert payload.get("route_action") != "media_chat_disabled"
    assert payload.get("route_action") == "music_lyrics_writing"
    assert payload.get("domain") == "music"
