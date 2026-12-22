"""F9 回归清单（原始 Plan 第 23 节 29 项）无覆盖 / 仅间接覆盖项的最小冒烟测试。

不经 Agent：直接构造 tmp 库数据并调用**原有接口**（``TestClient`` + ``app``），
证明新增 Agent Runtime 后原有能力本身未退化。

覆盖缺口（详见 ``docs/agent-runtime/scenario-matrix.md``）：
- BGM 片段 ``POST /api/audio/segments/{id}/regenerate`` → ``generate_bgm`` Job；
- SFX 片段 → 422 ``sfx_provider_not_configured``；
- 项目 ``audio-config`` 的 ``bgm_enabled`` / ``sfx_enabled`` 开关持久化；
- 原有配置 ``GET/PUT /api/settings`` 读写并写回 ``runtime_settings.json``。

TTS 片段 generate_audio 已由 ``test_audio_policy.py::test_regenerate_dedup_by_segment``
与 ``test_tts_workflow_resolution.py`` 覆盖，此处仅作一条对照冒烟。
"""
from __future__ import annotations

from datetime import UTC, datetime

from tests.scenarios.harness import env  # noqa: F401  # pytest fixture 共享


def _now():
    return datetime.now(UTC).replace(tzinfo=None)


def _segment(factory, project_id: str, track_type: str, text: str):
    from app.models import ids
    from app.models.audio import AudioSegment

    db = factory()
    try:
        seg = AudioSegment(
            id=ids.audio_segment_id(),
            project_id=project_id,
            episode=1,
            shot_id=None,
            track_type=track_type,
            segment_type="bgm" if track_type == "bgm" else "sfx",
            text=text,
            generation_status="pending",
            review_status="pending",
            version=1,
        )
        db.add(seg)
        db.commit()
        return seg.id
    finally:
        db.close()


def _bgm_workflow(factory) -> str:
    from app.models import ids
    from app.models.production import Workflow

    db = factory()
    try:
        wf = Workflow(
            id=ids.workflow_id(),
            name="回归冒烟 BGM 工作流",
            workflow_type="bgm",
            definition={},
            is_default=True,
            is_builtin=True,
            version=1,
            created_at=_now(),
        )
        db.add(wf)
        db.commit()
        return wf.id
    finally:
        db.close()


def _jobs(factory, project_id: str):
    from sqlalchemy import select

    from app.models import Job

    db = factory()
    try:
        return list(
            db.scalars(select(Job).where(Job.project_id == project_id).order_by(Job.created_at)).all()
        )
    finally:
        db.close()


def test_bgm_segment_regenerate_queues_generate_bgm_job(env):  # noqa: F811
    client, factory = env["client"], env["factory"]
    project_id = client.post(
        "/api/projects", json={"name": "回归-BGM", "aspect_ratio": "16:9"}
    ).json()["id"]
    _bgm_workflow(factory)
    seg_id = _segment(factory, project_id, "bgm", "轻快的钢琴背景音乐")

    r = client.post(f"/api/audio/segments/{seg_id}/regenerate", json={"duration": 15})
    assert r.status_code == 202, r.text
    body = r.json()
    assert body["job_type"] == "generate_bgm"
    assert body["segment_id"] == seg_id

    jobs = _jobs(factory, project_id)
    assert len(jobs) == 1
    job = jobs[0]
    assert job.id == body["job_id"]
    assert job.job_type == "generate_bgm"
    assert job.status == "queued"
    assert job.workflow_id is not None
    assert job.params["bgm_style"] == "轻快的钢琴背景音乐"
    assert job.params["duration"] == 15
    assert job.input_snapshot["audio_segment_id"] == seg_id


def test_bgm_segment_without_workflow_is_rejected(env):  # noqa: F811
    client, factory = env["client"], env["factory"]
    project_id = client.post(
        "/api/projects", json={"name": "回归-BGM-无工作流", "aspect_ratio": "16:9"}
    ).json()["id"]
    seg_id = _segment(factory, project_id, "bgm", "悬疑氛围")

    r = client.post(f"/api/audio/segments/{seg_id}/regenerate", json={})
    assert r.status_code == 422
    assert r.json()["detail"]["code"] == "no_matching_workflow"
    assert _jobs(factory, project_id) == []


def test_sfx_segment_rejected_until_provider_configured(env):  # noqa: F811
    client, factory = env["client"], env["factory"]
    project_id = client.post(
        "/api/projects", json={"name": "回归-SFX", "aspect_ratio": "16:9"}
    ).json()["id"]
    seg_id = _segment(factory, project_id, "sfx", "关门声")

    r = client.post(f"/api/audio/segments/{seg_id}/regenerate", json={})
    assert r.status_code == 422
    assert r.json()["detail"]["code"] == "sfx_provider_not_configured"
    assert _jobs(factory, project_id) == []


def test_audio_config_bgm_sfx_switches_persist(env):  # noqa: F811
    client = env["client"]
    project_id = client.post(
        "/api/projects", json={"name": "回归-音频开关", "aspect_ratio": "16:9"}
    ).json()["id"]

    cfg = client.get(f"/api/audio/projects/{project_id}/audio-config").json()["audio_config"]
    assert cfg["bgm_enabled"] is True
    assert cfg["sfx_enabled"] is True

    r = client.put(
        f"/api/audio/projects/{project_id}/audio-config",
        json={"audio_config": {"bgm_enabled": False, "sfx_enabled": False}},
    )
    assert r.status_code == 200, r.text
    assert r.json()["audio_config"]["bgm_enabled"] is False
    assert r.json()["audio_config"]["sfx_enabled"] is False

    cfg = client.get(f"/api/audio/projects/{project_id}/audio-config").json()["audio_config"]
    assert cfg["bgm_enabled"] is False
    assert cfg["sfx_enabled"] is False


def test_legacy_settings_get_put_roundtrip_and_persist(env, monkeypatch, tmp_path):  # noqa: F811
    """原有配置接口：GET/PUT /api/settings 读写并写回运行时配置文件。"""
    import json

    import app.core.config as config_mod

    settings_file = tmp_path / "runtime_settings.json"
    monkeypatch.setattr(config_mod, "_runtime_settings_path", lambda: settings_file)
    client = env["client"]

    r = client.get("/api/settings")
    assert r.status_code == 200, r.text
    before = r.json()
    assert "llm_model" in before and "comfyui_base_url" in before
    old_batch = before["max_episodes_per_batch"]

    r = client.put("/api/settings", json={"max_episodes_per_batch": 7})
    assert r.status_code == 200, r.text
    assert r.json()["max_episodes_per_batch"] == 7

    r = client.get("/api/settings")
    assert r.json()["max_episodes_per_batch"] == 7

    # 写回运行时配置文件（重启后保留的依据）
    assert settings_file.exists()
    persisted = json.loads(settings_file.read_text(encoding="utf-8"))
    assert persisted["max_episodes_per_batch"] == 7

    # 还原，避免污染同进程其它用例
    r = client.put("/api/settings", json={"max_episodes_per_batch": old_batch})
    assert r.status_code == 200, r.text
    assert r.json()["max_episodes_per_batch"] == old_batch
