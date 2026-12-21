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


REF2VA_WORKFLOWS = {
    "wf_video_h3_ref2va_quality_5s",
    "wf_video_h3_ref2va_quality_10s",
}

# 参考图生视频 P1：Ref2VA 工作流播种后 capabilities 必须声明 reference_to_video，
# 且参考槽位顺序以 declared_reference_slots 为准（计划文档中的 ref_images.ref_image_0..8
# 是 input_key，不是 param 名）。
REF2VA_SLOT_PARAMS = [
    "ref_prev_frame",
    "ref_image",
    "ref_identity",
    "ref_character_2",
    "ref_prop",
    "ref_character_3",
    "ref_character_4",
    "ref_character_5",
    "ref_character_6",
]


def test_seed_declares_reference_to_video_for_ref2va_workflows(tmp_path):
    from app.services.workflow.capabilities import declared_reference_slots

    db = _session(tmp_path)
    try:
        seed_builtin_workflows(db)
        rows = {w.name: w for w in db.query(Workflow).all()}
        for name in REF2VA_WORKFLOWS:
            wf = rows[name]
            assert wf.workflow_type == "video"
            assert wf.status == "published"
            caps = wf.capabilities or {}
            modes = caps.get("generation_modes") or []
            assert "reference_to_video" in modes, (name, modes)
            assert "image_to_video" in modes, (name, modes)
            slots = declared_reference_slots(caps)
            params = [s.get("param") for s in slots if isinstance(s, dict)]
            assert params == REF2VA_SLOT_PARAMS, (name, params)
            # input_key 为 0-based 的 ref_images.ref_image_N，与 param 名不同
            assert slots[0]["input_key"] == "ref_images.ref_image_0"
            assert slots[1]["input_key"] == "ref_images.ref_image_1"
    finally:
        db.close()
