"""Phase F F5：GoalSpec 目标解析评测集（CI 版本）。

- 评测用例：tests/eval/goal_spec_cases.yaml（同一份文件供 live 脚本使用）
- 规则路径逐条断言：非 llm 用例强制禁止调用 LLM（_make_llm_client 直接抛错）
- LLM 路径固定 mock 返回：只测 JSON 校验、置信度/阶段/范围校验与澄清分支
  （不联网、不涉及真实模型质量；真实模型评测见 scripts/eval_goal_spec_live.py，不在 CI 运行）
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest
import yaml

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("DLAB_TESTING", "1")

from app.integrations.llm import LLMError  # noqa: E402
from app.services import goal_spec as gs  # noqa: E402
from app.services.goal_spec import (  # noqa: E402
    Clarification,
    GoalSpec,
    is_continue_request,
    parse_goal_spec,
)
from tests.agent_runtime_fixtures import mk_project  # noqa: E402

CASES_PATH = Path(__file__).resolve().parent / "eval" / "goal_spec_cases.yaml"
CASES = yaml.safe_load(CASES_PATH.read_text(encoding="utf-8"))["cases"]


class _Intent:
    """最小 IntentResult 替身（只用 intent / subcategory / entities）。"""

    def __init__(self, name: str = "generate_request", subcategory: str = "", entities=None):
        self.intent = name
        self.subcategory = subcategory or ""
        self.entities = entities or {}


def _build_intent(raw) -> _Intent:
    if isinstance(raw, dict):
        return _Intent(
            raw.get("name", "generate_request"),
            raw.get("subcategory", ""),
            raw.get("entities") or {},
        )
    return _Intent(raw or "generate_request")


class _FakeLLM:
    """固定返回给定 payload 的 LLM 客户端替身。"""

    def __init__(self, payload):
        self.payload = payload
        self.calls = 0

    def chat_json(self, system, user):
        self.calls += 1
        return self.payload


class _NoLLM:
    def chat_json(self, *args, **kwargs):
        raise LLMError("llm_unconfigured", "评测用例：LLM 不可用")


@pytest.fixture(scope="module")
def eval_env(tmp_path_factory):
    """模块级只读环境：用例只调用 parse_goal_spec（无写入），共用一个临时库与项目。"""
    from sqlalchemy.orm import sessionmaker

    from app.core.database import make_engine
    from app.models import Base

    db_path = tmp_path_factory.mktemp("f5_goal_eval") / "eval.db"
    engine = make_engine(f"sqlite:///{db_path}")
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)()
    project = mk_project(session, with_script=True, with_parse=True)
    session.commit()
    try:
        yield session, project
    finally:
        session.close()
        engine.dispose()


def _assert_goal(spec: GoalSpec, exp: dict) -> None:
    assert isinstance(spec, GoalSpec), f"期望 GoalSpec，实际 {spec!r}"
    if "target_stage" in exp:
        assert spec.target_stage == exp["target_stage"]
    if "allow_regenerate" in exp:
        assert spec.allow_regenerate is exp["allow_regenerate"]
    if "source" in exp:
        assert spec.source == exp["source"]
    if "stop_before" in exp:
        assert spec.stop_before == sorted(exp["stop_before"])
    if "budget_max_jobs" in exp:
        assert spec.budget is not None, "期望有 budget，实际为 None"
        assert spec.budget.max_jobs == exp["budget_max_jobs"]
    for key in ("episodes", "entity_types", "entity_ids", "shot_ids"):
        if key in exp:
            assert getattr(spec.scope, key) == exp[key], f"scope.{key} 不符"


# ── 用例集质量守卫 ──────────────────────────────────────────────────

def test_eval_set_has_at_least_80_cases():
    assert len(CASES) >= 80, f"F5 要求 ≥80 条，当前 {len(CASES)}"


def test_eval_set_ids_unique_and_groups_cover_required():
    ids = [c["id"] for c in CASES]
    assert len(ids) == len(set(ids)), "用例 id 重复"
    groups = {c.get("group") for c in CASES}
    required = {"colloquial", "typo", "multi_intent", "negation", "reference", "overreach"}
    assert required <= groups, f"缺少必需分组：{sorted(required - groups)}"


def test_eval_set_expect_shape_valid():
    for c in CASES:
        exp = c.get("expect") or {}
        kind = exp.get("kind")
        assert kind in {"goal", "clarify", "not_goal", "continue"}, c["id"]
        if kind == "goal":
            assert exp.get("target_stage"), f"{c['id']} 缺 target_stage"
        if kind == "clarify":
            assert exp.get("code"), f"{c['id']} 缺 code"
        if "llm_return" in c:
            assert c.get("llm") is True, f"{c['id']} 带 llm_return 必须标 llm: true"


# ── 规则路径：逐条断言且禁止调用 LLM ────────────────────────────────

_RULE_CASES = [c for c in CASES if not c.get("llm")]


@pytest.mark.parametrize("case", _RULE_CASES, ids=[c["id"] for c in _RULE_CASES])
def test_goal_eval_rule_path(case, eval_env, monkeypatch):
    db, project = eval_env
    exp = case["expect"]
    if exp["kind"] == "continue":
        # 连续语义不进入 GoalSpec 解析：只断言 continue 关键词命中
        assert is_continue_request(case["text"]) is True
        return

    def _forbidden():
        raise AssertionError(f"规则用例 {case['id']} 不应调用 LLM")

    monkeypatch.setattr(gs, "_make_llm_client", _forbidden)

    result = parse_goal_spec(
        db,
        content=case["text"],
        intent=_build_intent(case.get("intent")),
        project_id=project.id,
    )

    if exp["kind"] == "goal":
        _assert_goal(result, exp)
        assert result.source == "rules"
    elif exp["kind"] == "clarify":
        assert isinstance(result, Clarification), f"期望 Clarification，实际 {result!r}"
        assert result.code == exp["code"]
    else:
        assert result is None, f"期望不接管(None)，实际 {result!r}"


# ── LLM 路径：固定 mock 返回，只测校验与澄清逻辑 ────────────────────

_LLM_CASES = [c for c in CASES if c.get("llm")]


@pytest.mark.parametrize("case", _LLM_CASES, ids=[c["id"] for c in _LLM_CASES])
def test_goal_eval_llm_path(case, eval_env, monkeypatch):
    db, project = eval_env
    exp = case["expect"]
    if "llm_return" in case:
        fake = _FakeLLM(case["llm_return"])
        monkeypatch.setattr(gs, "_make_llm_client", lambda: fake)
    else:
        monkeypatch.setattr(gs, "_make_llm_client", lambda: _NoLLM())

    result = parse_goal_spec(
        db,
        content=case["text"],
        intent=_build_intent(case.get("intent")),
        project_id=project.id,
    )

    if exp["kind"] == "goal":
        _assert_goal(result, exp)
        assert result.source == "llm"
    elif exp["kind"] == "clarify":
        assert isinstance(result, Clarification), f"期望 Clarification，实际 {result!r}"
        assert result.code == exp["code"]
    else:  # pragma: no cover - 当前 YAML 的 llm 用例只有 goal/clarify
        pytest.fail(f"未支持的 llm 用例期望类型: {exp['kind']}")
