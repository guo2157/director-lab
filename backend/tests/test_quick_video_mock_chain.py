"""RefGen P4：参考图生视频全链路（mock 渲染）集成验收。

真实 ComfyUI/H3 实例当前不可用（运行时配置的外部实例域名无法解析、本地无 8188 实例），
先以 render_mock 跑通「文生图 → 生成图片产物 → 重新转存为参考图附件 → 参考图生视频 → 落库 clip 资产」；
真实算力环境验收按 P4 报告标注“待恢复 ComfyUI 后执行”。
"""
import shutil
from datetime import datetime
from pathlib import Path

import pytest
from sqlalchemy.orm import sessionmaker

import app.core.database as db_mod
from app.api.v1 import agent as agent_mod
from app.core.config import Settings
from app.core.database import make_engine
from app.models import AgentMessage, AgentSession, Asset, Base, Job, Workflow
from app.services.workflow.seeding import seed_builtin_workflows

REF2VA_WORKFLOWS = {
    "wf_video_h3_ref2va_quality_5s",
    "wf_video_h3_ref2va_quality_10s",
}
SESSION_ID = "ags_p4"


@pytest.fixture()
def env(tmp_path, monkeypatch):
    engine = make_engine(f"sqlite:///{tmp_path / 'chain.db'}")
    Base.metadata.create_all(engine)
    SessionLocal = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    monkeypatch.setattr(db_mod, "engine", engine)
    monkeypatch.setattr(db_mod, "SessionLocal", SessionLocal)

    settings = Settings(
        render_mock=True,
        media_dir=tmp_path / "media",
        data_dir=tmp_path / "data",
    )
    monkeypatch.setattr(agent_mod, "get_settings", lambda: settings)
    import app.worker.executor as ex_mod

    monkeypatch.setattr(ex_mod, "get_settings", lambda: settings)

    db = SessionLocal()
    seed_builtin_workflows(db)
    now = datetime.now()
    db.add(AgentSession(id=SESSION_ID, title="全链路验收", status="active",
                        created_at=now, updated_at=now))
    db.commit()
    try:
        yield db, settings
    finally:
        db.close()


def _run_job(job_id):
    from app.worker.executor import execute_generate_job

    return execute_generate_job(job_id)


def test_quick_image_to_video_mock_chain(env):
    db, settings = env

    # 1) 对话内文生图：快捷分支创建无镜头 generate_keyframe 任务并 mock 执行出图
    img_res = agent_mod._try_quick_generate(db, SESSION_ID, "生成一只橘猫的图片", [])
    assert img_res is not None
    db.commit()
    img_job_id = img_res["job_id"]
    img_out = _run_job(img_job_id)
    assert img_out["ok"] is True, img_out
    db.expire_all()
    img_job = db.get(Job, img_job_id)
    assert img_job.status == "succeeded", (img_job.error_code, img_job.error_msg)
    img_asset = (
        db.query(Asset).filter(Asset.source_job_id == img_job.id).one()
    )
    assert img_asset.asset_type == "keyframe"
    assert Path(img_asset.file_path).is_file()

    # 图片产物回写消息带 artifacts（前端 ArtifactGallery 据此渲染「用这张图生成视频」按钮）
    img_msg = (
        db.query(AgentMessage)
        .filter(AgentMessage.session_id == SESSION_ID, AgentMessage.role == "assistant")
        .order_by(AgentMessage.seq.desc())
        .first()
    )
    assert img_msg is not None
    arts = (img_msg.payload or {}).get("artifacts", [])
    assert any(a.get("kind") == "keyframe" and a.get("asset_id") == img_asset.id for a in arts)

    # 2) 模拟前端点击按钮：读取 /assets/{id}/file 字节并 POST /attachments 转存为附件
    root = agent_mod._attachment_root(SESSION_ID)
    root.mkdir(parents=True, exist_ok=True)
    ext = Path(img_asset.file_path).suffix or ".png"
    att_id = "d" * 32 + ext
    shutil.copyfile(img_asset.file_path, root / att_id)
    attachment = {
        "id": att_id,
        "name": att_id,
        "size": (root / att_id).stat().st_size,
        "mime": "image/png",
    }

    # 3) 用户补描述后发送（带视频关键词）：命中参考图生视频快捷分支
    vid_res = agent_mod._try_quick_generate(
        db, SESSION_ID, "用这张图生成视频，让橘猫在草地上奔跑", [attachment]
    )
    assert vid_res is not None
    db.commit()
    vid_job = db.get(Job, vid_res["job_id"])
    assert vid_job.job_type == "generate_clip"
    assert vid_job.shot_id is None
    assert vid_job.params["width"] == 1088 and vid_job.params["height"] == 1920
    assert vid_job.params["__media__"] == {"ref_image": str(root / att_id)}
    wf = db.get(Workflow, vid_job.workflow_id)
    assert wf.name in REF2VA_WORKFLOWS

    # 4) mock 执行真实内置 Ref2VA 工作流并落库 clip 资产
    vid_out = _run_job(vid_job.id)
    assert vid_out["ok"] is True, vid_out
    db.expire_all()
    vid_job = db.get(Job, vid_job.id)
    assert vid_job.status == "succeeded", (vid_job.error_code, vid_job.error_msg)
    clip = (
        db.query(Asset)
        .filter(Asset.source_job_id == vid_job.id, Asset.asset_type == "clip")
        .one()
    )
    assert Path(clip.file_path).is_file() and Path(clip.file_path).stat().st_size > 0

    # 视频产物回写消息：clip 以非图片 artifact 呈现（前端沿用兜底卡片/链接渲染）
    db.expire_all()
    vid_msg = (
        db.query(AgentMessage)
        .filter(AgentMessage.session_id == SESSION_ID, AgentMessage.role == "assistant")
        .order_by(AgentMessage.seq.desc())
        .first()
    )
    vid_arts = (vid_msg.payload or {}).get("artifacts", [])
    assert any(a.get("kind") == "clip" and a.get("asset_id") == clip.id for a in vid_arts)
