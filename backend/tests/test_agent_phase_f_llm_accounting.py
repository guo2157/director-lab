"""F1 LLM 调用计量测试。
全部测试不依赖数据库（纯函数 + contextvars）。
"""
from __future__ import annotations
import pytest
from app.services.llm_accounting import (
    check_llm_budget,
    drain_pending,
    get_active_goal,
    get_goal_usage,
    record_llm_call,
    reset_goal_usage,
    set_active_goal,
)


class TestF1ContextVars:
    """contextvars 绑定与隔离。"""

    def test_set_and_get_active_goal(self):
        token = set_active_goal("goal-a")
        try:
            assert get_active_goal() == "goal-a"
        finally:
            set_active_goal(None)

    def test_default_is_none(self):
        # 默认无活跃 Goal（不调用 set_active_goal）
        # contextvars 在测试间不自动漂移（pytest 不会 fork）
        token = set_active_goal(None)
        assert get_active_goal() is None

    def test_goal_isolation(self):
        """切换 Goal 后计数不交叉。"""
        token1 = set_active_goal("goal-1")
        record_llm_call(prompt_tokens=10)
        token2 = set_active_goal("goal-2")
        record_llm_call(prompt_tokens=20)
        set_active_goal(None)

        u1 = get_goal_usage("goal-1")
        u2 = get_goal_usage("goal-2")
        assert u1.llm_calls == 1
        assert u1.prompt_tokens == 10
        assert u2.llm_calls == 1
        assert u2.prompt_tokens == 20

        reset_goal_usage("goal-1")
        reset_goal_usage("goal-2")


class TestF1RecordAndQuery:
    """record_llm_call 写入与 get_goal_usage 查询。"""

    def test_record_increments_counters(self):
        gid = "goal-increment"
        record_llm_call(goal_id=gid, prompt_tokens=100, completion_tokens=50)
        u = get_goal_usage(gid)
        assert u.llm_calls == 1
        assert u.prompt_tokens == 100
        assert u.completion_tokens == 50
        reset_goal_usage(gid)

    def test_multiple_calls_accumulate(self):
        gid = "goal-accum"
        for _ in range(3):
            record_llm_call(goal_id=gid, prompt_tokens=30, completion_tokens=10)
        u = get_goal_usage(gid)
        assert u.llm_calls == 3
        assert u.prompt_tokens == 90
        assert u.completion_tokens == 30
        reset_goal_usage(gid)

    def test_no_goal_id_skips_record(self):
        """goal_id 为 None 时不记录。"""
        token = set_active_goal(None)
        try:
            record_llm_call(prompt_tokens=50)
            u = get_goal_usage("nonexistent")
            assert u.llm_calls == 0
        finally:
            pass

    def test_default_goal_returns_empty_usage(self):
        u = get_goal_usage("no-such-goal")
        assert u.llm_calls == 0
        assert u.prompt_tokens == 0


class TestF1Budget:
    """LLM 预算检查。"""

    def test_under_budget_returns_none(self):
        gid = "goal-under"
        record_llm_call(goal_id=gid, prompt_tokens=10)
        result = check_llm_budget(gid, max_llm_calls=100)
        assert result is None
        reset_goal_usage(gid)

    def test_over_llm_calls_budget(self):
        gid = "goal-over-calls"
        for _ in range(5):
            record_llm_call(goal_id=gid)
        result = check_llm_budget(gid, max_llm_calls=5)
        assert result is not None
        assert "5/5" in result
        reset_goal_usage(gid)

    def test_over_llm_tokens_budget(self):
        gid = "goal-over-tokens"
        record_llm_call(goal_id=gid, prompt_tokens=6000, completion_tokens=5000)
        result = check_llm_budget(gid, max_llm_tokens=10000)
        assert result is not None
        assert "11000" in result
        reset_goal_usage(gid)


class TestF1Queue:
    """队列缓冲。"""

    def test_drain_pending_returns_and_clears(self):
        # 先清理旧数据
        drain_pending()
        gid = "goal-queue"
        record_llm_call(goal_id=gid, prompt_tokens=5, completion_tokens=1)
        batch = drain_pending()
        assert len(batch) == 1
        assert batch[0]["goal_id"] == gid
        assert batch[0]["prompt_tokens"] == 5
        # drain 后队列为空
        assert len(drain_pending()) == 0
        reset_goal_usage(gid)


class TestF1Reset:
    """reset_goal_usage 清理。"""

    def test_reset_clears_cache(self):
        gid = "goal-reset"
        record_llm_call(goal_id=gid, prompt_tokens=42)
        u = get_goal_usage(gid)
        assert u.llm_calls == 1
        reset_goal_usage(gid)
        u2 = get_goal_usage(gid)
        assert u2.llm_calls == 0


class TestF1AccountingHook:
    """_account_llm_call Hook 从 LLMResponseMeta.usage 提取 token。"""

    def test_extract_standard_usage_keys(self, monkeypatch):
        from app.integrations.llm import LLMResponseMeta, _account_llm_call
        meta = LLMResponseMeta(
            content="ok", model="gpt-4", max_tokens=200,
            usage={"prompt_tokens": 40, "completion_tokens": 15},
        )
        gid = "goal-extract"
        set_active_goal(gid)
        try:
            _account_llm_call(meta)
            u = get_goal_usage(gid)
            assert u.llm_calls == 1
            assert u.prompt_tokens == 40
            assert u.completion_tokens == 15
        finally:
            reset_goal_usage(gid)
            set_active_goal(None)

    def test_extract_input_output_tokens(self):
        from app.integrations.llm import LLMResponseMeta, _account_llm_call
        meta = LLMResponseMeta(
            content="ok", model="gpt-4", max_tokens=100,
            usage={"input_tokens": 20, "output_tokens": 8},
        )
        gid = "goal-alt"
        set_active_goal(gid)
        try:
            _account_llm_call(meta)
            u = get_goal_usage(gid)
            assert u.prompt_tokens == 20
            assert u.completion_tokens == 8
        finally:
            reset_goal_usage(gid)
            set_active_goal(None)

    def test_empty_usage_skips(self):
        from app.integrations.llm import LLMResponseMeta, _account_llm_call
        meta = LLMResponseMeta(content="ok", model="gpt-4", max_tokens=100, usage={})
        gid = "goal-empty"
        set_active_goal(gid)
        try:
            _account_llm_call(meta)
            u = get_goal_usage(gid)
            assert u.llm_calls == 0
        finally:
            reset_goal_usage(gid)
            set_active_goal(None)

    def test_non_dict_usage_skips(self):
        from app.integrations.llm import LLMResponseMeta, _account_llm_call
        meta = LLMResponseMeta(
            content="ok", model="gpt-4", max_tokens=100,
            usage="not-a-dict",  # type: ignore
        )
        gid = "goal-bad"
        set_active_goal(gid)
        try:
            _account_llm_call(meta)
            u = get_goal_usage(gid)
            assert u.llm_calls == 0
        finally:
            reset_goal_usage(gid)
            set_active_goal(None)
