"""F2 Agent 运行统计测试。验证 GET /api/agent/metrics 返回 16 项指标结构。"""
from __future__ import annotations

from fastapi.testclient import TestClient
from app.main import app
from tests.test_agent_phase_b_e2e import env  # noqa: F401

client = TestClient(app)


class TestF2Metrics:
    """指标端点返回结构完整性。"""

    def test_metrics_endpoint_returns_200(self, env):
        """GET /api/agent/metrics 返回 200 与顶层键。"""
        resp = env["client"].get("/api/agent/metrics")
        assert resp.status_code == 200
        data = resp.json()
        for key in ("goals", "plans", "steps", "execution", "waiting"):
            assert key in data, f"missing key: {key}"

    def test_goals_section_structure(self, env):
        """goals 分组包含 total/active/by_lifecycle/created_last_24h 四字段。"""
        resp = env["client"].get("/api/agent/metrics")
        g = resp.json()["goals"]
        assert "total" in g
        assert "active" in g
        assert "by_lifecycle" in g
        assert isinstance(g["by_lifecycle"], dict)
        assert "created_last_24h" in g

    def test_plans_section_structure(self, env):
        """plans 分组包含 total/avg_revisions_per_goal。"""
        resp = env["client"].get("/api/agent/metrics")
        p = resp.json()["plans"]
        assert "total" in p
        assert "avg_revisions_per_goal" in p

    def test_steps_section_structure(self, env):
        """steps 分组包含 total/succeeded/failed/success_rate_pct/avg_steps_per_goal。"""
        resp = env["client"].get("/api/agent/metrics")
        s = resp.json()["steps"]
        assert "total" in s
        assert "succeeded" in s
        assert "failed" in s
        assert "success_rate_pct" in s
        assert "avg_steps_per_goal" in s

    def test_execution_section_structure(self, env):
        """execution 分组包含 total/avg_duration_ms/llm_calls_total/llm_*_sum/executed_last_24h。"""
        resp = env["client"].get("/api/agent/metrics")
        e = resp.json()["execution"]
        for key in (
            "total", "avg_duration_ms", "llm_calls_total",
            "llm_prompt_tokens_sum", "llm_completion_tokens_sum",
            "executed_last_24h",
        ):
            assert key in e, f"missing key: {key}"

    def test_waiting_section_structure(self, env):
        """waiting 分组包含 waiting_steps/approval_steps。"""
        resp = env["client"].get("/api/agent/metrics")
        w = resp.json()["waiting"]
        assert "waiting_steps" in w
        assert "approval_steps" in w

    def test_metrics_with_data(self, env):
        """在写入一些基础数据后，指标数字不再全为零。"""
        from app.models.agent import AgentGoal, AgentPlan, AgentPlanStep
        from app.models.ids import agent_goal_id, agent_plan_id, agent_plan_step_id
        from datetime import datetime
        from tests.test_agent_phase_e_api import _seed_session_and_goal

        factory = env["factory"]
        session_id, goal_id, plan_id = _seed_session_and_goal(factory)

        # 查询指标
        resp = env["client"].get("/api/agent/metrics")
        data = resp.json()
        # 目标至少 +1
        assert data["goals"]["total"] >= 1
        assert data["goals"]["active"] >= 1
        assert len(data["goals"]["by_lifecycle"]) >= 1
        # 计划至少 +1
        assert data["plans"]["total"] >= 1
        # 步骤至少 +3（_seed_session_and_goal 创建 3 个步骤）
        assert data["steps"]["total"] >= 3
