"""Phase C · C2 验收：GoalSpec 目标解析。

覆盖：
- 15+ 条中文规则用例（规则优先，不调 LLM）
- LLM 兜底：合法 JSON → source="llm"；非法 stage → Clarification
- scope 中的外部实体/镜头被拒绝
- 指纹在 scope 列表顺序不同时保持一致
- GoalSpec 持久化到 agent_goal.constraints["goal_spec"]
"""
from __future__ import annotations

from datetime import datetime

import pytest

from app.models import Character, Project, Scene, Shot, ids
from app.services.goal_spec import (
    Clarification,
    GoalBudgetSpec,
    GoalScope,
    GoalSpec,
    attach_goal_spec,
    compute_fingerprint,
    derive_target_stage,
    describe,
    goal_spec_of,
    parse_goal_spec,
    success_criteria_for,
)
from tests.agent_runtime_fixtures import mk_project


class _Intent:
    """最小 IntentResult 替身（只用到 intent / subcategory / entities）。"""

    def __init__(self, intent: str = "generate_request", subcategory: str = "", entities=None):
        self.intent = intent
        self.subcategory = subcategory
        self.entities = entities or {}


@pytest.fixture()
def project(db) -> Project:
    return mk_project(db, with_script=True, with_parse=True)


def _parse(db, project, content: str, intent=None):
    return parse_goal_spec(
        db,
        content=content,
        intent=intent or _Intent(),
        project_id=project.id,
    )


# ── 规则用例（参数化，全部不调 LLM）────────────────────────────────────

RULE_CASES = [
    # (用户原话, 期望 target_stage, 额外断言函数)
    ("把这个项目的分镜视频都做完", "clips", {}),
    ("生成全部分镜视频", "clips", {}),
    ("先生成角色和场景", "assets", {"entity_types": ["character", "scene"]}),
    ("把角色、场景、道具的资产都补齐", "assets", {"entity_types": ["character", "prop", "scene"]}),
    ("做到分镜图就行，视频先别动", "keyframes", {"stop_before": ["clips", "compose", "export"]}),
    ("重做第二集的分镜图", "keyframes", {"episodes": [2], "allow_regenerate": True}),
    ("合成第一集", "compose", {"episodes": [1]}),
    ("导出成片", "export", {}),
    ("把整条流程跑完，最后导出", "export", {}),
    ("解析一下剧本", "parse", {}),
    ("确认解析结果", "parse_confirm", {}),
    ("生成全部分镜图", "keyframes", {}),
    ("制作第三集的分镜视频", "clips", {"episodes": [3]}),
    ("把所有资产生成完再出分镜图", "keyframes", {}),
    ("重新生成全部关键帧", "keyframes", {"allow_regenerate": True}),
    ("这个项目所有镜头视频都生成一下", "clips", {}),
    ("全部合成成片", "compose", {}),
    ("最多 5 个任务，把分镜图出完", "keyframes", {"budget_max_jobs": 5}),
]


@pytest.mark.parametrize("content,stage,extra", RULE_CASES)
def test_rules_parse_goal_spec(db, project, content, stage, extra):
    spec = _parse(db, project, content)
    assert isinstance(spec, GoalSpec), f"{content} → {spec!r}"
    assert spec.target_stage == stage, f"{content} → {spec.target_stage}"
    assert spec.source == "rules"
    if "entity_types" in extra:
        assert spec.scope.entity_types == extra["entity_types"]
    if "episodes" in extra:
        assert spec.scope.episodes == extra["episodes"]
    if "allow_regenerate" in extra:
        assert spec.allow_regenerate is True
    if "stop_before" in extra:
        assert spec.stop_before == extra["stop_before"]
    if "budget_max_jobs" in extra:
        assert spec.budget is not None
        assert spec.budget.max_jobs == extra["budget_max_jobs"]


def test_rules_do_not_call_llm(db, project, monkeypatch):
    import app.services.goal_spec as mod

    def _boom():
        raise AssertionError("规则命中时不应调用 LLM")

    monkeypatch.setattr(mod, "_make_llm_client", _boom)
    spec = _parse(db, project, "把这个项目的分镜视频都做完")
    assert isinstance(spec, GoalSpec)
    assert spec.source == "rules"


def test_continue_intent_subcategory_maps_to_stage(db, project):
    spec = _parse(db, project, "确认解析结果吧", _Intent(subcategory="script.parse_confirm"))
    assert isinstance(spec, GoalSpec)
    assert spec.target_stage == "parse_confirm"


def test_pipeline_action_entity_maps_to_stage(db, project):
    spec = _parse(
        db,
        project,
        "继续推进",
        _Intent(intent="pipeline", entities={"pipeline_action": "compose_video"}),
    )
    assert isinstance(spec, GoalSpec)
    assert spec.target_stage == "compose"


# ── 不接管的情形 ───────────────────────────────────────────────────────


def test_query_intent_not_taken_over(db, project):
    assert _parse(db, project, "项目进度怎么样", _Intent(intent="query")) is None


def test_single_shot_generate_not_taken_over(db, project):
    intent = _Intent(subcategory="shot.generate", entities={"shot_id": "sht_abc"})
    assert _parse(db, project, "给这个镜头生成分镜图", intent) is None


def test_non_production_text_not_taken_over(db, project):
    assert _parse(db, project, "你好呀") is None


# ── LLM 兜底 ───────────────────────────────────────────────────────────


def _fake_llm(monkeypatch, payload: dict | Exception):
    import app.services.goal_spec as mod

    class _Client:
        def chat_json(self, *args, **kwargs):
            if isinstance(payload, Exception):
                raise payload
            return payload

    monkeypatch.setattr(mod, "_make_llm_client", lambda: _Client())


def test_llm_fallback_validated(db, project, monkeypatch):
    _fake_llm(
        monkeypatch,
        {
            "target_stage": "clips",
            "scope": {"episodes": [1, 2]},
            "allow_regenerate": False,
            "stop_before": [],
            "confidence": 0.92,
            "reason": "用户想推进到分镜视频",
        },
    )
    # 规则无法判定阶段（无关键词、无 intent 子类）→ 走 LLM
    spec = _parse(db, project, "把后面那些事情都帮我搞定吧", _Intent())
    assert isinstance(spec, GoalSpec)
    assert spec.source == "llm"
    assert spec.target_stage == "clips"
    assert spec.scope.episodes == [1, 2]


def test_llm_invalid_stage_returns_clarification(db, project, monkeypatch):
    _fake_llm(monkeypatch, {"target_stage": "everything", "confidence": 0.9})
    out = _parse(db, project, "把后面那些事情都帮我搞定吧", _Intent())
    assert isinstance(out, Clarification)
    assert out.code == "goal_stage_invalid"


def test_llm_low_confidence_returns_clarification(db, project, monkeypatch):
    _fake_llm(monkeypatch, {"target_stage": "clips", "confidence": 0.2})
    out = _parse(db, project, "把后面那些事情都帮我搞定吧", _Intent())
    assert isinstance(out, Clarification)
    assert out.code == "goal_low_confidence"


def test_llm_unavailable_returns_clarification(db, project, monkeypatch):
    from app.integrations.llm import LLMError

    _fake_llm(monkeypatch, LLMError("llm_timeout", "超时"))
    out = _parse(db, project, "把后面那些事情都帮我搞定吧", _Intent())
    assert isinstance(out, Clarification)
    assert out.code == "goal_llm_unavailable"


def test_llm_scope_foreign_id_rejected(db, project, monkeypatch):
    _fake_llm(
        monkeypatch,
        {
            "target_stage": "keyframes",
            "scope": {"shot_ids": ["sht_notexist"]},
            "confidence": 0.95,
        },
    )
    out = _parse(db, project, "把后面那些事情都帮我搞定吧", _Intent())
    assert isinstance(out, Clarification)
    assert out.code == "goal_scope_foreign"


# ── scope 归属校验 ─────────────────────────────────────────────────────


def _foreign_character(db) -> Character:
    other = mk_project(db)
    ch = Character(id=ids.character_id(), project_id=other.id, name="别家角色")
    db.add(ch)
    db.flush()
    return ch


def test_foreign_entity_id_rejected(db, project):
    ch = _foreign_character(db)
    out = _parse(db, project, f"重新生成 {ch.id} 的分镜图")
    assert isinstance(out, Clarification)
    assert out.code == "goal_scope_foreign"


def test_own_entity_id_accepted(db, project):
    ch = Character(id=ids.character_id(), project_id=project.id, name="本项目角色")
    db.add(ch)
    db.flush()
    spec = _parse(db, project, f"重新生成 {ch.id} 的分镜图")
    assert isinstance(spec, GoalSpec)
    assert spec.scope.entity_ids == [ch.id]
    assert spec.allow_regenerate is True


def test_foreign_shot_id_rejected(db, project):
    other = mk_project(db)
    scene = Scene(
        id=ids.scene_id(),
        project_id=other.id,
        episode=1,
        seq=1,
        title="别家场景",
    )
    db.add(scene)
    db.flush()
    shot = Shot(
        id=ids.shot_id(),
        scene_id=scene.id,
        episode=1,
        seq=1,
        shot_kind="visual",
        duration=3,
    )
    db.add(shot)
    db.flush()
    out = _parse(db, project, f"重做 {shot.id} 的分镜图")
    assert isinstance(out, Clarification)
    assert out.code == "goal_scope_foreign"


# ── 指纹与持久化 ───────────────────────────────────────────────────────


def test_fingerprint_stable_under_scope_order():
    a = GoalSpec(
        target_stage="assets",
        scope=GoalScope(entity_types=["scene", "character"], episodes=[2, 1]),
    )
    b = GoalSpec(
        target_stage="assets",
        scope=GoalScope(entity_types=["character", "scene"], episodes=[1, 2]),
    )
    fp_a = compute_fingerprint(project_id="prj_1", spec=a)
    fp_b = compute_fingerprint(project_id="prj_1", spec=b)
    assert fp_a == fp_b
    assert len(fp_a) == 16


def test_fingerprint_sensitive_to_regen_and_stop_before():
    base = GoalSpec(target_stage="keyframes")
    regen = GoalSpec(target_stage="keyframes", allow_regenerate=True)
    stopped = GoalSpec(target_stage="keyframes", stop_before=["clips"])
    fps = {
        compute_fingerprint(project_id="prj_1", spec=s) for s in (base, regen, stopped)
    }
    assert len(fps) == 3


def test_fingerprint_legacy_signature_still_works():
    a = compute_fingerprint(project_id="prj_1", goal_type="user_request", target_stage="query")
    b = compute_fingerprint(project_id="prj_1", goal_type="user_request", target_stage="query")
    c = compute_fingerprint(project_id="prj_1", goal_type="user_request", target_stage="analyze")
    assert a == b != c


def test_goal_spec_persisted_in_constraints(db, project):
    from app.services.goal_manager import get_or_create_goal

    spec = _parse(db, project, "把第二集的分镜图重做完")
    assert isinstance(spec, GoalSpec)
    goal = get_or_create_goal(
        db,
        session_id="c2persist",
        description="把第二集的分镜图重做完",
        project_id=project.id,
        spec=spec,
    )
    raw = (goal.constraints or {}).get("goal_spec")
    assert isinstance(raw, dict)
    assert raw["target_stage"] == "keyframes"
    assert raw["allow_regenerate"] is True
    assert raw["scope"]["episodes"] == [2]
    # success_criteria 由 spec 推导
    assert goal.success_criteria == ["keyframes.complete_as_target"]
    # 读回
    back = goal_spec_of(goal)
    assert back is not None and back.target_stage == "keyframes"


def test_same_spec_reuses_goal_different_scope_creates_new(db, project):
    from app.models.agent import AgentGoal
    from app.services.goal_manager import get_or_create_goal

    spec1 = GoalSpec(target_stage="keyframes", scope=GoalScope(episodes=[1]))
    spec2 = GoalSpec(target_stage="keyframes", scope=GoalScope(episodes=[2]))
    g1 = get_or_create_goal(
        db, session_id="c2reuse", description="生成第一集分镜图", project_id=project.id, spec=spec1
    )
    g2 = get_or_create_goal(
        db, session_id="c2reuse", description="生成第一集分镜图", project_id=project.id, spec=spec1
    )
    assert g2.goal_id == g1.goal_id
    g3 = get_or_create_goal(
        db, session_id="c2reuse", description="生成第二集分镜图", project_id=project.id, spec=spec2
    )
    assert g3.goal_id != g1.goal_id
    assert db.get(AgentGoal, g1.goal_id).status == "superseded"


def test_success_criteria_includes_stop_before():
    spec = GoalSpec(target_stage="keyframes", stop_before=["clips"])
    assert success_criteria_for(spec) == [
        "keyframes.complete_as_target",
        "clips.skipped",
    ]


def test_attach_goal_spec_keeps_existing_constraints():
    merged = attach_goal_spec({"scope": "episode:1", "foo": 1}, GoalSpec(target_stage="clips"))
    assert merged["scope"] == "episode:1"
    assert merged["foo"] == 1
    assert merged["goal_spec"]["target_stage"] == "clips"


def test_describe_is_deterministic_chinese():
    spec = GoalSpec(
        target_stage="assets",
        scope=GoalScope(entity_types=["character", "scene"]),
        allow_regenerate=True,
        stop_before=["clips"],
    )
    text = describe(spec)
    assert "角色" in text and "场景" in text and "重做" in text


def test_budget_spec_optional():
    spec = GoalSpec(target_stage="export")
    assert spec.budget is None
    spec2 = GoalSpec(target_stage="export", budget=GoalBudgetSpec(max_jobs=3))
    assert spec2.to_dict()["budget"]["max_jobs"] == 3


# ── derive_target_stage（指纹兜底）──────────────────────────────────────


def test_derive_target_stage_keywords():
    assert derive_target_stage("生成分镜图") == "keyframes"
    assert derive_target_stage("生成分镜视频") == "clips"
    assert derive_target_stage("查看项目进度") == "query"
    assert derive_target_stage("检查一下项目") == "analyze"
    assert derive_target_stage("你好") == ""


def test_goal_spec_model_rejects_unknown_stage():
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        GoalSpec(target_stage="storyboard")  # type: ignore[arg-type]


def test_clarification_payload_shape():
    c = Clarification("请问做到哪一步？")
    assert c.to_dict() == {"question": "请问做到哪一步？", "code": "goal_unclear"}
    assert datetime.now() is not None
