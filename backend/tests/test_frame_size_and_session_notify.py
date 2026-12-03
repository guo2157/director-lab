"""出片画幅跟随项目画幅 + 资产库通道生成结果回写会话。"""
from datetime import datetime

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.core.database import make_engine
from app.models import Base
from app.services.workflow.capabilities import orient_frame_size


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


def test_orient_frame_size_follows_project_ratio():
    # 16:9 项目不能拿到档位工作流的竖屏画幅
    assert orient_frame_size((640, 1120), "16:9") == (1120, 640)
    assert orient_frame_size((480, 864), "16:9") == (864, 480)
    # 9:16 保持原档位画幅
    assert orient_frame_size((640, 1120), "9:16") == (640, 1120)
    # 方图取短边，且满足 32 倍数约束
    side = orient_frame_size((640, 1120), "1:1")
    assert side[0] == side[1] and side[0] % 32 == 0
    assert orient_frame_size((1120, 640), "16:9") == (1120, 640)


def test_asset_library_generation_writes_back_to_session(client: TestClient):
    from app.core.database import SessionLocal
    from app.models.agent import AgentMessage, AgentSession
    from app.services.task_orchestrator import notify_project_asset_generated

    r = client.post("/api/projects", json={"name": "回写项目", "aspect_ratio": "16:9"})
    assert r.status_code == 201, r.text
    project_id = r.json()["id"]

    db = SessionLocal()
    try:
        session = AgentSession(
            id="ags_notify_test", title="回写会话", project_id=project_id,
            status="active", created_at=datetime.now(), updated_at=datetime.now(),
        )
        db.add(session)
        db.commit()

        from app.models import Asset

        db.add(Asset(id="ast_notify_test", project_id=project_id,
                     asset_type="character", name="cover", version=1,
                     file_path="cover.png"))
        db.commit()

        job_id = "job_notify_test"
        result = {"assets": [{"asset_id": "ast_notify_test", "asset_type": "character",
                              "out_name": "cover"}]}
        notify_project_asset_generated(
            db, project_id=project_id, job_id=job_id,
            job_params={"__character_id__": "chr_x"}, result_data=result,
        )
        db.commit()

        rows = db.query(AgentMessage).filter(AgentMessage.session_id == session.id).all()
        assert len(rows) == 1
        assert rows[0].role == "assistant"
        assert rows[0].payload["asset_refs"][0]["asset_id"] == "ast_notify_test"
        assert "生成完成" in rows[0].content

        # 同一 job 重复回调只回写一次
        notify_project_asset_generated(
            db, project_id=project_id, job_id=job_id,
            job_params={"__character_id__": "chr_x"}, result_data=result,
        )
        db.commit()
        assert db.query(AgentMessage).filter(AgentMessage.session_id == session.id).count() == 1

        # 资产明细未落库（无真实资产行）不回写
        notify_project_asset_generated(
            db, project_id=project_id, job_id="job_other",
            job_params={}, result_data={"assets": [{"asset_id": "ast_not_created"}]},
        )
        db.commit()
        assert db.query(AgentMessage).filter(AgentMessage.session_id == session.id).count() == 1

        # 无会话的项目静默跳过
        r2 = client.post("/api/projects", json={"name": "无会话项目", "aspect_ratio": "16:9"})
        notify_project_asset_generated(
            db, project_id=r2.json()["id"], job_id="job_no_session",
            job_params={"__prop_id__": "prp_x"}, result_data=result,
        )
        db.commit()
    finally:
        db.close()
