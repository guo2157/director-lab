"""R7：同一 Goal 同时只允许一个活动 Runtime tick（v2 聊天同步入口）。

不加新表：进程内单飞集合 + 进入前复核 Goal.status 与 active plan 步骤游标。
"""
from __future__ import annotations

import threading
import time
from types import SimpleNamespace

import pytest
from sqlalchemy.orm import sessionmaker

import app.core.database as db_mod
from app.api.v1 import agent as agent_mod
from app.models import AgentGoal, AgentPlan, AgentPlanStep, Base


def _engine(tmp_path):
    engine = db_mod.make_engine(f"sqlite:///{tmp_path / 'tick_single_entry.db'}")
    Base.metadata.create_all(engine)
    return engine


def _make_goal(db, goal_id: str, status: str = "active", step_status: str = "pending"):
    goal = AgentGoal(
        id=goal_id,
        session_id="ags_tick_test",
        description="测试 Goal",
        status=status,
    )
    plan = AgentPlan(
        id="pln_tick_test",
        goal_id=goal_id,
        revision=1,
        plan_json={"steps": []},
        status="active",
    )
    step = AgentPlanStep(
        id="aps_tick_test",
        task_id="agt_tick_test",
        plan_id=plan.id,
        step_index=0,
        step_type="reply",
        status=step_status,
    )
    db.add_all([goal, plan, step])
    db.commit()
    return goal_id


def test_runtime_goal_cursor_reads_status_and_plan_step_cursor(tmp_path):
    engine = _engine(tmp_path)
    Session = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    db = Session()
    try:
        goal_id = _make_goal(db, "agl_cursor_test")
        status, plan_id, cursor = agent_mod._runtime_goal_cursor(db, goal_id)
        assert status == "active"
        assert plan_id == "pln_tick_test"
        assert cursor == ((0, "pending"),)
    finally:
        db.close()
        engine.dispose()


def test_chat_runtime_tick_skips_non_active_goal(tmp_path, monkeypatch):
    engine = _engine(tmp_path)
    Session = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    db = Session()
    calls: list[str] = []
    monkeypatch.setattr(
        "app.services.agent_runtime.tick",
        lambda client, goal_id, **kw: calls.append(goal_id) or "ticked",
    )
    try:
        goal_id = _make_goal(db, "agl_paused_test", status="paused")
        assert agent_mod._chat_runtime_tick(db, goal_id) is None
        assert calls == []
    finally:
        db.close()
        engine.dispose()


def test_chat_runtime_tick_single_flight_per_goal(tmp_path, monkeypatch):
    engine = _engine(tmp_path)
    Session = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    db1 = Session()
    db2 = Session()
    entered = threading.Event()
    release = threading.Event()
    calls: list[str] = []

    def fake_tick(client, goal_id, **kwargs):
        calls.append(goal_id)
        entered.set()
        assert release.wait(5), "测试等待 fake tick 释放超时"
        return SimpleNamespace(goal_id=goal_id, ticked=True)

    monkeypatch.setattr("app.services.agent_runtime.tick", fake_tick)
    results: list[object] = []
    errors: list[BaseException] = []

    try:
        goal_id = _make_goal(db1, "agl_concurrent_test")

        def _first():
            try:
                results.append(agent_mod._chat_runtime_tick(db1, goal_id))
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)

        t = threading.Thread(target=_first)
        t.start()
        assert entered.wait(5), "首个 tick 未进入"
        # 同一 Goal 的第二个请求在第一个 tick 进行期间必须直接让出
        second = agent_mod._chat_runtime_tick(db2, goal_id)
        assert second is None
        assert calls == [goal_id]
        release.set()
        t.join(timeout=5)
        assert not t.is_alive()
        assert not errors
        assert len(results) == 1 and getattr(results[0], "ticked", False) is True
        assert calls == [goal_id]
    finally:
        release.set()
        db1.close()
        db2.close()
        engine.dispose()


def test_chat_runtime_tick_rechecks_goal_status_after_lock(tmp_path, monkeypatch):
    engine = _engine(tmp_path)
    Session = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    db = Session()
    calls: list[str] = []
    monkeypatch.setattr(
        "app.services.agent_runtime.tick",
        lambda client, goal_id, **kw: calls.append(goal_id) or "ticked",
    )
    try:
        goal_id = _make_goal(db, "agl_recheck_test")
        # 第一次读取为 active，加锁后复核发现已被并发请求推进为 completed
        reads = iter(
            [
                ("active", "pln_tick_test", ((0, "pending"),)),
                ("completed", "pln_tick_test", ((0, "succeeded"),)),
            ]
        )
        monkeypatch.setattr(
            agent_mod,
            "_runtime_goal_cursor",
            lambda _db, _goal_id: next(reads),
        )
        assert agent_mod._chat_runtime_tick(db, goal_id) is None
        assert calls == []
    finally:
        db.close()
        engine.dispose()


def test_chat_runtime_tick_rechecks_plan_cursor_after_lock(tmp_path, monkeypatch):
    engine = _engine(tmp_path)
    Session = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    db = Session()
    calls: list[str] = []
    monkeypatch.setattr(
        "app.services.agent_runtime.tick",
        lambda client, goal_id, **kw: calls.append(goal_id) or "ticked",
    )
    try:
        goal_id = _make_goal(db, "agl_cursor_guard_test")
        reads = iter(
            [
                ("active", "pln_tick_test", ((0, "pending"),)),
                ("active", "pln_tick_test", ((0, "succeeded"),)),
            ]
        )
        monkeypatch.setattr(
            agent_mod,
            "_runtime_goal_cursor",
            lambda _db, _goal_id: next(reads),
        )
        assert agent_mod._chat_runtime_tick(db, goal_id) is None
        assert calls == []
    finally:
        db.close()
        engine.dispose()


def test_chat_runtime_tick_releases_inflight_after_exception(tmp_path, monkeypatch):
    engine = _engine(tmp_path)
    Session = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    db = Session()
    seq = {"n": 0}

    def flaky_tick(client, goal_id, **kwargs):
        seq["n"] += 1
        if seq["n"] == 1:
            raise RuntimeError("boom")
        return "ok"

    monkeypatch.setattr("app.services.agent_runtime.tick", flaky_tick)
    try:
        goal_id = _make_goal(db, "agl_exc_test")
        with pytest.raises(RuntimeError):
            agent_mod._chat_runtime_tick(db, goal_id)
        time.sleep(0.01)
        assert agent_mod._chat_runtime_tick(db, goal_id) == "ok"
        assert goal_id not in agent_mod._RUNTIME_TICK_INFLIGHT
    finally:
        db.close()
        engine.dispose()


def test_chat_runtime_loop_start_single_flight_per_session(monkeypatch):
    """同一会话并发进入 _chat_runtime_loop_start 时只允许一个 runner 执行。"""
    entered = threading.Event()
    release = threading.Event()
    calls: list[str] = []
    monkeypatch.setattr(
        "app.services.goal_manager.get_active_goal",
        lambda _db, _sid: None,
    )

    def runner():
        calls.append("runner")
        entered.set()
        assert release.wait(5), "测试等待 runner 释放超时"
        return "ran"

    fake_db = SimpleNamespace(commit=lambda: None)
    results: list[object] = []

    def _first():
        results.append(agent_mod._chat_runtime_loop_start(fake_db, "ags_loop_test", runner, None))

    t = threading.Thread(target=_first)
    t.start()
    try:
        assert entered.wait(5), "runner 未进入"
        assert agent_mod._chat_runtime_loop_start(fake_db, "ags_loop_test", runner, None) is None
        assert calls == ["runner"]
    finally:
        release.set()
        t.join(timeout=5)
    assert not t.is_alive()
    assert results == ["ran"]
    assert "loop:ags_loop_test" not in agent_mod._RUNTIME_TICK_INFLIGHT


def test_chat_runtime_loop_start_reuses_active_goal_tick(monkeypatch):
    """已有 active Goal 且 plan 步骤游标未完成时复用 tick_fn，不重跑 runner。"""
    from types import SimpleNamespace as NS

    monkeypatch.setattr(
        "app.services.goal_manager.get_active_goal",
        lambda _db, _sid: NS(goal_id="agl_loop_reuse"),
    )
    monkeypatch.setattr(
        agent_mod,
        "_runtime_goal_cursor",
        lambda _db, _goal_id: ("active", "pln_loop", ((0, "pending"),)),
    )
    commits: list[str] = []
    fake_db = SimpleNamespace(commit=lambda: commits.append("commit"))
    tick_calls: list[str] = []

    def tick_fn(db, goal_id):
        tick_calls.append(goal_id)
        return "ticked"

    def runner():
        raise AssertionError("已有 active Goal 游标未完成时不应重跑 runner")

    assert agent_mod._chat_runtime_loop_start(fake_db, "ags_loop_reuse", runner, tick_fn) == "ticked"
    assert tick_calls == ["agl_loop_reuse"]
    assert commits == ["commit"]
    assert "loop:ags_loop_reuse" not in agent_mod._RUNTIME_TICK_INFLIGHT
