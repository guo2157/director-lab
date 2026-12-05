"""流程状态机与流程工具测试（导演台 Agent 执行流程 P2）。

覆盖：
- 状态机节点判定（12 阶段 → 流程节点映射）
- 操作门禁（操作不得早于其所属节点，阻断抛 PipelineStateError）
- 流程工具执行（保存剧本/分析剧本/流程状态查询）
- 审批纪律（合成/导出未批准不执行，返回 approval_required 且无副作用）
- 工具元数据完整性（权限/风险/审批/入参 Schema）
"""
from datetime import datetime

import pytest
from sqlalchemy.orm import sessionmaker

from app.core.database import make_engine
from app.models import Base, Job, Project
from app.models.ids import project_id


@pytest.fixture()
def db(tmp_path, monkeypatch):
    db_file = tmp_path / "test.db"
    engine = make_engine(f"sqlite:///{db_file}")
    Base.metadata.create_all(engine)
    import app.core.database as db_mod
    monkeypatch.setattr(db_mod, "engine", engine)
    factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    monkeypatch.setattr(db_mod, "SessionLocal", factory)
    session = factory()
    p = Project(
        id=project_id(), name="流程测试项目", aspect_ratio="16:9",
        creation_type="script", status="active",
        created_at=datetime.now(), updated_at=datetime.now(),
    )
    session.add(p)
    session.commit()
    yield session, p.id
    session.close()


def test_pipeline_nodes_ordered():
    """流程节点链有序且覆盖完整制作流程。

    2026-11 流程简化：资产库/分镜图/分镜看板三处阶段人工审核节点已删除，
    节点链只剩「生成 → 生成 → 生成 → 合成」，不再有 review_gate 节点。
    """
    from app.services.pipeline_state import PIPELINE_NODES
    keys = [n.key for n in PIPELINE_NODES]
    assert keys == [
        "create_project", "save_script", "analyze_script", "generate_assets",
        "generate_keyframes", "generate_clips", "compose",
    ]
    gates = [n.key for n in PIPELINE_NODES if n.review_gate]
    assert gates == []


def test_get_pipeline_status_empty_project(db):
    """空项目（无剧本）当前阶段为 estimate，节点落在新建项目/保存剧本域。"""
    from app.services.pipeline_state import get_pipeline_status
    session, pid = db
    st = get_pipeline_status(session, pid)
    assert st.stage == "estimate"
    assert st.node_key in ("create_project", "save_script")
    assert st.next_hint


def test_gate_blocks_early_actions(db):
    """状态机门禁：空项目不能生成分镜图/合成/导出。"""
    from app.services.pipeline_state import PipelineStateError, assert_action_allowed
    session, pid = db
    for action in ("generate_keyframe", "generate_clip", "compose_video", "export_video"):
        with pytest.raises(PipelineStateError) as exc:
            assert_action_allowed(session, pid, action)
        assert exc.value.required_node


def test_save_and_analyze_script_flow(db):
    """保存剧本 → 分析剧本：流程工具执行并返回流程状态与下一步指引。"""
    from app.services.pipeline_tools import execute_pipeline_tool
    session, pid = db
    r = execute_pipeline_tool(
        session, "save_script", project_id=pid,
        text="第一幕：少年离家。\n第二幕：江湖历练。",
    )
    assert r.ok, r.error_message
    assert r.data["version"] == 1
    assert r.data["pipeline_node"]
    assert r.data["next_hint"]
    r2 = execute_pipeline_tool(session, "analyze_script", project_id=pid)
    assert r2.ok, r2.error_message
    assert r2.data["job_id"].startswith("job_")
    assert r2.data["job_status"] == "queued"


def test_save_script_is_idempotent_for_same_text(db):
    """重复保存同一份剧本不递增版本；内容变化才产生新版本。"""
    from app.services.pipeline_tools import execute_pipeline_tool
    session, pid = db
    text = "第一幕：少年离家。\n第二幕：江湖历练。"
    first = execute_pipeline_tool(session, "save_script", project_id=pid, text=text)
    assert first.ok and first.data["version"] == 1
    again = execute_pipeline_tool(session, "save_script", project_id=pid, text=text)
    assert again.ok
    assert again.data["unchanged"] is True
    assert again.data["version"] == 1
    changed = execute_pipeline_tool(session, "save_script", project_id=pid, text=text + "\n第三幕：归来。")
    assert changed.ok and changed.data["version"] == 2


def test_analyze_script_reuses_running_job(db):
    """已有同版本解析任务在队列/执行中时，重复点击分析不新建任务。"""
    from app.services.pipeline_tools import execute_pipeline_tool
    session, pid = db
    execute_pipeline_tool(session, "save_script", project_id=pid, text="第一幕：少年离家。\n第二幕：江湖历练。")
    first = execute_pipeline_tool(session, "analyze_script", project_id=pid)
    assert first.ok and first.data["job_status"] == "queued"
    second = execute_pipeline_tool(session, "analyze_script", project_id=pid)
    assert second.ok
    assert second.data["already_running"] is True
    assert second.data["job_id"] == first.data["job_id"]
    assert session.query(Job).filter(Job.project_id == pid, Job.job_type == "parse").count() == 1


def test_analyze_script_skips_when_current_parse_exists(db):
    """同一剧本版本已有候选/当前解析结果时，分析幂等返回，不再创建解析任务。"""
    import hashlib
    from app.models import ParseVersion
    from app.models.ids import parse_version_id
    from app.services.pipeline_tools import execute_pipeline_tool
    session, pid = db
    text = "第一幕：少年离家。\n第二幕：江湖历练。"
    saved = execute_pipeline_tool(session, "save_script", project_id=pid, text=text)
    session.add(ParseVersion(
        id=parse_version_id(), project_id=pid, script_version_id=saved.data["script_version_id"],
        version=1, status="candidate", script_hash=hashlib.sha256(text.encode("utf-8")).hexdigest(),
        created_at=datetime.now(),
    ))
    session.commit()
    r = execute_pipeline_tool(session, "analyze_script", project_id=pid)
    assert r.ok
    assert r.data["already_analyzed"] is True
    assert r.data["job_id"] is None
    assert session.query(Job).filter(Job.project_id == pid, Job.job_type == "parse").count() == 0
    # 明确要求重新分析时允许强制重跑
    forced = execute_pipeline_tool(session, "analyze_script", project_id=pid, force=True)
    assert forced.ok and forced.data["job_id"]


def test_review_assets_tool_removed(db):
    """资产审核工具已删除：流程工具注册表里不再有 review_assets / confirm_keyframes。"""
    from app.services.pipeline_tools import PIPELINE_TOOL_REGISTRY
    assert "review_assets" not in PIPELINE_TOOL_REGISTRY
    assert "confirm_keyframes" not in PIPELINE_TOOL_REGISTRY


def test_compose_requires_approval(db):
    """合成工具需人工审批：未批准时返回 approval_required 且不产生合成任务。"""
    from app.services.pipeline_tools import execute_pipeline_tool
    session, pid = db
    r = execute_pipeline_tool(session, "compose_video", project_id=pid)
    assert not r.ok
    assert r.error_code == "approval_required"
    assert (
        session.query(Job)
        .filter(Job.project_id == pid, Job.job_type == "compose")
        .count()
        == 0
    )


def test_export_requires_approval(db):
    """导出工具需人工审批：未批准时返回 approval_required。"""
    from app.services.pipeline_tools import execute_pipeline_tool
    session, pid = db
    r = execute_pipeline_tool(
        session, "export_video", project_id=pid, composition_id="cmp_nonexist"
    )
    assert not r.ok
    assert r.error_code == "approval_required"


def test_get_pipeline_status_tool(db):
    """流程状态查询工具：返回节点、阶段与下一步指引。"""
    from app.services.pipeline_tools import execute_pipeline_tool
    session, pid = db
    r = execute_pipeline_tool(session, "get_pipeline_status", project_id=pid)
    assert r.ok
    assert r.data["pipeline_node"]
    assert r.data["next_hint"]


def test_pipeline_tool_specs_metadata():
    """流程工具元数据完整：权限/风险/审批/入参 Schema 齐备。"""
    from app.services.pipeline_tools import pipeline_tool_specs
    specs = {s["name"]: s for s in pipeline_tool_specs()}
    assert set(specs) == {
        "create_project", "save_script", "analyze_script",
        "compose_video", "export_video", "get_pipeline_status",
        # 异步解析链路：候选解析版本落库闸口 + 解析进度查询（只读）
        "confirm_parse", "query_parse_status",
    }
    for _name, s in specs.items():
        assert s["permission"] in {"read", "write", "generate"}
        assert s["risk_level"] in {"low", "medium", "high"}
        assert s["input_schema"] is not None
    assert specs["compose_video"]["requires_approval"] is True
    assert specs["export_video"]["requires_approval"] is True
    assert specs["get_pipeline_status"]["side_effect"] is False
