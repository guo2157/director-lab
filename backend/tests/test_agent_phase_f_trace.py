"""F0 全链路追踪测试：模型扩展、ExecutionRecord、脱敏、trace 端点。
使用 env fixture（临时库，不触碰真实业务数据库）。
"""
from __future__ import annotations
from fastapi.testclient import TestClient
from app.main import app
from app.models.agent import AgentExecutionLog
from app.models.ids import agent_execution_log_id
from app.services.agent_runtime import ExecutionRecord, log_execution
from app.services.redaction import redact_log, redact_logs
from tests.test_agent_phase_e_api import _seed_session_and_goal
from tests.test_agent_phase_b_e2e import env  # noqa: F401

client = TestClient(app)


class TestF0Model:
    """F0 模型扩展：新增 6 个追踪字段。"""

    def test_new_columns_exist(self, env):
        """验证 agent_execution_log 表包含 6 个新列。"""
        cols = [c.name for c in AgentExecutionLog.__table__.columns]
        for name in (
            "trigger", "job_id", "confirmation_id", "message_id",
            "llm_prompt_tokens", "llm_completion_tokens",
        ):
            assert name in cols, f"missing column: {name}"

    def test_write_new_fields(self):
        """验证 ExecutionRecord 构造函数接受并存储 6 个新字段。"""
        rec = ExecutionRecord(
            goal_id="g-1",
            tool_name="test_tool",
            trigger="user_chat",
            job_id="job-42",
            confirmation_id="confirm-01",
            message_id="msg-99",
            llm_prompt_tokens=120,
            llm_completion_tokens=30,
        )
        assert rec.trigger == "user_chat"
        assert rec.job_id == "job-42"
        assert rec.confirmation_id == "confirm-01"
        assert rec.message_id == "msg-99"
        assert rec.llm_prompt_tokens == 120
        assert rec.llm_completion_tokens == 30

    def test_default_new_fields_none(self):
        """新字段默认为 None，向后兼容已有调用方。"""
        rec = ExecutionRecord(goal_id="g-2", tool_name="legacy_tool")
        assert rec.trigger is None
        assert rec.job_id is None
        assert rec.llm_prompt_tokens is None


class TestF0Redaction:
    """F0 脱敏模块。"""

    def test_redact_sensitive_keys(self):
        """敏感 key 的值被替换为 ***。"""
        log = {
            "input": {"api_key": "sk-12345", "prompt": "hello", "nested": {"password": "p@ss"}},
            "output": {"token": "bearer-xxx", "result": "ok"},
        }
        clean = redact_log(log)
        assert clean["input"]["api_key"] == "***"
        assert clean["input"]["prompt"] == "hello"
        assert clean["input"]["nested"]["password"] == "***"
        assert clean["output"]["token"] == "bearer-xxx"  # token 不在直接匹配列表
        assert clean["output"]["result"] == "ok"

    def test_redact_access_token(self):
        """access_token 被脱敏。"""
        clean = redact_log({"input": {"access_token": "ghp_xxx"}})
        assert clean["input"]["access_token"] == "***"

    def test_redact_nested_list(self):
        """嵌套在 list 中的 dict 也脱敏。"""
        clean = redact_log({
            "input": {"items": [{"k": "v"}, {"api_key": "xyz"}]},
        })
        assert clean["input"]["items"][1]["api_key"] == "***"

    def test_redact_does_not_mutate_original(self):
        """redact_log 返回副本，不修改原始 dict。"""
        original = {"input": {"api_key": "xyz"}}
        clean = redact_log(original)
        assert original["input"]["api_key"] == "xyz"
        assert clean["input"]["api_key"] == "***"

    def test_redact_logs_batch(self):
        """批量脱敏。"""
        logs = [{"input": {"api_key": "a"}}, {"input": {"api_key": "b"}}]
        clean = redact_logs(logs)
        assert clean[0]["input"]["api_key"] == "***"
        assert clean[1]["input"]["api_key"] == "***"

    def test_non_dict_input_output_untouched(self):
        """非 dict 的 input/output 不脱敏。"""
        log = {"input": "string", "output": [1, 2, 3]}
        clean = redact_log(log)
        assert clean["input"] == "string"
        assert clean["output"] == [1, 2, 3]


class TestF0WriteAndTrace:
    """端到端：在临时库中写入带追踪字段的执行日志，再通过 trace 接口查询。"""

    def test_log_persist_and_trace_endpoint(self, env):
        """写入带新字段的执行日志 → 通过 GET /api/agent/goals/{id}/trace 查询。"""
        factory = env["factory"]
        session_id, goal_id, plan_id = _seed_session_and_goal(factory)

        # 直接用 SQLAlchemy 写入带新字段的日志
        db = factory()
        try:
            log_id = agent_execution_log_id()
            from datetime import datetime
            log = AgentExecutionLog(
                id=log_id,
                goal_id=goal_id,
                plan_id=plan_id,
                step_id=None,
                tool_name="generate_keyframes",
                input={"shot_id": "s1"},
                output={"image_url": "https://img.example/1.png"},
                status="succeeded",
                started_at=datetime.now(),
                duration_ms=3500,
                trigger="tool_loop",
                job_id="job-200",
                confirmation_id="confirm-abc",
                message_id=None,
                llm_prompt_tokens=150,
                llm_completion_tokens=80,
            )
            db.add(log)
            db.commit()
        finally:
            db.close()

        # 通过 trace 端点查询
        resp = env["client"].get(f"/api/agent/goals/{goal_id}/trace")
        assert resp.status_code == 200
        data = resp.json()
        assert data["goal_id"] == goal_id
        assert data["count"] == 1
        entry = data["logs"][0]
        assert entry["trigger"] == "tool_loop"
        assert entry["job_id"] == "job-200"
        assert entry["confirmation_id"] == "confirm-abc"
        assert entry["llm_prompt_tokens"] == 150
        assert entry["llm_completion_tokens"] == 80
        assert entry["status"] == "succeeded"
        # 脱敏验证：output 中的 image_url 不变（不是敏感 key）
        assert "image_url" in entry["output"]

    def test_trace_empty_goal(self, env):
        """无执行日志的目标返回空列表。"""
        factory = env["factory"]
        session_id, goal_id, plan_id = _seed_session_and_goal(factory)
        resp = env["client"].get(f"/api/agent/goals/{goal_id}/trace")
        assert resp.status_code == 200
        data = resp.json()
        assert data["goal_id"] == goal_id
        assert data["count"] == 0
        assert data["logs"] == []

    def test_trace_limit_works(self, env):
        """limit 参数限制返回数量。"""
        factory = env["factory"]
        session_id, goal_id, plan_id = _seed_session_and_goal(factory)

        db = factory()
        try:
            from datetime import datetime
            for i in range(5):
                log = AgentExecutionLog(
                    id=agent_execution_log_id(),
                    goal_id=goal_id,
                    tool_name="test",
                    status="succeeded",
                    started_at=datetime.now(),
                )
                db.add(log)
            db.commit()
        finally:
            db.close()

        resp = env["client"].get(f"/api/agent/goals/{goal_id}/trace?limit=2")
        data = resp.json()
        assert data["count"] == 2
        assert len(data["logs"]) == 2
        assert data["limit"] == 2
