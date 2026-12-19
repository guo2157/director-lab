"""C0 验收测试：统一工具目录（四套注册表的门面）。"""
from __future__ import annotations

import pytest

from app.services import agent_tool_catalog as catalog
from app.services.agent_tool_impls import ToolResult


def test_catalog_contains_all_three_registries():
    from app.services.agent_tools import TOOL_REGISTRY
    from app.services.pipeline_tools import PIPELINE_TOOL_REGISTRY
    from app.services.regen_tools import REGEN_TOOL_REGISTRY
    from app.services.series_tools import SERIES_TOOL_REGISTRY

    specs = catalog.catalog_specs()
    expected = (
        len(TOOL_REGISTRY)
        + len(PIPELINE_TOOL_REGISTRY)
        + len(REGEN_TOOL_REGISTRY)
        + len(SERIES_TOOL_REGISTRY)
    )
    assert len(specs) == expected

    sources = {spec.source for spec in specs.values()}
    assert sources == {"agent", "pipeline", "regen", "series"}
    assert set(PIPELINE_TOOL_REGISTRY) <= set(specs)
    assert set(REGEN_TOOL_REGISTRY) <= set(specs)
    assert set(TOOL_REGISTRY) <= set(specs)
    assert set(SERIES_TOOL_REGISTRY) <= set(specs)


def test_name_collision_raises():
    dup = {"agent": {"same_tool": {"description": "a"}}, "pipeline": {"same_tool": {"description": "b"}}}
    with pytest.raises(ValueError, match="工具名冲突"):
        catalog.build_catalog(dup)


def test_invoke_dispatches_by_source(db, monkeypatch):
    from app.services import agent_tools, pipeline_tools, regen_tools, series_tools

    calls: dict[str, list] = {"agent": [], "pipeline": [], "regen": [], "series": []}

    def _fake_agent(_db, name, **kwargs):
        calls["agent"].append((name, kwargs))
        return ToolResult(ok=True, data={"via": "agent"})

    def _fake_pipeline(_db, tool_name, **kwargs):
        # pipeline 网关形参是 tool_name：create_project 的业务参数叫 name
        calls["pipeline"].append((tool_name, kwargs))
        return ToolResult(ok=True, data={"via": "pipeline"})

    def _fake_regen(_db, name, **kwargs):
        calls["regen"].append((name, kwargs))
        return ToolResult(ok=True, data={"via": "regen"})

    def _fake_series(_db, name, **kwargs):
        calls["series"].append((name, kwargs))
        return ToolResult(ok=True, data={"via": "series"})

    monkeypatch.setattr(agent_tools, "execute_tool", _fake_agent)
    monkeypatch.setattr(pipeline_tools, "execute_pipeline_tool", _fake_pipeline)
    monkeypatch.setattr(regen_tools, "execute_regen_tool", _fake_regen)
    monkeypatch.setattr(series_tools, "execute_series_tool", _fake_series)

    r1 = catalog.invoke(db, "project_overview", project_id="prj_x")
    r2 = catalog.invoke(db, "create_project", name="新项目")
    r3 = catalog.invoke(db, "list_candidates", project_id="prj_x")
    r4 = catalog.invoke(db, "continue_episode", series_id="srs_x")

    assert r1.ok and r1.data == {"via": "agent"}
    assert r2.ok and r2.data == {"via": "pipeline"}
    assert r3.ok and r3.data == {"via": "regen"}
    assert r4.ok and r4.data == {"via": "series"}
    assert [c[0] for c in calls["agent"]] == ["project_overview"]
    assert [c[0] for c in calls["pipeline"]] == ["create_project"]
    assert [c[0] for c in calls["regen"]] == ["list_candidates"]
    assert [c[0] for c in calls["series"]] == ["continue_episode"]
    assert calls["agent"][0][1]["project_id"] == "prj_x"
    assert calls["pipeline"][0][1]["name"] == "新项目"
    assert calls["regen"][0][1]["project_id"] == "prj_x"
    assert calls["series"][0][1]["series_id"] == "srs_x"


def test_unknown_tool_returns_tool_not_found(db):
    result = catalog.invoke(db, "not_a_real_tool")
    assert result.ok is False
    assert result.error_code == "tool_not_found"


def test_tool_result_normalized(db, monkeypatch):
    from app.services import agent_tools

    monkeypatch.setattr(
        agent_tools,
        "execute_tool",
        lambda _db, name, **kwargs: {
            "ok": False,
            "error_code": "fake_error",
            "error_message": "假错误",
            "data": {"k": 1},
            "duration_ms": 7,
        },
    )
    result = catalog.invoke(db, "project_overview")
    assert isinstance(result, ToolResult)
    assert result.ok is False
    assert result.error_code == "fake_error"
    assert result.error_message == "假错误"
    assert result.data == {"k": 1}
    assert result.duration_ms == 7


def test_overrides_have_valid_fields():
    for name, override in catalog._CATALOG_OVERRIDES.items():
        assert name in catalog.tool_names(), f"覆盖表里的 {name} 不在任何注册表中"
        mode = override.get("execution_mode", "sync")
        assert mode in catalog.EXECUTION_MODES, f"{name} 的 execution_mode 非法: {mode}"
        for produced in override.get("produces", []):
            assert produced in catalog.ALLOWED_PRODUCES, f"{name} 的产物类型非法: {produced}"
        assert override.get("verify", "tool_ok") in catalog.VERIFY_RULES, (
            f"{name} 的 verify 规则非法: {override.get('verify')}"
        )
        action = override.get("pipeline_action")
        if action is not None:
            from app.services.pipeline_state import ACTION_NODE_MAP

            assert action in ACTION_NODE_MAP, f"{name} 的 pipeline_action 未映射: {action}"


def test_required_tools_covered_by_overrides():
    """规范要求的重点工具必须有明确的执行模式与产物声明。"""
    must_cover = {
        "request_generate",
        "batch_request_generate",
        "run_generate",
        "analyze_script",
        "confirm_parse",
        "compose_video",
        "export_video",
        "regenerate_asset",
        "regenerate_shot",
    }
    assert must_cover <= set(catalog._CATALOG_OVERRIDES)

    specs = catalog.catalog_specs()
    assert specs["request_generate"].execution_mode == "approval_request"
    assert specs["batch_request_generate"].execution_mode == "approval_request"
    assert specs["run_generate"].execution_mode == "job"
    assert specs["compose_video"].produces == ["composition"]
    assert specs["export_video"].produces == ["export"]
    assert specs["confirm_parse"].verify == "parse_confirmed"

    # 只读工具一律 sync / 无产物
    for name in ("project_overview", "list_assets", "get_parse_status", "list_candidates"):
        assert specs[name].execution_mode == "sync"
        assert specs[name].produces == []


def test_compose_requires_approval_via_catalog(db):
    result = catalog.invoke(db, "compose_video", project_id="prj_x")
    assert result.ok is False
    assert result.error_code == "approval_required"


def test_spec_view_is_read_only(db):
    """目录视图不修改原注册表：返回的 spec 是新建对象，原字典不变。"""
    from app.services.agent_tools import TOOL_REGISTRY

    before = dict(TOOL_REGISTRY["run_generate"])
    specs = catalog.catalog_specs()
    specs["run_generate"].to_dict()
    assert TOOL_REGISTRY["run_generate"] == before
    assert "execution_mode" not in TOOL_REGISTRY["run_generate"]


def test_inject_args_only_fills_declared_fields():
    # project_overview 声明了 project_id，不含 session_id
    args = catalog.inject_args("project_overview", {"project_id": "old"}, session_id="ags_1", project_id="prj_new")
    assert args == {"project_id": "prj_new"}

    # 声明了 session_id 的工具（request_generate）
    args2 = catalog.inject_args(
        "request_generate",
        {"session_id": "old", "project_id": "old", "entity_ids": ["ent_1"]},
        session_id="ags_1",
        project_id="prj_new",
    )
    assert args2["session_id"] == "ags_1"
    assert args2["project_id"] == "prj_new"
    assert args2["entity_ids"] == ["ent_1"]


def test_no_direct_gateway_imports_in_runtime_modules():
    """静态守卫（C0 扩展 A 阶段守卫）：Runtime 只能经目录调用网关。"""
    import ast
    from pathlib import Path

    services = Path(__file__).resolve().parents[1] / "app" / "services"
    forbidden = {"execute_tool", "execute_pipeline_tool", "execute_regen_tool"}
    offenders: list[str] = []
    for name in ("execution_manager.py", "agent_runtime.py", "planner.py"):
        tree = ast.parse((services / name).read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                for alias in node.names:
                    if alias.name in forbidden:
                        offenders.append(f"{name}:{node.lineno}:{alias.name}")
            elif isinstance(node, ast.Call):
                func = node.func
                attr = func.attr if isinstance(func, ast.Attribute) else None
                if attr in forbidden:
                    offenders.append(f"{name}:{node.lineno}:{attr}()")
    assert not offenders, "必须经 agent_tool_catalog.invoke 调用网关：" + ", ".join(offenders)
