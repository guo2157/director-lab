"""RS1 挂起事项统一仲裁（PendingRegistry）验收测试。

覆盖：
1. ask_style 阶段查进度不被拦截、回复带未完成提示；『取消』回 idle 后可重新发起新故事；
2. STAGE_SCRIPT_GENERATING 不可答，任意消息只回生成中提示；『取消』回 idle；
3. 超 TTL 的 workflow_state 不拦截下一条消息，清空状态并说明已过期；
4. 短剧确认卡 + 音乐阶段：『取消』列清单，『取消全部』两项都取消；
5. 带对象锚点的『取消第3镜的生成』不被当成通用取消；
6. 去重：确认卡与同域阶段/任务只算一项；running 写词任务 + 卡片取消任务；
7. build_pending_hint 基于 PendingRegistry 汇总挂起事项。
"""
from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from app.core.database import make_engine
from app.models import Base, Project, Task, ids
from app.models.agent import AgentConfirmation, AgentSession


@pytest.fixture()
def db(tmp_path, monkeypatch):
    engine = make_engine(f"sqlite:///{tmp_path / 'pending_registry.db'}")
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
    """意图识别与主回复打桩：只验证路由与状态，不碰真实模型。"""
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


def _new_session(client, project_id: str | None = None) -> str:
    payload = {"title": "RS1 PendingRegistry 测试"}
    if project_id:
        payload["project_id"] = project_id
    resp = client.post("/api/agent/sessions", json=payload)
    assert resp.status_code == 201, resp.text
    return resp.json()["id"]


def _chat(client, session_id: str, content: str) -> dict:
    resp = client.post(
        f"/api/agent/sessions/{session_id}/chat", json={"content": content}
    )
    assert resp.status_code == 200, resp.text
    return resp.json()


def _make_project(db, name: str = "RS1 短剧项目") -> Project:
    now = datetime.now()
    project = Project(
        id=ids.project_id(),
        name=name,
        aspect_ratio="9:16",
        creation_type="novel",
        status="draft",
        created_at=now,
        updated_at=now,
    )
    db.add(project)
    db.commit()
    return project


def _music_card(db, session_id: str) -> AgentConfirmation:
    from app.services.chat import music_handler as mh

    card = mh.create_music_confirmation(
        db,
        session_id,
        target_type=mh.TARGET_LYRICS,
        confirmation_type=mh.TYPE_LYRICS_REVIEW,
        question="请确认这份歌词是否可以？",
        args={"topic": "夏天", "lyrics": "[主歌]\n夏天的风"},
    )
    db.commit()
    return card


def _stage_of(db, session_id: str) -> str:
    from app.services import video_workflow as vw

    db.expire_all()
    return vw.get_workflow_state(db.get(AgentSession, session_id)).get("stage") or vw.STAGE_IDLE


def _music_state_of(db, session_id: str) -> dict:
    from app.services.chat import music_handler as mh

    db.expire_all()
    return mh.get_music_state(db.get(AgentSession, session_id))


# --- 1. ask_style 非答复放行 + 取消 + 重新发起 ---

def test_query_during_ask_style_passes_through_then_cancel_and_restart(
    client, db, stub_llm
):
    from app.services import video_workflow as vw

    sid = _new_session(client)
    s = db.get(AgentSession, sid)
    vw.set_workflow_state(
        db, s, {"stage": vw.STAGE_ASK_STYLE, "project_name": "小马过河"}
    )

    body = _chat(client, sid, "查一下第3镜进度")
    content = body["assistant_message"]["content"]
    assert "还需要确认以下信息" not in content
    assert "小马过河" in content
    assert "取消" in content
    assert _stage_of(db, sid) == vw.STAGE_ASK_STYLE

    cancelled = _chat(client, sid, "取消")
    assert "已退出" in cancelled["assistant_message"]["content"]
    assert _stage_of(db, sid) in (None, vw.STAGE_IDLE)

    restarted = _chat(client, sid, "做个龟兔赛跑的视频")
    assert "开始制作『龟兔赛跑』" in restarted["assistant_message"]["content"]
    db.expire_all()
    state = vw.get_workflow_state(db.get(AgentSession, sid))
    assert state.get("stage") == vw.STAGE_ASK_STYLE
    assert state.get("project_name") == "龟兔赛跑"


# --- 2. STAGE_SCRIPT_GENERATING 不可答但可取消 ---

def test_script_generating_is_unanswerable_and_cancel_returns_idle(
    client, db, stub_llm
):
    from app.services import video_workflow as vw

    sid = _new_session(client)
    s = db.get(AgentSession, sid)
    vw.set_workflow_state(
        db, s, {"stage": vw.STAGE_SCRIPT_GENERATING, "project_name": "小马过河"}
    )

    body = _chat(client, sid, "可以")
    content = body["assistant_message"]["content"]
    assert "正在生成" in content
    assert "还需要确认以下信息" not in content
    assert _stage_of(db, sid) == vw.STAGE_SCRIPT_GENERATING

    cancelled = _chat(client, sid, "取消")
    assert "已退出" in cancelled["assistant_message"]["content"]
    assert _stage_of(db, sid) in (None, vw.STAGE_IDLE)


# --- 3. 超 TTL 自动过期 ---

def test_stale_workflow_does_not_block_and_explains_expired(client, db, stub_llm):
    from app.services import video_workflow as vw

    sid = _new_session(client)
    s = db.get(AgentSession, sid)
    vw.set_workflow_state(
        db, s, {"stage": vw.STAGE_ASK_STYLE, "project_name": "小马过河"}
    )
    old_ts = (datetime.now() - timedelta(hours=30)).isoformat(timespec="seconds")
    raw = dict(s.workflow_state or {})
    raw["drama"] = {**dict(raw.get("drama") or {}), "_updated_at": old_ts}
    raw["_updated_at"] = old_ts
    s.workflow_state = raw
    db.commit()

    body = _chat(client, sid, "查一下第3镜进度")
    content = body["assistant_message"]["content"]
    assert "小马过河" in content
    assert "已过期" in content
    assert "已自动结束" in content
    assert "还需要确认以下信息" not in content
    assert _stage_of(db, sid) in (None, vw.STAGE_IDLE)


def test_stale_music_state_clears_and_explains_expired(client, db, stub_llm):
    from app.services import video_workflow as vw
    from app.services.chat import music_handler as mh

    sid = _new_session(client)
    s = db.get(AgentSession, sid)
    vw.set_focus_domain(db, s, "music", commit=False)
    mh.set_music_state(db, s, {"stage": mh.STAGE_LYRICS_REVIEW})
    old_ts = (datetime.now() - timedelta(hours=30)).isoformat(timespec="seconds")
    raw = dict(s.workflow_state or {})
    raw["music"] = {**dict(raw.get("music") or {}), "_updated_at": old_ts}
    s.workflow_state = raw
    db.commit()

    body = _chat(client, sid, "取消")
    content = body["assistant_message"]["content"]
    payload = body["assistant_message"]["payload"] or {}
    assert "上一段音乐制作" in content
    assert "已过期" in content
    assert "已自动结束" in content
    assert payload.get("route_action") == "music_stage_expired"
    assert payload.get("domain") == "music"
    assert _music_state_of(db, sid).get("stage") in (None, mh.STAGE_IDLE)


# --- 4 & 5. 多挂起项列清单 / 取消全部；带对象锚点不误取消 ---

def test_multi_pending_cancel_lists_then_cancel_all(client, db, stub_llm):
    from app.services import review_confirmation as rc
    from app.services import video_workflow as vw
    from app.services.chat import music_handler as mh
    from app.services.chat.pending import pending_registry

    project = _make_project(db)
    sid = _new_session(client, project_id=project.id)
    s = db.get(AgentSession, sid)
    card = rc.create_script_review(
        db,
        session_id=sid,
        project_id=project.id,
        question="请确认这份剧本是否可以？",
        target_version=1,
    )
    card_id = str(card.id)
    mh.set_music_state(db, s, {"stage": mh.STAGE_LYRICS_REVIEW})
    db.commit()

    items = pending_registry.list(db, sid)
    assert len(items) == 2
    db.rollback()

    body = _chat(client, sid, "取消")
    content = body["assistant_message"]["content"]
    payload = body["assistant_message"]["payload"] or {}
    assert "当前有多个挂起事项" in content
    assert "剧本第 1 版" in content
    assert "歌词确认阶段" in content
    assert payload.get("route_action") == "pending_cancel_clarify"
    assert payload.get("pending_count") == 2
    # 澄清时两项都还没被取消
    assert len(pending_registry.list(db, sid)) == 2
    db.rollback()
    assert _music_state_of(db, sid).get("stage") == mh.STAGE_LYRICS_REVIEW

    cancelled = _chat(client, sid, "取消全部")
    cancel_payload = cancelled["assistant_message"]["payload"] or {}
    assert "已取消全部挂起事项" in cancelled["assistant_message"]["content"]
    assert cancel_payload.get("route_action") == "pending_cancel_all"
    assert cancel_payload.get("pending_count") == 2

    db.expire_all()
    card_row = db.get(AgentConfirmation, card_id)
    assert card_row.status == rc.STATUS_CANCELLED
    assert rc.get_pending(db, sid) is None
    assert _music_state_of(db, sid).get("stage") in (None, mh.STAGE_IDLE)
    assert _stage_of(db, sid) in (None, vw.STAGE_IDLE)


def test_cancel_with_target_is_not_general_cancel(client, db, stub_llm):
    from app.services import video_workflow as vw

    sid = _new_session(client)
    s = db.get(AgentSession, sid)
    vw.set_workflow_state(
        db, s, {"stage": vw.STAGE_ASK_STYLE, "project_name": "小马过河"}
    )

    body = _chat(client, sid, "取消第3镜的生成")
    content = body["assistant_message"]["content"]
    assert "已退出" not in content
    payload = body["assistant_message"]["payload"] or {}
    assert payload.get("workflow") != "cancelled"
    assert _stage_of(db, sid) == vw.STAGE_ASK_STYLE


# --- 6. 去重规则 ---

@pytest.mark.parametrize("cancel_text", ["不用了，取消吧", "取消"])
def test_single_music_card_plus_stage_dedupes_and_cancels_directly(
    client, db, stub_llm, cancel_text
):
    from app.services import review_confirmation as rc
    from app.services.chat import music_handler as mh
    from app.services.chat.pending import pending_registry

    sid = _new_session(client)
    s = db.get(AgentSession, sid)
    card = _music_card(db, sid)
    card_id = str(card.id)
    mh.set_music_state(db, s, {"stage": mh.STAGE_LYRICS_REVIEW})
    db.commit()

    items = pending_registry.list(db, sid)
    assert len(items) == 1
    assert items[0].kind == "confirmation"
    assert items[0].domain == "music"
    db.rollback()

    body = _chat(client, sid, cancel_text)
    content = body["assistant_message"]["content"]
    payload = body["assistant_message"]["payload"] or {}
    assert "当前有多个挂起事项" not in content
    assert payload.get("route_action") == "confirmation_resolved"
    assert payload.get("domain") == "music"
    assert payload.get("music_stage") == mh.STAGE_IDLE

    db.expire_all()
    assert db.get(AgentConfirmation, card_id).status == rc.STATUS_CANCELLED
    assert _music_state_of(db, sid).get("stage") in (None, mh.STAGE_IDLE)


def test_script_draft_stage_plus_script_card_counts_once(client, db, stub_llm):
    from app.services import review_confirmation as rc
    from app.services import video_workflow as vw
    from app.services.chat.pending import pending_registry

    project = _make_project(db)
    sid = _new_session(client, project_id=project.id)
    s = db.get(AgentSession, sid)
    vw.set_workflow_state(
        db,
        s,
        {
            "stage": vw.STAGE_SCRIPT_DRAFT,
            "project_id": project.id,
            "project_name": project.name,
        },
    )
    card = rc.create_script_review(
        db,
        session_id=sid,
        project_id=project.id,
        question="请确认这份剧本是否可以？",
        target_version=1,
    )
    card_id = str(card.id)
    db.commit()

    items = pending_registry.list(db, sid)
    assert len(items) == 1
    assert items[0].kind == "confirmation"
    assert items[0].label == "剧本第 1 版"
    hint = rc.build_pending_hint(db, sid, domain="drama") or ""
    assert "剧本第 1 版" in hint
    db.rollback()

    body = _chat(client, sid, "取消")
    content = body["assistant_message"]["content"]
    payload = body["assistant_message"]["payload"] or {}
    assert "当前有多个挂起事项" not in content
    assert payload.get("route_action") == "confirmation_resolved"
    assert payload.get("domain") == "drama"

    db.expire_all()
    assert db.get(AgentConfirmation, card_id).status == rc.STATUS_CANCELLED
    # 取消剧本确认卡后，script_draft / wait_revision 阶段一并退出
    assert _stage_of(db, sid) in (None, vw.STAGE_IDLE)


def test_running_lyrics_task_plus_card_dedupes_and_cancels_task(client, db, stub_llm):
    from app.services import review_confirmation as rc
    from app.services.chat import music_handler as mh
    from app.services.chat.pending import pending_registry

    sid = _new_session(client)
    s = db.get(AgentSession, sid)
    task = mh._create_lyrics_task(db, s, topic="夏天", brief={})
    task_id = task.id
    card = _music_card(db, sid)
    card_id = str(card.id)
    db.commit()

    items = pending_registry.list(db, sid)
    assert len(items) == 1
    assert items[0].kind == "music_stage"
    assert items[0].answerable is False
    assert items[0].ref.get("running_task_id") == task_id
    db.rollback()

    body = _chat(client, sid, "取消")
    payload = body["assistant_message"]["payload"] or {}
    assert "已取消当前的写歌词任务" in body["assistant_message"]["content"]
    assert payload.get("route_action") == "music_lyrics_cancelled"
    assert payload.get("domain") == "music"

    db.expire_all()
    assert db.get(Task, task_id).status == "cancelled"
    assert db.get(AgentConfirmation, card_id).status == rc.STATUS_CANCELLED
    assert rc.get_pending(db, sid) is None
    assert _music_state_of(db, sid).get("stage") in (None, mh.STAGE_IDLE)


# --- 7. build_pending_hint 基于 PendingRegistry 覆盖多类挂起事项 ---

def test_build_pending_hint_lists_video_and_music_items(client, db):
    from app.services import review_confirmation as rc
    from app.services import video_workflow as vw
    from app.services.chat import music_handler as mh

    sid = _new_session(client)
    s = db.get(AgentSession, sid)
    vw.set_workflow_state(
        db, s, {"stage": vw.STAGE_ASK_STYLE, "project_name": "小马过河"}
    )
    mh.set_music_state(db, s, {"stage": mh.STAGE_LYRICS_REVIEW})
    db.commit()

    hint = rc.build_pending_hint(db, sid) or ""
    assert "小马过河" in hint
    assert "歌词确认阶段" in hint
    assert "当前共有 2 个挂起事项" in hint

    music_only = rc.build_pending_hint(db, sid, domain="music") or ""
    assert "歌词确认阶段" in music_only
    assert "小马过河" not in music_only

    drama_only = rc.build_pending_hint(db, sid, domain="drama") or ""
    assert "小马过河" in drama_only
    assert "歌词确认阶段" not in drama_only


def test_pending_registry_covers_review_gate_goal(client, db):
    from app.models.agent import AgentGoal, AgentPlan, AgentPlanStep
    from app.services import review_confirmation as rc
    from app.services.chat.pending import pending_registry

    sid = _new_session(client)
    now = datetime.now()
    goal_id = ids.agent_goal_id()
    plan_id = ids.agent_plan_id()
    step_id = ids.agent_plan_step_id()
    db.add(
        AgentGoal(
            id=goal_id,
            session_id=sid,
            description="短剧资产审核",
            goal_type="user_request",
            status="active",
            created_at=now,
            updated_at=now,
        )
    )
    db.add(
        AgentPlan(
            id=plan_id,
            goal_id=goal_id,
            revision=1,
            plan_json={},
            status="active",
            created_at=now,
            updated_at=now,
        )
    )
    db.add(
        AgentPlanStep(
            id=step_id,
            task_id=ids.task_id(),
            plan_id=plan_id,
            step_index=0,
            step_type="review_gate",
            args={"stage": "分镜审核"},
            status="waiting_approval",
            created_at=now,
            updated_at=now,
        )
    )
    db.commit()

    items = pending_registry.list(db, sid)
    assert len(items) == 1
    assert items[0].kind == "review_gate"
    assert items[0].label == "资产审核（分镜审核）"
    hint = rc.build_pending_hint(db, sid, domain="drama") or ""
    assert "资产审核（分镜审核）" in hint
    db.rollback()

    result = pending_registry.cancel(db, db.get(AgentSession, sid), sid, items[0])
    db.commit()
    assert result.payload.get("route_action") == "review_gate_cancelled"
    assert result.payload.get("cancelled") is True
    assert db.get(AgentGoal, goal_id).status == "cancelled"
