"""对话内「全部生成」公共资产：直接入队，不再要求用户去右栏逐条审批执行。"""
from datetime import datetime

import pytest
from sqlalchemy.orm import sessionmaker

from app.core.database import make_engine
from app.models import AgentSession, Base, Character, Project, Prop, Scene, ids


@pytest.fixture()
def db(tmp_path):
    engine = make_engine(f"sqlite:///{tmp_path / 'batch.db'}")
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)()
    now = datetime.now()
    project = Project(
        id=ids.project_id(),
        name="批量资产项目",
        aspect_ratio="9:16",
        creation_type="script",
        status="active",
        created_at=now,
        updated_at=now,
    )
    session.add(project)
    session.flush()
    session.add_all(
        [
            Character(id=ids.character_id(), project_id=project.id, name="苏晚"),
            Character(id=ids.character_id(), project_id=project.id, name="陆宁"),
            Scene(id=ids.scene_id(), project_id=project.id, episode=1, seq=1, title="黄昏海滩"),
            Prop(id=ids.prop_id(), project_id=project.id, name="旧怀表"),
        ]
    )
    agent_session = AgentSession(id="ags_batch_test", title="批量测试", status="active")
    agent_session.project_id = project.id
    session.add(agent_session)
    session.commit()
    yield session, agent_session, project.id
    session.close()


@pytest.mark.parametrize(
    "text,expected",
    [
        ("全部生成", True),
        ("把资产全部生成一下", True),
        ("一键生成所有定妆图", True),
        ("继续生成剩下的资产", True),
        ("把剩余的场景基准图补齐", True),
        ("全部分镜图生成", False),
        ("生成第 2 镜视频", False),
        ("你好", False),
    ],
)
def test_is_batch_asset_request(text: str, expected: bool):
    from app.api.v1.agent import _is_batch_asset_request

    assert _is_batch_asset_request(text) is expected


def test_entity_generate_request_detection():
    """消息带实体 ID + 生成意图时直接生成，不依赖意图模型澄清。"""
    from app.api.v1.agent import _is_entity_generate_request

    assert _is_entity_generate_request("继续生成场景基准图：黄昏海滩（scn_930eaee2d601）")
    assert _is_entity_generate_request("生成 chr_abc123 的定妆图")
    assert not _is_entity_generate_request("scn_930eaee2d601 这个场景怎么样")


def test_simple_asset_request_detection():
    """『生成图片』这类简短指令只在资产阶段接管，分镜/视频不误判。"""
    from app.api.v1.agent import _is_simple_asset_request

    assert _is_simple_asset_request("生成图片")
    assert _is_simple_asset_request("好的，开始生成")
    assert _is_simple_asset_request("生成场景基准图")
    assert not _is_simple_asset_request("生成分镜图")
    assert not _is_simple_asset_request("生成第 2 镜视频")
    assert not _is_simple_asset_request("生成图片的效果怎么样")


def test_resolve_shot_target():
    """『生成全部分镜图/视频』按消息点名类型；『生成图片』不能当视频。"""
    from app.api.v1.agent import _resolve_shot_target

    assert _resolve_shot_target("生成全部分镜图", "keyframes") == "keyframe"
    assert _resolve_shot_target("生成分镜视频", "keyframes") == "clip"
    assert _resolve_shot_target("生成图片", "keyframes") == "keyframe"
    assert _resolve_shot_target("生成图片", "clips") is None
    assert _resolve_shot_target("全部生成", "clips") == "clip"
    assert _resolve_shot_target("你好", "keyframes") is None


def test_batch_generate_missing_assets_directly_queues_jobs(db, monkeypatch):
    from types import SimpleNamespace

    from app.api.v1 import agent as agent_mod
    from app.services import approvals, agent_tools

    session, agent_session, _ = db

    requested: list[dict] = []
    resolved: list[str] = []

    def fake_execute(db_, name, *, approved=False, **kwargs):
        if name == "request_generate":
            requested.append(dict(kwargs))
            return SimpleNamespace(
                ok=True,
                error_code=None,
                error_message=None,
                data={"confirmation_id": f"agc_{len(requested)}"},
            )
        assert name == "run_generate" and approved is True
        return SimpleNamespace(
            ok=True,
            error_code=None,
            error_message=None,
            data={"job_id": f"job_{kwargs['confirmation_id']}"},
        )

    monkeypatch.setattr(agent_tools, "execute_tool", fake_execute)
    monkeypatch.setattr(
        approvals,
        "resolve_confirmation",
        lambda db_, confirmation_id, approve, comment: resolved.append(confirmation_id),
    )

    reply, payload = agent_mod._try_batch_generate_assets(
        session, agent_session, agent_session.id, "全部生成"
    )

    assert payload and payload["auto_generate"] is True
    assert len(payload["job_ids"]) == 4
    assert {item["name"] for item in payload["started"]} == {"苏晚", "陆宁", "黄昏海滩", "旧怀表"}
    assert resolved == [f"agc_{i}" for i in range(1, 5)]
    assert "已开始生成 4 项资产" in reply
    assert {r["target"] for r in requested} == {"character", "scene", "prop"}


def test_batch_generate_only_requested_kind(db, monkeypatch):
    """『全部定妆图』只补角色，不越权生成场景/道具。"""
    from types import SimpleNamespace

    from app.api.v1 import agent as agent_mod
    from app.services import approvals, agent_tools

    session, agent_session, _ = db
    requested: list[dict] = []

    def fake_execute(db_, name, *, approved=False, **kwargs):
        if name == "request_generate":
            requested.append(dict(kwargs))
            return SimpleNamespace(
                ok=True, error_code=None, error_message=None,
                data={"confirmation_id": f"agc_{len(requested)}"},
            )
        return SimpleNamespace(
            ok=True, error_code=None, error_message=None,
            data={"job_id": f"job_{kwargs['confirmation_id']}"},
        )

    monkeypatch.setattr(agent_tools, "execute_tool", fake_execute)
    monkeypatch.setattr(approvals, "resolve_confirmation", lambda *a, **k: None)

    agent_mod._try_batch_generate_assets(
        session, agent_session, agent_session.id, "全部生成定妆图"
    )

    assert requested and {r["target"] for r in requested} == {"character"}


def test_batch_generate_skips_when_all_done(db):
    """没有待生成资产时不接管「全部生成」（可能指分镜/视频等其它链路）。"""
    from app.api.v1 import agent as agent_mod

    session, agent_session, project_id = db
    from app.models import Character

    # 所有实体都视为已生成
    for c in session.query(Character).filter(Character.project_id == project_id):
        c.portrait_asset_id = "ast_x"
    for s in session.query(Scene).filter(Scene.project_id == project_id):
        s.baseline_asset_id = "ast_y"
    for p in session.query(Prop).filter(Prop.project_id == project_id):
        p.anchor_asset_id = "ast_z"
    session.commit()

    assert agent_mod._try_batch_generate_assets(
        session, agent_session, agent_session.id, "全部生成"
    ) is None


def test_batch_generate_not_triggered_for_shot_video(db):
    from app.api.v1.agent import _try_batch_generate_assets

    session, agent_session, _ = db
    assert _try_batch_generate_assets(session, agent_session, agent_session.id, "全部分镜视频生成") is None
