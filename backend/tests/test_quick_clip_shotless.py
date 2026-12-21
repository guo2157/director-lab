"""无镜头（shot_id=None）视频生成任务集成测试（参考图生视频 P0）。

覆盖：generate_clip + shot_id=None 在 mock 渲染下从入队到落库 Asset(asset_type="clip") 的完整执行路径，
对应导演台「随手生成」视频分支所依赖的执行器能力。
"""
import pytest
from sqlalchemy.orm import sessionmaker

import app.core.database as db_mod
from app.core.config import Settings
from app.core.database import make_engine
from app.models import Asset, Base, Job, JobEvent, Project, Workflow, ids


_VIDEO_DEF = {
    "1": {
        "class_type": "LoadImage",
        "_meta": {"title": "$ref_image.~image"},
        "inputs": {"image": "placeholder.png"},
    },
    "2": {
        "class_type": "MiniMaxH3ReferenceToVideo",
        "_meta": {"title": "H3 Ref2VA, $prompt.prompt!, $width, $height, $length"},
        "inputs": {
            "prompt": "builtin",
            "width": 1920,
            "height": 1088,
            "length": 124,
            "ref_image": ["1", 0],
        },
    },
    "3": {
        "class_type": "SaveVideo",
        "_meta": {"title": "$output.clip"},
        "inputs": {"images": ["2", 0]},
    },
}


@pytest.fixture()
def env(tmp_path, monkeypatch):
    engine = make_engine(f"sqlite:///{tmp_path / 'test.db'}")
    Base.metadata.create_all(engine)
    monkeypatch.setattr(db_mod, "engine", engine)
    monkeypatch.setattr(
        db_mod, "SessionLocal",
        sessionmaker(bind=engine, autoflush=False, expire_on_commit=False),
    )
    import app.worker.executor as ex_mod
    settings = Settings(
        render_mock=True,
        media_dir=tmp_path / "media",
        data_dir=tmp_path / "data",
    )
    monkeypatch.setattr(ex_mod, "get_settings", lambda: settings)
    session = db_mod.SessionLocal()
    yield session, tmp_path
    session.close()


def _seed(session, tmp_path):
    from datetime import datetime
    now = datetime.now()
    project = Project(
        id=ids.project_id(), name="随手生成", aspect_ratio="9:16",
        creation_type="manual", status="draft", created_at=now, updated_at=now,
    )
    workflow = Workflow(
        id=ids.workflow_id(), name="Ref2VA", workflow_type="video",
        version=1, status="published", is_builtin=True, is_default=False,
        definition=_VIDEO_DEF,
        capabilities={
            "generation_modes": ["image_to_video", "reference_to_video"],
            "reference_slots": [{"param": "ref_image"}],
        },
    )
    session.add_all([project, workflow])
    session.flush()
    ref_dir = tmp_path / "refs"
    ref_dir.mkdir(exist_ok=True)
    ref_file = ref_dir / "ref.png"
    ref_file.write_bytes(b"\x89PNG\r\n\x1a\nfake")
    job = Job(
        id=ids.job_id(), project_id=project.id, shot_id=None,
        job_type="generate_clip", workflow_id=workflow.id,
        workflow_version=workflow.version,
        params={
            "__quick_generate__": True,
            "prompt": "参考图中的小猫在草地上奔跑",
            "width": 736,
            "height": 1312,
            "length": 124,
            "__media__": {"ref_image": str(ref_file)},
        },
        status="queued", created_at=now,
    )
    session.add(job)
    session.commit()
    return project, workflow, job


def test_shotless_clip_mock_end_to_end_creates_clip_asset(env):
    from app.worker.executor import execute_generate_job

    session, tmp_path = env
    project, workflow, job = _seed(session, tmp_path)

    result = execute_generate_job(job.id)
    assert result["ok"] is True, result

    session.expire_all()
    job = session.get(Job, job.id)
    assert job.status == "succeeded", (job.error_code, job.error_msg)
    assert job.result and job.result.get("prompt_id", "").startswith("mock-")

    assets = (
        session.query(Asset)
        .filter(Asset.source_job_id == job.id, Asset.asset_type == "clip")
        .all()
    )
    assert len(assets) == 1
    clip = assets[0]
    assert clip.project_id == project.id
    assert clip.validity == "current"
    assert clip.file_path and clip.file_path.endswith(".mp4")
    from pathlib import Path
    assert Path(clip.file_path).is_file()
    assert Path(clip.file_path).stat().st_size > 0
    assert job.result["assets"][0]["asset_type"] == "clip"

    # 无镜头任务没有尾帧/链式下一环：不得写出误导性的 chain.* 事件
    chain_events = (
        session.query(JobEvent)
        .filter(JobEvent.job_id == job.id, JobEvent.event_type.like("chain.%"))
        .all()
    )
    assert chain_events == []
