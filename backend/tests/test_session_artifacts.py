"""会话产物回写：payload.artifacts 构造、判重、事件与会话归属。"""
from datetime import datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from app.core.database import make_engine
from app.main import app
from app.models import Base


@pytest.fixture()
def client(tmp_path, monkeypatch):
    db_file = tmp_path / "test.db"
    engine = make_engine(f"sqlite:///{db_file}")
    Base.metadata.create_all(engine)
    import app.core.database as db_mod
    from sqlalchemy.orm import sessionmaker
    monkeypatch.setattr(db_mod, "engine", engine)
    monkeypatch.setattr(
        db_mod,
        "SessionLocal",
        sessionmaker(bind=engine, autoflush=False, expire_on_commit=False),
    )
    return TestClient(app)


def _make_project(client: TestClient, name: str = "产物回写项目") -> str:
    r = client.post("/api/projects", json={"name": name, "aspect_ratio": "16:9"})
    assert r.status_code == 201, r.text
    return r.json()["id"]


def _make_session(db, project_id: str, session_id: str = "ags_artifact_test"):
    from app.models.agent import AgentSession
    now = datetime.now()
    db.add(AgentSession(
        id=session_id, title="产物会话", project_id=project_id,
        status="active", created_at=now, updated_at=now,
    ))
    db.commit()
    return session_id


def _add_asset(db, project_id: str, asset_id: str, asset_type: str,
               *, entity_id: str | None = None, version: int = 1,
               thumb_path: str | None = "thumb.png",
               source_job_id: str | None = None,
               review_status: str | None = None) -> None:
    from app.models import Asset
    db.add(Asset(
        id=asset_id, project_id=project_id, asset_type=asset_type,
        name=f"{asset_type}-{asset_id}", version=version,
        entity_type="shot" if entity_id else None, entity_id=entity_id,
        thumb_path=thumb_path,
        source_job_id=source_job_id,
        review_status=review_status,
        file_path=f"{asset_id}.png",
    ))
    db.commit()


def test_build_asset_artifacts_covers_keyframe_and_clip(client: TestClient):
    from app.core.database import SessionLocal
    from app.services.session_artifacts import build_asset_artifacts

    project_id = _make_project(client)
    db = SessionLocal()
    try:
        _add_asset(db, project_id, "ast_kf", "keyframe", entity_id="sht_1",
                   version=2, review_status="approved")
        _add_asset(db, project_id, "ast_clip", "clip", entity_id="sht_2",
                   thumb_path=None)
        _add_asset(db, project_id, "ast_audio", "audio")
        from app.models import Asset

        rows = db.query(Asset).order_by(Asset.id).all()
        artifacts = build_asset_artifacts(db, rows)
        by_kind = {a["kind"]: a for a in artifacts}
        assert set(by_kind) == {"keyframe", "clip"}

        kf = by_kind["keyframe"]
        assert kf["shot_id"] == "sht_1"
        assert kf["version"] == 2
        assert kf["review_status"] == "approved"
        assert kf["thumb_url"] == "/api/assets/ast_kf/file?thumb=true"
        assert kf["download_url"] == "/api/assets/ast_kf/file?download=true"

        clip = by_kind["clip"]
        assert clip["shot_id"] == "sht_2"
        assert clip["playback_url"] == "/api/assets/ast_clip/file"
        assert clip["thumb_url"] is None
    finally:
        db.close()


def test_write_artifact_message_dedups_and_emits_event(client: TestClient):
    from app.core.database import SessionLocal
    from app.models.agent import AgentMessage
    from app.models.workspace_event import WorkspaceEvent
    from app.services.session_artifacts import write_artifact_message

    project_id = _make_project(client)
    db = SessionLocal()
    try:
        session_id = _make_session(db, project_id)
        artifact = {"kind": "keyframe", "project_id": project_id,
                    "asset_id": "ast_x", "name": "镜头 1"}
        mid = write_artifact_message(
            db, session_id=session_id, project_id=project_id,
            content="生成完成：分镜图 1 个", artifacts=[artifact],
            job_id="job_x", source="chat",
        )
        assert mid
        db.commit()
        rows = db.query(AgentMessage).filter(AgentMessage.session_id == session_id).all()
        assert len(rows) == 1
        assert rows[0].payload["artifacts"][0]["asset_id"] == "ast_x"
        assert rows[0].payload["asset_refs"][0]["has_thumb"] is True
        events = db.query(WorkspaceEvent).filter(
            WorkspaceEvent.event_type == "artifact.generated").all()
        assert len(events) == 1
        assert events[0].session_id == session_id
        assert events[0].payload["message_id"] == mid

        # 同一 job 重复回写：不新增消息、不新增事件
        again = write_artifact_message(
            db, session_id=session_id, project_id=project_id,
            content="生成完成：分镜图 1 个", artifacts=[artifact],
            job_id="job_x", source="chat",
        )
        assert again is None
        # 不同 job（并发/超时重试）指向同一产物：同样不重复提示
        dup = write_artifact_message(
            db, session_id=session_id, project_id=project_id,
            content="生成完成：分镜图 1 个", artifacts=[artifact],
            job_id="job_y", source="chat",
        )
        assert dup is None
        assert db.query(AgentMessage).filter(
            AgentMessage.session_id == session_id).count() == 1
        assert db.query(WorkspaceEvent).filter(
            WorkspaceEvent.event_type == "artifact.generated").count() == 1
    finally:
        db.close()


def test_write_artifact_message_merges_same_batch(client: TestClient):
    """同一次批量提交的多个 Job：产物合并到同一条消息，不再一镜一条气泡。"""
    from app.core.database import SessionLocal
    from app.models.agent import AgentMessage
    from app.models.production import Job
    from app.services.session_artifacts import write_artifact_message

    project_id = _make_project(client)
    db = SessionLocal()
    try:
        session_id = _make_session(db, project_id)
        base = datetime.now()
        for jid in ("job_b0", "job_b1"):
            db.add(Job(id=jid, project_id=project_id, job_type="generate_clip",
                       params={}, status="succeeded", created_at=base))
        db.add(Job(id="job_old", project_id=project_id, job_type="generate_clip",
                   params={}, status="succeeded", created_at=base - timedelta(minutes=5)))
        db.commit()

        def _send(job_id: str, asset_id: str):
            return write_artifact_message(
                db, session_id=session_id, project_id=project_id,
                content="生成完成：分镜视频 1 个",
                artifacts=[{"kind": "clip", "project_id": project_id,
                            "asset_id": asset_id, "shot_id": f"sht_{asset_id}"}],
                job_id=job_id, source="asset_library",
            )

        first = _send("job_b0", "ast_b0")
        second = _send("job_b1", "ast_b1")
        assert first and first == second

        rows = db.query(AgentMessage).filter(AgentMessage.session_id == session_id).all()
        assert len(rows) == 1
        payload = rows[0].payload
        assert [a["asset_id"] for a in payload["artifacts"]] == ["ast_b0", "ast_b1"]
        assert payload["job_ids"] == ["job_b0", "job_b1"]
        assert rows[0].content == "生成完成：分镜视频 2 个"

        # 超出同批窗口（创建时间相差 5 分钟）：另起一条消息
        third = _send("job_old", "ast_old")
        assert third and third != first
        assert db.query(AgentMessage).filter(
            AgentMessage.session_id == session_id).count() == 2
    finally:
        db.close()


def test_notify_project_generated_skips_task_session(client: TestClient):
    from app.core.database import SessionLocal
    from app.models.agent import AgentMessage
    from app.services import task_orchestrator
    from app.services.task_orchestrator import notify_project_generated

    project_id = _make_project(client)
    db = SessionLocal()
    try:
        session_id = _make_session(db, project_id)
        _add_asset(db, project_id, "ast_chat", "keyframe",
                   entity_id="sht_1", source_job_id="job_chat")
        # 该 job 已挂在带会话的 Task 上：项目兜底必须跳过（避免重复气泡）
        task = task_orchestrator.create_task(
            db, session_id=session_id, task_type="generate",
            title="分镜图生成", project_id=project_id,
        )
        task_orchestrator.add_stage(
            db, task, stage_key="generate", stage_name="生成", job_id="job_chat",
        )
        db.commit()

        notify_project_generated(
            db, project_id=project_id, job_id="job_chat", job_params={},
            result_data={"assets": [{"asset_id": "ast_chat"}]},
        )
        db.commit()
        assert db.query(AgentMessage).filter(
            AgentMessage.session_id == session_id).count() == 0

        # 项目页发起的 job（无 Task 归属）：回写项目最近会话
        _add_asset(db, project_id, "ast_lib", "character",
                   source_job_id="job_lib")
        notify_project_generated(
            db, project_id=project_id, job_id="job_lib", job_params={},
            result_data={"assets": [{"asset_id": "ast_lib"}]},
        )
        db.commit()
        rows = db.query(AgentMessage).filter(AgentMessage.session_id == session_id).all()
        assert len(rows) == 1
        assert rows[0].payload["artifacts"][0]["asset_id"] == "ast_lib"
        assert rows[0].payload["source"] == "asset_library"
        assert "生成完成" in rows[0].content
    finally:
        db.close()


def test_notify_project_render_generated_compose_and_export(client: TestClient, tmp_path):
    from app.core.database import SessionLocal
    from app.models import Composition, Export, Job
    from app.models.agent import AgentMessage
    from app.services.task_orchestrator import notify_project_render_generated

    project_id = _make_project(client)
    db = SessionLocal()
    try:
        session_id = _make_session(db, project_id)
        now = datetime.now()
        db.add(Composition(
            id="cmp_test", project_id=project_id, episode=1, status="done",
            stale=False, file_path=f"{tmp_path}/cmp_test.mp4", duration=12.5,
            created_at=now,
        ))
        db.add(Export(
            id="exp_test", project_id=project_id, composition_id="cmp_test",
            format="mp4", delivery_profile="standard", file_name="cmp_test.mp4",
            size=1024, status="done", created_at=now,
        ))
        db.add(Job(id="job_cmp", project_id=project_id, job_type="compose",
                   params={"session_id": session_id}, status="succeeded",
                   created_at=now))
        db.add(Job(id="job_exp", project_id=project_id, job_type="export",
                   params={"session_id": session_id}, status="succeeded",
                   created_at=now))
        db.commit()

        notify_project_render_generated(
            db, project_id=project_id, job_id="job_cmp", job_type="compose",
            result_data={"composition_id": "cmp_test", "duration": 12.5},
        )
        notify_project_render_generated(
            db, project_id=project_id, job_id="job_exp", job_type="export",
            result_data={"export_id": "exp_test"},
        )
        rows = (
            db.query(AgentMessage)
            .filter(AgentMessage.session_id == session_id)
            .order_by(AgentMessage.seq)
            .all()
        )
        assert len(rows) == 2
        compose = rows[0].payload["artifacts"][0]
        assert compose["kind"] == "compose"
        assert compose["composition_id"] == "cmp_test"
        assert compose["duration"] == 12.5
        assert "合成成片已完成" in rows[0].content
        export = rows[1].payload["artifacts"][0]
        assert export["kind"] == "export"
        assert export["download_url"] == "/api/exports/exp_test/download"
        assert "已导出" in rows[1].content
    finally:
        db.close()
