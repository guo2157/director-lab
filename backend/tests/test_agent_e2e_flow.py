"""导演台 Agent 全流程端到端测试。
覆盖（不依赖 LLM，生成请求走意图规则快路径）：
- 镜头目标链路：chat『为第 N 镜生成关键帧』→ 审批记录 → 批准 → 执行 → 任务创建
- clip 链路：镜头无有效分镜图时拦截，生成出分镜图后放行
- 实体目标链路：chat 含 chr_ ID → 实体生成申请 → 批准执行 → 任务参数含归属键与模板提示词
- 异常路径：未关联项目、跨项目实体、重复裁决 409、重复执行幂等复用、未批准执行被拦

阶段审核机制已于 2026-11 取消：不再有 assets_review / keyframe_confirmed 门禁，
闸口只看产物是否真实生成（当前有效版本 + 来源任务 succeeded + 文件存在）。
"""
import tempfile
from datetime import datetime
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.core.database import make_engine
from app.main import app
from app.models import Base, ids


@pytest.fixture()
def client(tmp_path, monkeypatch):
    db_file = tmp_path / "e2e.db"
    engine = make_engine(f"sqlite:///{db_file}")
    Base.metadata.create_all(engine)
    import app.core.database as db_mod

    monkeypatch.setattr(db_mod, "engine", engine)
    from sqlalchemy.orm import sessionmaker

    monkeypatch.setattr(
        db_mod,
        "SessionLocal",
        sessionmaker(bind=engine, autoflush=False, expire_on_commit=False),
    )
    # 生成请求不再走规则快路径（改由 LLM 结构化识别），测试环境无 LLM：
    # 为意图识别打桩，生成类消息固定判定为 generate_request（GUIDE 路由）
    import app.services.intent_router as ir_mod
    from app.services.intent_router import IntentResult

    def _fake_classify(content, **kwargs):
        return IntentResult(
            "generate_request",
            "测试桩：生成请求",
            risk_level="medium",
            confidence=1.0,
            source="test_stub",
        )

    monkeypatch.setattr(ir_mod, "classify_intent", _fake_classify)
    return TestClient(app)


@pytest.fixture()
def project_env(client, tmp_path):
    """完整项目环境：项目（审核通过）+ 场景（含基准图）+ 镜头 + 角色 + image/video 工作流。"""
    from app.models import Character, Project, Scene, Shot, Workflow, ids
    from app.models import Asset
    import app.core.database as db_mod

    session = db_mod.SessionLocal()
    now = datetime.now()
    project = Project(
        id=ids.project_id(),
        name="端到端项目",
        aspect_ratio="9:16",
        creation_type="script",
        status="active",
        created_at=now,
        updated_at=now,
    )
    session.add(project)
    session.commit()

    scene = Scene(id=ids.scene_id(), project_id=project.id, episode=1, seq=1, title="场景一")
    session.add(scene)
    session.commit()

    media = tmp_path / "media"
    media.mkdir(exist_ok=True)
    baseline_file = media / "baseline.png"
    baseline_file.write_bytes(b"x")
    baseline = Asset(
        id=ids.asset_id(),
        project_id=project.id,
        asset_type="scene",
        name="场景一基准图",
        version=1,
        file_path=str(baseline_file),
        validity="current",
    )
    scene.baseline_asset_id = baseline.id
    session.add(baseline)

    portrait_file = media / "portrait.png"
    portrait_file.write_bytes(b"x")
    portrait = Asset(
        id=ids.asset_id(),
        project_id=project.id,
        asset_type="character",
        name="主角定妆图",
        version=1,
        file_path=str(portrait_file),
        validity="current",
    )
    session.add(portrait)
    session.flush()

    shot = Shot(
        id=ids.shot_id(), scene_id=scene.id, episode=1, seq=1, shot_kind="normal", duration=3
    )
    character = Character(
        id=ids.character_id(),
        project_id=project.id,
        name="主角",
        appearance="黑发少年，穿蓝色外套",
        description="故事的主人公",
    )
    image_wf = Workflow(
        id=ids.workflow_id(),
        name="默认图像工作流",
        workflow_type="image",
        is_default=True,
        is_builtin=True,
        version=1,
        definition={},
    )
    video_wf = Workflow(
        id=ids.workflow_id(),
        name="默认视频工作流",
        workflow_type="video",
        is_default=True,
        is_builtin=True,
        version=1,
        definition={},
    )
    tts_wf = Workflow(
        id=ids.workflow_id(),
        name="默认语音工作流",
        workflow_type="tts",
        is_default=True,
        is_builtin=True,
        version=1,
        definition={},
    )
    session.add_all([shot, character, image_wf, video_wf, tts_wf])
    session.flush()
    character.portrait_asset_id = portrait.id

    # 补齐状态机前置状态：剧本版本 + 评估哈希一致 + parse 任务已成功，
    # 使 derive_progress 推进到 keyframes 阶段（公共资产已生成完成；
    # 阶段审核已于 2026-11 取消，不再需要 assets_review_status）
    from app.models import Job, ParseVersion, ScriptVersion

    script_text = "第一场：主角在河边。"
    script_hash = __import__("hashlib").sha256(script_text.encode("utf-8")).hexdigest()
    script_version = ScriptVersion(
        id=ids.script_version_id(),
        project_id=project.id,
        version=1,
        content_snapshot=script_text,
        content_hash=script_hash,
        created_at=now,
    )
    session.add(script_version)
    session.flush()
    project.current_script_version_id = script_version.id
    project.estimated_text_hash = script_hash
    parse_version = ParseVersion(
        id=ids.parse_version_id(), project_id=project.id, script_version_id=script_version.id,
        version=1, status="current", script_hash=script_hash, created_at=now,
    )
    session.add(parse_version)
    session.flush()
    project.current_parse_version_id = parse_version.id
    session.add(
        Job(
            id=ids.job_id(),
            project_id=project.id,
            job_type="parse",
            status="succeeded",
            created_at=now,
        )
    )
    session.commit()
    out = {
        "project_id": project.id,
        "scene_id": scene.id,
        "shot_id": shot.id,
        "character_id": character.id,
    }
    session.close()
    return out


def _make_session(client, project_id=None):
    payload = {"title": "端到端会话"}
    if project_id:
        payload["project_id"] = project_id
    r = client.post("/api/agent/sessions", json=payload)
    assert r.status_code == 201, r.text
    return r.json()["id"]


def _chat(client, sid, content):
    r = client.post(f"/api/agent/sessions/{sid}/chat", json={"content": content})
    assert r.status_code == 200, r.text
    return r.json()


def test_e2e_keyframe_flow(client, project_env):
    """镜头目标全链路：chat 生成请求 → 审批 → 批准 → 执行 → 任务创建。"""
    sid = _make_session(client, project_env["project_id"])

    # 1. chat 发起生成请求（规则快路径命中，无需 LLM）
    resp = _chat(client, sid, f"为第 1 镜生成关键帧")
    assistant = resp["assistant_message"]
    approval = (assistant.get("payload") or {}).get("approval") or {}
    assert approval.get("ok") is True, assistant["content"]
    confirmation_id = approval["confirmation_id"]

    # 2. 审批面板可见待审记录
    r = client.get(f"/api/agent/sessions/{sid}/approvals")
    assert r.status_code == 200
    assert any(c["confirmation_id"] == confirmation_id for c in r.json()["items"])

    # 3. 未批准先执行被拦（409/400，不建任务）
    r = client.post(f"/api/agent/sessions/{sid}/approvals/{confirmation_id}/execute")
    assert r.status_code in (400, 409)

    # 4. 批准
    r = client.post(
        f"/api/agent/sessions/{sid}/approvals/{confirmation_id}/resolve",
        json={"approve": True, "comment": "同意"},
    )
    assert r.status_code == 200, r.text

    # 5. 执行 → 任务创建
    r = client.post(f"/api/agent/sessions/{sid}/approvals/{confirmation_id}/execute")
    assert r.status_code == 200, r.text
    job_id = r.json()["job_id"]
    assert r.json()["reused"] is False

    # 6. 重复执行幂等复用
    r = client.post(f"/api/agent/sessions/{sid}/approvals/{confirmation_id}/execute")
    assert r.status_code == 200
    assert r.json()["job_id"] == job_id
    assert r.json()["reused"] is True

    # 7. 重复裁决被拒（409）
    r = client.post(
        f"/api/agent/sessions/{sid}/approvals/{confirmation_id}/resolve",
        json={"approve": True},
    )
    assert r.status_code == 409


def test_e2e_clip_blocked_then_allowed(client, project_env):
    """clip 链路：镜头无有效分镜图时拦截，生成出分镜图后放行。

    逐镜人工确认（keyframe_confirmed）已取消，闸口改为校验「当前有效分镜图」，
    因此造真实分镜图产物才能放行，只翻确认标记不再生效。
    """
    from app.models import Asset, Job, Shot
    import app.core.database as db_mod

    sid = _make_session(client, project_env["project_id"])

    # 无有效分镜图：申请可建，执行被闸口拦下
    resp = _chat(client, sid, "为第 1 镜生成视频")
    approval = (resp["assistant_message"].get("payload") or {}).get("approval") or {}
    assert approval.get("ok") is True, resp["assistant_message"]["content"]
    cid = approval["confirmation_id"]
    client.post(
        f"/api/agent/sessions/{sid}/approvals/{cid}/resolve",
        json={"approve": True},
    )
    r = client.post(f"/api/agent/sessions/{sid}/approvals/{cid}/execute")
    assert r.status_code == 400, r.text
    assert "keyframe_not_ready" in r.text

    # 造一张真实有效的分镜图后重新走链路：放行
    session = db_mod.SessionLocal()
    now = datetime.now()
    kf_job = Job(
        id=ids.job_id(), project_id=project_env["project_id"],
        shot_id=project_env["shot_id"], job_type="generate_keyframe",
        status="succeeded", created_at=now,
    )
    media = Path(tempfile.mkdtemp())
    kf_file = media / "keyframe.png"
    kf_file.write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 32)
    kf_asset = Asset(
        id=ids.asset_id(), project_id=project_env["project_id"],
        asset_type="keyframe", name="分镜图", version=1,
        file_path=str(kf_file), validity="current", source_job_id=kf_job.id,
    )
    session.add_all([kf_job, kf_asset])
    session.commit()
    session.close()

    resp = _chat(client, sid, "为第 1 镜生成视频")
    approval = (resp["assistant_message"].get("payload") or {}).get("approval") or {}
    assert approval.get("ok") is True
    cid2 = approval["confirmation_id"]
    client.post(
        f"/api/agent/sessions/{sid}/approvals/{cid2}/resolve",
        json={"approve": True},
    )
    r = client.post(f"/api/agent/sessions/{sid}/approvals/{cid2}/execute")
    assert r.status_code == 200, r.text
    assert r.json()["job_type"] == "generate_clip"


def test_e2e_entity_flow(client, project_env):
    """实体目标全链路：chat 含实体 ID → 申请 → 批准执行 → 归属键与模板提示词 → 审核回退。"""
    from app.models import Project
    import app.core.database as db_mod

    sid = _make_session(client, project_env["project_id"])
    ch_id = project_env["character_id"]

    resp = _chat(client, sid, f"为角色 {ch_id} 生成角色图")
    approval = (resp["assistant_message"].get("payload") or {}).get("approval") or {}
    assert approval.get("ok") is True, resp["assistant_message"]["content"]
    cid = approval["confirmation_id"]

    client.post(
        f"/api/agent/sessions/{sid}/approvals/{cid}/resolve",
        json={"approve": True},
    )
    r = client.post(f"/api/agent/sessions/{sid}/approvals/{cid}/execute")
    assert r.status_code == 200, r.text
    job_id = r.json()["job_id"]

    # 任务参数：归属键 + 模板提示词（非空）
    from app.models import Job

    session = db_mod.SessionLocal()
    job = session.get(Job, job_id)
    assert job.params.get("__character_id__") == ch_id
    assert job.shot_id is None
    assert job.params.get("prompt"), "实体生成空 prompt 未兜底"
    assert "主角" in job.params["prompt"]

    # 阶段审核已取消：公共资产重新生成不再写回任何审核状态，
    # 也不再创建审核记录。审核字段保持初始值（schema 默认 pending），
    # 仅作历史兼容，不参与任何门禁判定。
    project = session.get(Project, project_env["project_id"])
    assert project.assets_review_status == "pending"
    assert project.assets_reviewed_at is None
    session.close()


def test_e2e_stage_gate_blocks_early_generate(client, project_env):
    """状态机门禁：项目处于 estimate 阶段（无剧本）时，生成申请被拦截且不建审批记录。"""
    from app.models import Project, Scene
    import app.core.database as db_mod

    # 将项目回退到早于 assets_review 的阶段：清空剧本版本与场景基准图。
    # 注意不能删镜头——derive_progress 规则 1 把『已解析出镜头』视为剧本已可用，
    # 而删掉镜头后『第 1 镜』无法解析，请求会走引导分支而非阶段闸口，断言拿不到 approval。
    # 改为清空场景基准图，让阶段回落到 scenes（早于 keyframe 要求的 assets_review）。
    session = db_mod.SessionLocal()
    project = session.get(Project, project_env["project_id"])
    project.current_script_version_id = None
    project.estimated_text_hash = None
    for sc in session.query(Scene).filter(Scene.project_id == project.id).all():
        sc.baseline_asset_id = None
    session.commit()
    session.close()

    sid = _make_session(client, project_env["project_id"])
    resp = _chat(client, sid, f"为第 1 镜生成关键帧")
    assistant = resp["assistant_message"]
    approval = (assistant.get("payload") or {}).get("approval") or {}
    assert approval.get("ok") is False
    assert approval.get("error_code") == "stage_gate_blocked"
    # 不建审批记录
    r = client.get(f"/api/agent/sessions/{sid}/approvals")
    assert r.status_code == 200
    assert r.json()["items"] == []


def test_e2e_no_project_session(client, project_env):
    """未关联项目的会话：镜头/分镜类生成请求仍如实说明阻塞原因并引导用户创建或关联项目。

    A 方案（2026-11-25）只放开「明确的随手出图」请求（见 test_e2e_quick_image_without_project），
    镜头目标依赖分镜提示词与阶段门禁，禁止默认名静默建正式项目。"""
    # 记录聊天前项目数（project_env 夹具可能已建项目），验证聊天后项目数不增
    import app.core.database as db_mod
    from app.models import Project
    session = db_mod.SessionLocal()
    try:
        count_before = session.query(Project).count()
    finally:
        session.close()
    sid = _make_session(client)
    resp = _chat(client, sid, "为第 1 镜生成关键帧")
    assistant = resp["assistant_message"]
    payload = assistant.get("payload") or {}
    approval = payload.get("approval")
    # 不再自动创建项目：approval 标记 no_project，引导用户明确操作
    assert approval is not None
    assert approval.get("ok") is False
    assert approval.get("error_code") == "no_project"
    assert approval.get("requires_project") is True
    assert "还没有关联项目" in assistant["content"]
    # 验证未创建任何新项目记录（聊天前后项目数不变）
    session = db_mod.SessionLocal()
    try:
        count_after = session.query(Project).count()
        assert count_after == count_before, (
            f"无项目会话不应自动创建项目，聊天前 {count_before} 个，聊天后 {count_after} 个"
        )
    finally:
        session.close()


def test_e2e_quick_image_without_project(client, project_env):
    """A 方案（2026-11-25）：未关联项目时明确的出图请求落到全局草稿项目「随手生成」。

    对话即授权：直接建审批记录（approved）并提交生成任务，不再要求先建正式项目；
    第二次随手出图复用同一个草稿项目，避免项目列表膨胀。
    """
    import app.core.database as db_mod
    from app.models import AgentMessage, Job, Project

    sid = _make_session(client)
    resp = _chat(client, sid, "帮我生成一个小狗的图片")
    assistant = resp["assistant_message"]
    approval = (assistant.get("payload") or {}).get("approval") or {}
    assert approval.get("quick") is True, assistant["content"]
    assert approval.get("project_name") == "随手生成"
    job_id = approval.get("job_id")
    assert job_id
    assert "随手生成" in assistant["content"]

    session = db_mod.SessionLocal()
    try:
        project = session.query(Project).filter(Project.name == "随手生成").one()
        job = session.get(Job, job_id)
        assert job is not None
        assert job.project_id == project.id
        assert (job.params or {}).get("__quick_image__") is True
        assert (job.params or {}).get("prompt") == "小狗"
        # 回归（2026-11-25 线上 500）：审批留痕与助手回复共用 seq 序列，
        # 助手回复必须排在自动审批消息之后，固定 +2 会撞 (session_id, seq) 唯一索引
        roles = [
            m.role
            for m in session.query(AgentMessage)
            .filter(AgentMessage.session_id == sid)
            .order_by(AgentMessage.seq)
        ]
        assert roles == ["user", "approval", "assistant"]
    finally:
        session.close()

    # 第二次随手出图复用同一个草稿项目
    resp2 = _chat(client, sid, "再生成一张海边日落的图片")
    approval2 = (resp2["assistant_message"].get("payload") or {}).get("approval") or {}
    assert approval2.get("project_name") == "随手生成", resp2["assistant_message"]["content"]
    assert approval2.get("prompt") == "海边日落", approval2
    session = db_mod.SessionLocal()
    try:
        assert session.query(Project).filter(Project.name == "随手生成").count() == 1
    finally:
        session.close()


def test_e2e_foreign_entity_rejected(client, project_env):
    """跨项目实体：chat 提示不属于当前项目，不建审批。"""
    from app.models import Character, Project
    import app.core.database as db_mod

    session = db_mod.SessionLocal()
    now = datetime.now()
    other = Project(
        id="prj_otherproject01",
        name="别的项目",
        aspect_ratio="9:16",
        creation_type="script",
        status="active",
        created_at=now,
        updated_at=now,
    )
    session.add(other)
    session.commit()
    foreign = Character(id="chr_foreignchar01", project_id=other.id, name="别人角色")
    session.add(foreign)
    session.commit()
    session.close()

    sid = _make_session(client, project_env["project_id"])
    resp = _chat(client, sid, f"为角色 chr_foreignchar01 生成角色图")
    assistant = resp["assistant_message"]
    approval = (assistant.get("payload") or {}).get("approval")
    assert approval is None
    # 大模型上下文兜底：跨项目实体不再返回固定文案，回复由 LLM 结合项目上下文生成；
    # 契约核心是跨项目实体绝不创建审批申请
    assert assistant["content"]


def test_e2e_shot_prompt_fallback_and_tts(client, project_env):
    """镜头目标参数组装：keyframe 空 prompt 兜底镜头提示词；audio 走 tts_text（台词）。"""
    from app.models import Job, Shot
    import app.core.database as db_mod

    session = db_mod.SessionLocal()
    shot = session.get(Shot, project_env["shot_id"])
    shot.image_prompt = "夜晚的城市街道，霓虹灯"
    shot.video_prompt = "镜头缓慢推进"
    shot.dialogue = "今天天气不错"
    session.commit()
    session.close()

    sid = _make_session(client, project_env["project_id"])

    # keyframe：未提供 prompt 时兜底 shot.image_prompt
    resp = _chat(client, sid, "为第 1 镜生成关键帧")
    approval = (resp["assistant_message"].get("payload") or {}).get("approval") or {}
    cid = approval["confirmation_id"]
    client.post(f"/api/agent/sessions/{sid}/approvals/{cid}/resolve", json={"approve": True})
    r = client.post(f"/api/agent/sessions/{sid}/approvals/{cid}/execute")
    assert r.status_code == 200, r.text

    session = db_mod.SessionLocal()
    job = session.get(Job, r.json()["job_id"])
    # keyframe 提示词由编译器产出（2026-12-15：解析期 image_prompt 只列主角色，
    # 与多角色镜头的人数约束冲突，实证会把同一角色画两遍），不再回退 image_prompt
    assert "任务：生成镜头" in (job.params.get("prompt") or "")
    session.close()

    # audio：参数走 tts_text（台词），不是图像提示词
    resp = _chat(client, sid, "为第 1 镜生成配音")
    approval = (resp["assistant_message"].get("payload") or {}).get("approval") or {}
    assert approval.get("ok") is True, resp["assistant_message"]["content"]
    cid2 = approval["confirmation_id"]
    client.post(f"/api/agent/sessions/{sid}/approvals/{cid2}/resolve", json={"approve": True})
    r = client.post(f"/api/agent/sessions/{sid}/approvals/{cid2}/execute")
    assert r.status_code == 200, r.text

    session = db_mod.SessionLocal()
    job2 = session.get(Job, r.json()["job_id"])
    assert job2.params.get("tts_text") == "今天天气不错"
    session.close()


def test_e2e_repeat_request_reuses_confirmation(client, project_env):
    """同会话同入参重复申请：复用同一条待审记录（幂等）。"""
    sid = _make_session(client, project_env["project_id"])
    resp1 = _chat(client, sid, "为第 1 镜生成关键帧")
    resp2 = _chat(client, sid, "为第 1 镜生成关键帧")
    a1 = (resp1["assistant_message"].get("payload") or {}).get("approval") or {}
    a2 = (resp2["assistant_message"].get("payload") or {}).get("approval") or {}
    assert a1.get("ok") and a2.get("ok")
    assert a1["confirmation_id"] == a2["confirmation_id"]


def test_e2e_quick_generate_creates_real_job_and_result_message(client):
    """无项目的『生成一张小狗的图片』：真实创建生成任务，完成后回写图片到会话气泡。"""
    import app.core.database as db_mod
    from app.models import Asset, AgentSession, Job, Project, Workflow, ids
    from app.models.agent import AgentMessage
    from app.models.task import Task
    from app.services import task_orchestrator as to

    db = db_mod.SessionLocal()
    db.add(
        Workflow(
            id=ids.workflow_id(),
            name="随手文生图",
            workflow_type="image",
            version=1,
            definition={},
            status="published",
            is_builtin=True,
            capabilities={"generation_modes": ["text_to_image"], "reference_slots": []},
        )
    )
    db.commit()
    db.close()

    sid = _make_session(client)
    resp = _chat(client, sid, "生成一张小狗的图片")
    approval = (resp["assistant_message"].get("payload") or {}).get("approval") or {}
    assert approval.get("quick_generate") is True, resp["assistant_message"]["content"]
    assert "完成后图片会直接出现在这条对话里" in resp["assistant_message"]["content"]

    db = db_mod.SessionLocal()
    job = db.get(Job, approval["job_id"])
    assert job is not None and job.status == "queued"
    assert job.params["__quick_generate__"] is True
    assert job.params["prompt"] == "生成一张小狗的图片"
    assert job.shot_id is None
    project = db.get(Project, job.project_id)
    assert project.name == "随手生成"
    task = (
        db.query(Task)
        .filter(Task.session_id == sid, Task.task_type == "generate")
        .one()
    )
    # 产物消息只引用真实资产行（据此生成可播放/可下载地址），此处补上产出行
    db.add(
        Asset(
            id="ast_quick",
            project_id=job.project_id,
            asset_type="keyframe",
            name="quick.png",
            version=1,
            file_path="data/media/quick.png",
            source_job_id=job.id,
            validity="current",
        )
    )
    db.commit()

    # 模拟 worker 完成：桥接回写结果图片，气泡据此渲染缩略图
    to.bridge_job_event(
        db,
        job_id=job.id,
        event_type="job.finished",
        payload={
            "status": "succeeded",
            "result": {
                "assets": [
                    {"asset_id": "ast_quick", "asset_type": "keyframe", "out_name": "quick.png"}
                ],
            },
        },
    )
    assert db.get(Task, task.id).status == "completed"
    msg = (
        db.query(AgentMessage)
        .filter(AgentMessage.session_id == sid, AgentMessage.role == "assistant")
        .order_by(AgentMessage.seq.desc())
        .first()
    )
    assert msg.payload["asset_refs"][0]["asset_id"] == "ast_quick"
    assert db.get(AgentSession, sid) is not None
    db.close()


@pytest.fixture(params=["v1", "v2"], autouse=True)
def _chat_pipeline_mode(request, monkeypatch):
    """RS3b/RS4：同一批端到端用例在 v1/v2 两种管线下各跑一遍。"""
    from app.core.config import clear_settings_cache

    if request.param == "v2":
        monkeypatch.setenv("DLAB_AGENT_CHAT_PIPELINE_V2", "true")
    else:
        monkeypatch.delenv("DLAB_AGENT_CHAT_PIPELINE_V2", raising=False)
    clear_settings_cache()
    yield request.param
    clear_settings_cache()
