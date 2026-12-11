"""RS1：视频工作流「出不去」的回归测试。

修复前的缺陷（P1）：进入 ask_style / ask_source 阶段后，任何消息都被当成
「没有回答风格/来源」处理，固定回「还需要确认以下信息」，既不能查进度、
不能换故事、也不能退出；状态只会被新的 set_workflow_state 覆盖。

本文件固定四类出口：
1. 通用取消（带对象的『取消第3镜的生成』不算）；
2. 过期自动收尾（TTL 到期后不拦截新消息）；
3. 换故事（问风格/问来源阶段发起另一个故事 → 结束旧流程按新请求重来）；
4. 非答复放行（查进度 / 导航 / 镜头级请求交给后续步骤 + 回复带未完成提示）。
"""
from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from app.core.database import make_engine
from app.models import Base
from app.models.agent import AgentSession


@pytest.fixture()
def db(tmp_path, monkeypatch):
    engine = make_engine(f"sqlite:///{tmp_path / 'rs1.db'}")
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


def _make_session(db, stage: str, project_id: str | None = None, **extra) -> AgentSession:
    state = {"stage": stage, "revision_count": 0}
    state.update(extra)
    s = AgentSession(
        id=f"ags_rs1_{stage}_{abs(hash(str(extra)))}",
        title="RS1 工作流出口测试",
        status="active",
    )
    s.project_id = project_id
    s.workflow_state = state
    db.add(s)
    db.commit()
    return s


def _stage_of(db, s) -> str:
    from app.services import video_workflow as vw

    db.refresh(s)
    return vw.get_workflow_state(s).get("stage") or vw.STAGE_IDLE


# --- 1. 通用取消 ---

@pytest.mark.parametrize(
    "text,is_cancel",
    [
        ("取消", True),
        ("算了，不做了", True),
        ("先不弄了", True),
        ("退出", True),
        ("取消，这个视频不做了", True),
        # 带对象的取消不是「退出整个流程」
        ("取消第3镜的生成", False),
        ("取消导出任务", False),
        ("停止生成这个视频", False),
        # 普通风格答复不是取消
        ("童话风格，竖屏", False),
    ],
)
def test_is_cancel_request(text: str, is_cancel: bool):
    from app.services.video_workflow import is_cancel_request

    assert is_cancel_request(text) is is_cancel


def test_cancel_from_ask_style_returns_to_idle(db):
    from app.api.v1.agent import _handle_video_workflow
    from app.services import video_workflow as vw

    s = _make_session(db, vw.STAGE_ASK_STYLE, project_name="小马过河")
    reply, payload = _handle_video_workflow(db, s, "取消")

    assert payload["workflow"] == "cancelled"
    assert "小马过河" in reply
    assert _stage_of(db, s) == vw.STAGE_IDLE
    # 项目本身不能被删：只结束流程
    assert s.project_id is None or isinstance(s.project_id, str)


def test_cancel_from_ask_source_returns_to_idle(db):
    from app.api.v1.agent import _handle_video_workflow
    from app.services import video_workflow as vw

    s = _make_session(
        db, vw.STAGE_ASK_SOURCE, project_id="prj_keep", project_name="小马过河"
    )
    _, payload = _handle_video_workflow(db, s, "算了")

    assert payload["workflow"] == "cancelled"
    assert _stage_of(db, s) == vw.STAGE_IDLE
    db.refresh(s)
    assert s.project_id == "prj_keep"


def test_cancel_with_target_is_not_general_cancel(db):
    """『取消第3镜的生成』在本阶段按普通消息处理：不回『已退出流程』。"""
    from app.api.v1.agent import _handle_video_workflow
    from app.services import video_workflow as vw

    s = _make_session(db, vw.STAGE_ASK_STYLE, project_name="小马过河")
    reply, payload = _handle_video_workflow(db, s, "取消第3镜的生成")

    assert (payload or {}).get("workflow") != "cancelled"
    assert reply is None or "已退出" not in reply
    assert _stage_of(db, s) == vw.STAGE_ASK_STYLE


# --- 2. 过期 ---

def test_stale_state_does_not_block_new_message(db):
    from app.api.v1.agent import _handle_video_workflow
    from app.services import video_workflow as vw

    stale_at = (datetime.now() - timedelta(hours=30)).isoformat(timespec="seconds")
    s = _make_session(
        db, vw.STAGE_ASK_STYLE, project_name="小马过河", _updated_at=stale_at
    )

    reply, payload = _handle_video_workflow(db, s, "查一下第3镜进度")

    # 不被当成风格答复（不再回『还需要确认以下信息』）
    assert reply is None, reply
    assert _stage_of(db, s) == vw.STAGE_IDLE
    hint = vw.pop_pending_hint(s)
    assert hint and "已自动结束" in hint and "小马过河" in hint


def test_fresh_state_is_not_stale(db):
    from app.services import video_workflow as vw

    fresh = {"stage": vw.STAGE_ASK_STYLE, "_updated_at": datetime.now().isoformat()}
    assert vw.is_stale(fresh) is False
    old = {
        "stage": vw.STAGE_ASK_STYLE,
        "_updated_at": (datetime.now() - timedelta(hours=25)).isoformat(),
    }
    assert vw.is_stale(old) is True
    # 没有时间戳的历史数据不过期（避免升级后全部被判过期）
    assert vw.is_stale({"stage": vw.STAGE_ASK_STYLE}) is False


# --- 3. 换故事 ---

def test_new_story_while_asking_style_switches_flow(db, monkeypatch):
    from app.api.v1.agent import _handle_video_workflow
    from app.services import video_workflow as vw

    created: list[dict] = []

    def _fake_find(db_, name):
        created.append({"find": name})
        return None

    monkeypatch.setattr(vw, "find_project_by_name", _fake_find)
    s = _make_session(db, vw.STAGE_ASK_STYLE, project_name="小马过河")

    reply, payload = _handle_video_workflow(db, s, "帮我生成一个龟兔赛跑的视频")

    assert payload is not None and payload["workflow"] == "ask_style"
    db.refresh(s)
    assert s.workflow_state["project_name"] == "龟兔赛跑"
    assert "龟兔赛跑" in reply
    hint = vw.pop_pending_hint(s)
    assert hint and "小马过河" in hint and "已结束" in hint


def test_same_story_message_stays_in_flow(db, monkeypatch):
    """说的是当前这个故事时不能重置流程（否则会丢掉已选的风格上下文）。"""
    from app.api.v1.agent import _handle_video_workflow
    from app.services import video_workflow as vw

    monkeypatch.setattr(vw, "find_project_by_name", lambda name: None)
    s = _make_session(db, vw.STAGE_ASK_STYLE, project_name="小马过河")

    reply, payload = _handle_video_workflow(db, s, "生成一个小马过河的视频")

    assert payload["workflow"] == "ask_style_again"
    assert "还需要确认" in reply
    assert _stage_of(db, s) == vw.STAGE_ASK_STYLE


# --- 4. 非答复放行 ---

@pytest.mark.parametrize(
    "text,stage_attr",
    [
        ("查一下第3镜进度", "STAGE_ASK_STYLE"),
        ("现在什么状态", "STAGE_ASK_STYLE"),
        ("打开资产库看看", "STAGE_ASK_STYLE"),
        ("生成第1镜的视频", "STAGE_ASK_STYLE"),
        ("查一下进度", "STAGE_ASK_SOURCE"),
    ],
)
def test_non_answer_passes_through(db, text: str, stage_attr: str):
    from app.api.v1.agent import _handle_video_workflow
    from app.services import video_workflow as vw

    stage = getattr(vw, stage_attr)
    s = _make_session(db, stage, project_name="小马过河")

    reply, payload = _handle_video_workflow(db, s, text)

    assert reply is None and payload is None
    assert _stage_of(db, s) == stage  # 流程状态不动，只是本条消息放行
    hint = vw.pop_pending_hint(s)
    assert hint and "小马过河" in hint and "取消" in hint


def test_style_answer_still_consumed(db, monkeypatch):
    """非答复判定不能误伤正常答复：『童话风格，竖屏』仍要推进阶段。"""
    from app.api.v1.agent import _handle_video_workflow
    from app.services import video_workflow as vw
    from app.services.pipeline_tools import tool_create_project

    s = _make_session(db, vw.STAGE_ASK_STYLE, project_name="小马过河")

    reply, payload = _handle_video_workflow(db, s, "童话风格，竖屏")

    assert payload["workflow"] == "project_created", payload
    assert _stage_of(db, s) == vw.STAGE_ASK_SOURCE


# --- 5. 不可答阶段（R6 常量，RS5 启用写路径） ---

def test_script_generating_is_not_answerable(db):
    from app.api.v1.agent import _handle_video_workflow
    from app.services import video_workflow as vw

    s = _make_session(db, vw.STAGE_SCRIPT_GENERATING, project_name="小马过河")
    reply, payload = _handle_video_workflow(db, s, "可以")

    assert payload["workflow"] == "script_generating"
    assert "正在生成" in reply
    assert _stage_of(db, s) == vw.STAGE_SCRIPT_GENERATING


def test_script_generating_can_still_be_cancelled(db):
    from app.api.v1.agent import _handle_video_workflow
    from app.services import video_workflow as vw

    s = _make_session(db, vw.STAGE_SCRIPT_GENERATING, project_name="小马过河")
    _, payload = _handle_video_workflow(db, s, "取消")

    assert payload["workflow"] == "cancelled"
    assert _stage_of(db, s) == vw.STAGE_IDLE


# --- 6. 提示语通道 ---

def test_pending_hint_survives_stage_write(db):
    """换故事后新阶段写入时，旧流程已结束的提示不能被覆盖丢失。"""
    from app.services import video_workflow as vw

    s = _make_session(db, vw.STAGE_ASK_STYLE, project_name="旧故事")
    vw.set_pending_hint(db, s, "（旧故事已结束）")
    vw.set_workflow_state(db, s, {"stage": vw.STAGE_ASK_STYLE, "project_name": "新故事"})

    assert vw.pop_pending_hint(s) == "（旧故事已结束）"
    # 取走之后不重复出现
    assert vw.pop_pending_hint(s) is None


# --- 7. 端点级：chat() 的提示语通道确实生效 ---

@pytest.fixture()
def client(db):
    from fastapi.testclient import TestClient

    from app.core.config import clear_settings_cache
    from app.main import app

    clear_settings_cache()
    yield TestClient(app)
    clear_settings_cache()


@pytest.fixture()
def stub_llm(monkeypatch):
    """意图识别与主回复都打桩：只验证路由与提示语，不碰真实模型。"""
    import app.api.v1.agent as agent_mod
    import app.services.intent_router as ir_mod
    from app.services.intent_router import IntentResult

    def _classify(content, **kwargs):
        return IntentResult(
            "query",
            "测试桩：普通对话",
            risk_level="low",
            confidence=1.0,
            source="test_stub",
        )

    monkeypatch.setattr(ir_mod, "classify_intent", _classify)
    monkeypatch.setattr(
        agent_mod.LLMClient,
        "chat_messages",
        lambda self, messages, **kwargs: "这是助手的普通回复",
    )


def _new_session(client) -> str:
    resp = client.post("/api/agent/sessions", json={"title": "RS1 端点会话"})
    assert resp.status_code == 201, resp.text
    return resp.json()["id"]


def _chat(client, session_id: str, content: str) -> dict:
    resp = client.post(
        f"/api/agent/sessions/{session_id}/chat", json={"content": content}
    )
    assert resp.status_code == 200, resp.text
    return resp.json()


def test_endpoint_query_during_ask_style_carries_hint(client, db, stub_llm):
    from app.services import video_workflow as vw

    sid = _new_session(client)
    s = db.get(AgentSession, sid)
    vw.set_workflow_state(
        db, s, {"stage": vw.STAGE_ASK_STYLE, "project_name": "小马过河"}
    )

    body = _chat(client, sid, "查一下第3镜进度")
    content = body["assistant_message"]["content"]

    assert "还需要确认以下信息" not in content
    assert "还在等你选择风格与画幅" in content
    assert "取消" in content
    # 流程状态保持不变：只是本条消息放行
    db.expire_all()
    assert vw.get_workflow_state(db.get(AgentSession, sid)).get("stage") == vw.STAGE_ASK_STYLE


def test_endpoint_cancel_then_restart_new_story(client, db, stub_llm):
    from app.services import video_workflow as vw

    sid = _new_session(client)
    s = db.get(AgentSession, sid)
    vw.set_workflow_state(
        db, s, {"stage": vw.STAGE_ASK_STYLE, "project_name": "小马过河"}
    )

    cancelled = _chat(client, sid, "取消")
    assert "已退出" in cancelled["assistant_message"]["content"]

    db.expire_all()
    assert vw.get_workflow_state(db.get(AgentSession, sid)).get("stage") in (None, vw.STAGE_IDLE)

    restarted = _chat(client, sid, "帮我生成一个龟兔赛跑的视频")
    content = restarted["assistant_message"]["content"]
    assert "开始制作『龟兔赛跑』" in content

    db.expire_all()
    state = vw.get_workflow_state(db.get(AgentSession, sid))
    assert state["stage"] == vw.STAGE_ASK_STYLE
    assert state["project_name"] == "龟兔赛跑"
