"""RefGen P2：对话内参考图生视频快捷生成分支测试。

覆盖：
- 分支判定：无参考图纯文字视频继续拒绝；带参考图视频放行；带参考图图片保持原行为；
  音频/配音/音乐与分镜/资产等管线语义不进入快捷通道
- 工作流挑选：仅选声明 reference_to_video 且槽位含 ref_image 的视频工作流，
  排除首尾帧（FLF2V）等无 ref_image 槽位的工作流
- 任务参数：无镜头 generate_clip 必须带 width/height（执行器不自动注入）+ length 默认值，
  首张参考图绑 ref_image，不占用 ref_prev_frame
- 审批留痕（Q5）：落 approved AgentConfirmation 并以同一 confirmation 关联任务幂等键，
  不留待审批项在审批面板
"""
from datetime import datetime

import pytest
from sqlalchemy.orm import sessionmaker

from app.api.v1 import agent as agent_mod
from app.api.v1.agent import (
    _pick_quick_workflow,
    _quick_video_params,
    _try_quick_generate,
    _wants_quick_generation,
)
from app.core.config import Settings
from app.core.database import make_engine
from app.models import (
    AgentConfirmation,
    AgentMessage,
    AgentSession,
    AgentTask,
    Base,
    Job,
    Project,
    TaskStage,
    Workflow,
    ids,
)
from app.services import approvals
from app.services.workflow.seeding import seed_builtin_workflows

REF2VA_WORKFLOWS = {
    "wf_video_h3_ref2va_quality_5s",
    "wf_video_h3_ref2va_quality_10s",
}


@pytest.fixture()
def env(tmp_path, monkeypatch):
    engine = make_engine(f"sqlite:///{tmp_path / 'quick_video.db'}")
    Base.metadata.create_all(engine)
    SessionLocal = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    import app.core.database as db_mod

    monkeypatch.setattr(db_mod, "engine", engine)
    monkeypatch.setattr(db_mod, "SessionLocal", SessionLocal)
    settings = Settings(
        render_mock=True,
        media_dir=tmp_path / "media",
        data_dir=tmp_path / "data",
    )
    monkeypatch.setattr(agent_mod, "get_settings", lambda: settings)
    db = SessionLocal()
    seed_builtin_workflows(db)
    now = datetime.now()
    db.add(AgentSession(id="ags_qv", title="快捷视频测试", status="active",
                        created_at=now, updated_at=now))
    db.commit()
    try:
        yield db, settings
    finally:
        db.close()


def _image_attachment(settings, session_id="ags_qv", hex_name="a" * 32):
    root = agent_mod._attachment_root(session_id)
    root.mkdir(parents=True, exist_ok=True)
    att_id = f"{hex_name}.png"
    (root / att_id).write_bytes(b"\x89PNG\r\n\x1a\n")
    return {
        "id": att_id,
        "name": att_id,
        "url": f"/api/agent/sessions/{session_id}/attachments/{att_id}",
        "size": 8,
        "mime": "image/png",
    }


def _audio_attachment(settings, session_id="ags_qv"):
    root = agent_mod._attachment_root(session_id)
    root.mkdir(parents=True, exist_ok=True)
    att_id = "b" * 32 + ".mp3"
    (root / att_id).write_bytes(b"ID3")
    return {"id": att_id, "name": att_id, "size": 3, "mime": "audio/mpeg"}


def test_quick_branch_decision_matrix():
    # 无参考图纯文字视频继续拒绝，回落原流程
    assert _wants_quick_generation("生成一段视频", False) is False
    assert _wants_quick_generation("帮我做个短片", False) is False
    # 带参考图视频放行
    assert _wants_quick_generation("用这张图生成视频", True) is True
    assert _wants_quick_generation("根据参考图生成一段动画", True) is True
    # 带参考图图片保持原行为
    assert _wants_quick_generation("生成一张图片", True) is True
    assert _wants_quick_generation("", True) is True
    # 无参考图图片请求保持原行为
    assert _wants_quick_generation("生成一张小狗的图片", False) is True
    # 音频类不进入快捷视频通道
    assert _wants_quick_generation("生成一段音频", True) is False
    assert _wants_quick_generation("给视频配音", True) is False
    assert _wants_quick_generation("做一段背景音乐", True) is False
    # 管线语义优先于视频关键词
    assert _wants_quick_generation("用这张图生成视频并合成导出", True) is False
    assert _wants_quick_generation("为第3镜生成分镜视频", True) is False
    # 数字人口播 / 唱歌 必须回落到 talking/sing 处理器，不能被「…视频」误当参考图生视频
    assert _wants_quick_generation("让数字人唱这首歌，生成唱歌视频", True) is False
    assert _wants_quick_generation("用这张图做数字人口播视频", True) is False
    assert _wants_quick_generation("演唱歌曲的视频", True) is False


def test_audio_attachment_does_not_trigger_quick_video(env):
    db, settings = env
    att = _audio_attachment(settings)
    assert _try_quick_generate(db, "ags_qv", "生成一段视频", [att]) is None
    assert db.query(Job).count() == 0


def test_pick_quick_video_workflow_requires_ref_image_slot(env):
    db, _ = env
    # 干扰项：FLF2V 能力声明同样带 reference_to_video，但槽位只有 first/last frame，
    # 且排在最前（is_default=True），必须被排除
    decoy = Workflow(
        id=ids.workflow_id(),
        name="首尾帧视频干扰项",
        workflow_type="video",
        status="published",
        is_default=True,
        is_builtin=True,
        version=1,
        definition={},
        capabilities={
            "generation_modes": [
                "text_to_video", "image_to_video", "reference_to_video",
                "first_last_frame_to_video",
            ],
            "reference": {
                "slots": [
                    {"param": "first_frame", "media_type": "image"},
                    {"param": "last_frame", "media_type": "image"},
                ],
            },
        },
    )
    db.add(decoy)
    db.commit()

    wf = _pick_quick_workflow(db, need_reference=True, need_video=True)
    assert wf is not None
    assert wf.id != decoy.id
    assert wf.name in REF2VA_WORKFLOWS
    assert wf.workflow_type == "video"
    assert wf.status == "published"


def test_quick_video_creates_shotless_clip_job_with_required_params(env):
    db, settings = env
    att = _image_attachment(settings)
    result = _try_quick_generate(db, "ags_qv", "用这张图生成视频", [att])
    assert result is not None
    db.commit()

    job = db.get(Job, result["job_id"])
    assert job is not None
    assert job.job_type == "generate_clip"
    assert job.shot_id is None
    assert job.status == "queued"
    wf = db.get(Workflow, job.workflow_id)
    assert wf.name in REF2VA_WORKFLOWS

    # 必填宽高 + 默认时长必须写入 params（无镜头任务执行器不会自动注入）
    assert job.params["__quick_generate__"] is True
    assert job.params["prompt"] == "用这张图生成视频"
    assert job.params["width"] == 1088
    assert job.params["height"] == 1920
    assert job.params["length"] in (124, 243)
    # 首个参考图绑 ref_image，不占用 ref_prev_frame
    media = job.params["__media__"]
    assert set(media) == {"ref_image"}
    assert media["ref_image"].endswith(att["id"])

    # 草稿项目 + 统一 Task/Stage（视频阶段）
    project = db.get(Project, job.project_id)
    assert project.name == "随手生成"
    assert project.aspect_ratio == "9:16"
    stage = db.query(TaskStage).filter(TaskStage.job_id == job.id).one()
    assert stage.stage_key == "generate_clip"
    assert stage.stage_name == "视频生成"

    # 回复文案指明视频生成
    assert "参考图生视频" in result["reply"]

    # Q5：approved 审批留痕 + 任务幂等键绑定，不留待审批项
    confirmation = db.query(AgentConfirmation).one()
    assert confirmation.status == "approved"
    assert confirmation.tool_name == "run_generate"
    assert confirmation.execution_ref == job.id
    assert job.request_key == f"agc:{confirmation.id}"
    agent_task = db.get(AgentTask, confirmation.task_id)
    assert agent_task is not None
    assert agent_task.status == "completed"
    approval_msgs = (
        db.query(AgentMessage)
        .filter(AgentMessage.session_id == "ags_qv", AgentMessage.role == "approval")
        .all()
    )
    assert len(approval_msgs) == 1
    assert approval_msgs[0].payload["confirmation_id"] == confirmation.id
    assert approvals.list_pending(db, "ags_qv") == []


def test_quick_video_params_orient_by_aspect_ratio(env):
    db, _ = env
    wf = _pick_quick_workflow(db, need_reference=True, need_video=True)
    assert wf is not None
    assert _quick_video_params(wf, "9:16") == {"width": 1088, "height": 1920,
                                                "length": _quick_video_params(wf, "9:16")["length"]}
    landscape = _quick_video_params(wf, "16:9")
    assert (landscape["width"], landscape["height"]) == (1920, 1088)
    square = _quick_video_params(wf, "1:1")
    assert square["width"] == square["height"] == 1088


def test_quick_image_branch_unchanged(env):
    db, settings = env
    att = _image_attachment(settings)
    result = _try_quick_generate(db, "ags_qv", "生成一张小狗的图片", [att])
    assert result is not None
    db.commit()

    job = db.get(Job, result["job_id"])
    assert job.job_type == "generate_keyframe"
    assert job.shot_id is None
    assert job.params["__quick_generate__"] is True
    assert "width" not in job.params and "height" not in job.params
    # 图生图：参考图附件绑定到图片工作流声明的槽位
    assert job.params["__media__"]
    wf = db.get(Workflow, job.workflow_id)
    assert wf.workflow_type == "image"
    stage = db.query(TaskStage).filter(TaskStage.job_id == job.id).one()
    assert stage.stage_key == "generate_keyframe"
    assert "图生图" in result["reply"]
