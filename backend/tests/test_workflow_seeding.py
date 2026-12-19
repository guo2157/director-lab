"""内置工作流启动播种回归。

新机器部署（空库）或桌面版首次启动时，如果只跑 alembic 迁移而不把
data/workflows 下的内置工作流写入 workflow 表，设置页 TTS 只剩空列表
（曾出现只有 2 个 TTS、缺 wf_tts_qwen3_voice_design 的现象）。
"""
from sqlalchemy.orm import sessionmaker

from app.core.database import make_engine
from app.models import Workflow
from app.models.base import Base
from app.models.production import WorkflowVersion
from app.services.workflow.seeding import seed_builtin_workflows

TTS_WORKFLOWS = {
    "wf_tts_qwen3_custom_voice",
    "wf_tts_qwen3_voice_clone",
    "wf_tts_qwen3_voice_design",
}


def _session(tmp_path):
    engine = make_engine(f"sqlite:///{tmp_path / 'seed.db'}")
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)()


def test_seed_on_empty_db_populates_all_tts_workflows(tmp_path):
    db = _session(tmp_path)
    try:
        stats = seed_builtin_workflows(db)
        assert stats["created"] >= len(TTS_WORKFLOWS)
        rows = {w.name: w for w in db.query(Workflow).all()}
        assert TTS_WORKFLOWS.issubset(rows)
        for name in TTS_WORKFLOWS:
            wf = rows[name]
            assert wf.workflow_type == "tts"
            assert wf.is_builtin is True
            assert wf.version >= 1
            versions = db.query(WorkflowVersion).filter_by(workflow_id=wf.id).all()
            assert len(versions) >= 1
            assert any(v.is_current for v in versions)
    finally:
        db.close()


def test_seed_is_idempotent(tmp_path):
    db = _session(tmp_path)
    try:
        first = seed_builtin_workflows(db)
        snapshot = {w.name: w.version for w in db.query(Workflow).all()}
        second = seed_builtin_workflows(db)
        assert second["created"] == 0
        assert second["updated"] == 0
        assert second["unchanged"] == first["created"] + first["unchanged"]
        assert {w.name: w.version for w in db.query(Workflow).all()} == snapshot
    finally:
        db.close()
