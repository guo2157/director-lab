"""按分镜装配成片（服务层 + 接口），真实 ffmpeg/文件落盘验证。"""
from __future__ import annotations

import subprocess
from datetime import UTC, datetime
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from PIL import Image
from sqlalchemy.orm import sessionmaker

from app.core.database import make_engine
from app.models import Base
from app.models.mv import MvSegment, MvTask
from app.mv import api as mv_api
from app.mv import media as mv_media
from app.mv import timeline


def _wav(path, seconds):
    subprocess.run(
        ["ffmpeg", "-y", "-v", "error", "-nostdin", "-f", "lavfi",
         "-i", f"sine=frequency=440:duration={seconds}", "-c:a", "pcm_s16le", str(path)],
        check=True, capture_output=True, timeout=60,
    )
    return path


def _video(path, seconds, color=(90, 40, 40)):
    still = path.with_suffix(".png")
    Image.new("RGB", (320, 240), color=color).save(still)
    timeline.compose_kenburns_clip(still, path, duration_ms=int(seconds * 1000), width=320, height=240)
    return path


@pytest.fixture()
def env(tmp_path, monkeypatch):
    media_dir = tmp_path / "media"
    media_dir.mkdir()
    engine = make_engine(f"sqlite:///{tmp_path / 'render.db'}")
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    task_id = "task_render"
    task_dir = media_dir / "mv" / task_id
    task_dir.mkdir(parents=True)
    audio = _wav(task_dir / "audio.wav", 2.0)
    (task_dir / "broll.png")
    Image.new("RGB", (320, 240), color=(30, 120, 30)).save(task_dir / "broll.png")
    seg_video = _video(task_dir / "seg_001.mp4", 1.0)
    seg_video2 = _video(task_dir / "seg_002.mp4", 1.0, color=(40, 60, 140))

    db = factory()
    db.add(
        MvTask(
            id=task_id, machine_id="test-machine", task_type="digital",
            status="generated", aspect_ratio="9:16", fingerprint="f" * 64,
            audio_hash="h" * 64, audio_path=str(audio), audio_duration_ms=2000,
            created_at=datetime.now(UTC).replace(tzinfo=None),
        )
    )
    db.flush()
    db.add(
        MvSegment(
            id="seg_1", task_id=task_id, seq=1, start_ms=0, end_ms=1000,
            target_frames=24, video_path=str(seg_video), status="succeeded",
        )
    )
    db.add(
        MvSegment(
            id="seg_2", task_id=task_id, seq=2, start_ms=1000, end_ms=2000,
            target_frames=24, video_path=str(seg_video2), status="succeeded",
        )
    )
    db.commit()
    db.close()

    settings = type("S", (), {"media_dir": media_dir})()
    monkeypatch.setattr("app.mv.digital_render_service.get_settings", lambda: settings)
    monkeypatch.setattr("app.mv.service.get_settings", lambda: settings)
    monkeypatch.setattr(
        "app.mv.service.video_size", lambda ratio: (320, 240)
    )

    from app.core.database import get_db

    def _override():
        session = factory()
        try:
            yield session
        finally:
            session.close()

    app = FastAPI()
    app.include_router(mv_api.router)
    app.dependency_overrides[get_db] = _override
    monkeypatch.setattr("app.mv.service.get_machine_id", lambda: "test-machine")
    return TestClient(app), factory, media_dir, task_id


def _save_storyboard(client, task_id, shots):
    resp = client.put(f"/api/mv/tasks/{task_id}/storyboard", json={"shots": shots})
    assert resp.status_code == 200, resp.text
    return resp.json()


def test_render_without_storyboard_uses_implicit_presenter_shot(env):
    client, _factory, _media, task_id = env
    resp = client.post(f"/api/mv/tasks/{task_id}/storyboard/render")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["duration_ms"] == 2000
    assert body["shot_count"] == 1 and body["caption_count"] == 0


def test_render_presenter_timeline_from_segments(env):
    client, factory, media_dir, task_id = env
    _save_storyboard(client, task_id, [
        {"shot_type": "presenter", "start_ms": 0, "end_ms": 2000,
         "script_text": "整段主播", "caption_text": "整段主播"},
    ])
    resp = client.post(f"/api/mv/tasks/{task_id}/storyboard/render")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["duration_ms"] == 2000
    assert body["shot_count"] == 1 and body["caption_count"] == 1

    out = media_dir / "mv" / task_id / "digital_timeline.mp4"
    assert out.is_file() and abs(mv_media.probe_duration_ms(out) - 2000) <= 200
    db = factory()
    task = db.get(MvTask, task_id)
    assert task.output_path == out.as_posix() and task.output_duration_ms == 2000
    db.close()


def test_render_mixed_shots_and_caption_switch(env):
    client, _factory, _media, task_id = env
    _save_storyboard(client, task_id, [
        {"shot_type": "presenter", "start_ms": 0, "end_ms": 1000,
         "script_text": "主播", "caption_text": "主播"},
        {"shot_type": "broll_image", "start_ms": 1000, "end_ms": 2000,
         "script_text": "插图", "caption_text": "插图"},
    ])
    # 需要给 broll 镜头挂图片：直接改库（API 暂无素材上传接口）
    _factory_shot_image(env)
    resp = client.post(f"/api/mv/tasks/{task_id}/storyboard/render?burn_captions=false")
    assert resp.status_code == 200, resp.text
    assert resp.json()["burn_captions"] is False
    assert resp.json()["duration_ms"] == 2000


def _factory_shot_image(env):
    _client, factory, media_dir, task_id = env
    from app.models.digital import DigitalShot

    db = factory()
    broll = db.query(DigitalShot).filter(DigitalShot.task_id == task_id, DigitalShot.seq == 2).first()
    broll.image_path = str(media_dir / "mv" / task_id / "broll.png")
    db.commit()
    db.close()
    return db


def test_render_reports_missing_broll_image(env):
    client, _factory, _media, task_id = env
    _save_storyboard(client, task_id, [
        {"shot_type": "presenter", "start_ms": 0, "end_ms": 1000,
         "script_text": "主播", "caption_text": "主播"},
        {"shot_type": "broll_image", "start_ms": 1000, "end_ms": 2000,
         "script_text": "插图", "caption_text": "插图"},
    ])
    resp = client.post(f"/api/mv/tasks/{task_id}/storyboard/render")
    assert resp.status_code == 422
    detail = resp.json()["detail"]
    # 渲染前逐镜头体检：先报缺料清单（哪一镜缺什么、能否单镜重试），不再只给一条笼统 ValueError
    assert detail["code"] == "digital_shot_material_missing"
    assert "缺少图片素材" in detail["message"]
    assert detail["missing_shots"][0]["seq"] == 2
    assert detail["missing_shots"][0]["shot_type"] == "broll_image"
    assert detail["missing_shots"][0]["missing"] == ["image_missing"]
    assert detail["missing_shots"][0]["retry_action"] == "generate_image"


def test_render_rejects_missing_segments(env):
    client, factory, _media, task_id = env
    db = factory()
    db.query(MvSegment).filter(MvSegment.task_id == task_id).delete()
    db.commit()
    db.close()
    _save_storyboard(client, task_id, [
        {"shot_type": "presenter", "start_ms": 0, "end_ms": 2000,
         "script_text": "主播", "caption_text": "主播"},
    ])
    resp = client.post(f"/api/mv/tasks/{task_id}/storyboard/render")
    assert resp.status_code == 409
    assert resp.json()["detail"]["code"] == "digital_segments_missing"


def test_render_allow_missing_materials_uses_subtitle_placeholder(env):
    client, factory, media_dir, task_id = env
    db = factory()
    db.query(MvSegment).filter(MvSegment.task_id == task_id).delete()
    db.commit()
    db.close()
    _save_storyboard(client, task_id, [
        {"shot_type": "presenter", "start_ms": 0, "end_ms": 2000,
         "script_text": "主播", "caption_text": "主播"},
    ])
    resp = client.post(
        f"/api/mv/tasks/{task_id}/storyboard/render?allow_missing_materials=true"
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["used_placeholder"] is True
    assert [item["seq"] for item in body["placeholder_shots"]] == [1]
    assert body["burn_captions"] is True
    assert body["duration_ms"] == 2000
    out = media_dir / "mv" / task_id / "digital_timeline.mp4"
    assert out.is_file() and abs(mv_media.probe_duration_ms(out) - 2000) <= 200


def _png_bytes(text=False, color=(50, 140, 60)):
    import io

    buf = io.BytesIO()
    Image.new("RGB", (512, 512), color=color).save(buf, format="PNG")
    return buf.getvalue()


def test_upload_shot_image_then_render_mixed(env):
    client, _factory, media_dir, task_id = env
    saved = _save_storyboard(client, task_id, [
        {"shot_type": "presenter", "start_ms": 0, "end_ms": 1000,
         "script_text": "主播", "caption_text": "主播"},
        {"shot_type": "broll_image", "start_ms": 1000, "end_ms": 2000,
         "script_text": "插图", "caption_text": "插图"},
    ])
    presenter_id = saved["shots"][0]["id"]
    broll_id = saved["shots"][1]["id"]

    # 主播镜头不能绑图
    bad = client.post(
        f"/api/mv/tasks/{task_id}/shots/{presenter_id}/image",
        files={"file": ("x.png", _png_bytes(), "image/png")},
    )
    assert bad.status_code == 422 and bad.json()["detail"]["code"] == "digital_shot_material_invalid"

    # 非图片被拒绝
    text = client.post(
        f"/api/mv/tasks/{task_id}/shots/{broll_id}/image",
        files={"file": ("x.txt", b"hello", "text/plain")},
    )
    assert text.status_code == 422

    uploaded = client.post(
        f"/api/mv/tasks/{task_id}/shots/{broll_id}/image",
        files={"file": ("broll.png", _png_bytes(), "image/png")},
    )
    assert uploaded.status_code == 200, uploaded.text
    assert uploaded.json()["image_path"]

    fetched = client.get(f"/api/mv/tasks/{task_id}/shots/{broll_id}/image")
    assert fetched.status_code == 200 and fetched.headers["content-type"].startswith("image/")

    render = client.post(f"/api/mv/tasks/{task_id}/storyboard/render")
    assert render.status_code == 200, render.text
    assert render.json()["duration_ms"] == 2000
    out = media_dir / "mv" / task_id / "digital_timeline.mp4"
    assert out.is_file()


def test_generate_broll_images_endpoint_and_render(env, monkeypatch):
    from app.mv import workflow as mv_workflow

    client, _factory, media_dir, task_id = env
    _save_storyboard(client, task_id, [
        {"shot_type": "presenter", "start_ms": 0, "end_ms": 1000,
         "script_text": "主播", "caption_text": "主播"},
        {"shot_type": "broll_image", "start_ms": 1000, "end_ms": 2000,
         "script_text": "插图", "caption_text": "插图", "visual_brief": "原子结构示意图"},
    ])

    _wf, node_id = mv_workflow.build_broll_workflow(visual_brief="x", aspect_ratio="9:16", seed=1)
    png = _png_bytes(color=(70, 90, 160))

    class _ComfyClient:
        def submit_prompt(self, wf, client_id="x"):
            self.wf = wf
            return "pid_broll"

        def wait_for_job_http(self, prompt_id, poll_deadline=None):
            return True, None

        def get_history(self, prompt_id):
            return {"outputs": {node_id: [{"filename": "broll.png", "subfolder": "", "type": "output"}]}}

        def extract_outputs(self, history):
            return history["outputs"]

        def download_file(self, filename, subfolder="", file_type="output"):
            return png

    fake = _ComfyClient()
    monkeypatch.setattr(
        "app.integrations.comfyui_pool.acquire_client_by_load", lambda: (fake, {"base_url": "http://x"})
    )
    resp = client.post(f"/api/mv/tasks/{task_id}/storyboard/broll-images")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["filled_seqs"] == [2]
    broll_shot = body["shots"][1]
    assert broll_shot["image_path"]
    assert (media_dir / "mv" / task_id / "shots" / f"{broll_shot['id']}.png").is_file()

    render = client.post(f"/api/mv/tasks/{task_id}/storyboard/render")
    assert render.status_code == 200, render.text
    assert render.json()["duration_ms"] == 2000


def test_executor_concatenation_uses_storyboard_timeline(tmp_path, monkeypatch):
    """拼接阶段：digital 且有非 presenter 镜头时改走时间线装配并正常收尾状态。"""
    from datetime import UTC, datetime

    from app.core.database import make_engine
    from app.models import Base
    from app.models.digital import DigitalCaption, DigitalShot
    from app.models.mv import MvSegment, MvTask
    from app.mv import executor

    db_path = tmp_path / "exec.db"
    engine = make_engine(f"sqlite:///{db_path}")
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)

    media_dir = tmp_path / "media"
    task_id = "task_exec"
    task_dir = media_dir / "mv" / task_id
    task_dir.mkdir(parents=True)
    audio = _wav(task_dir / "audio.wav", 2.0)
    seg = _video(task_dir / "seg_001.mp4", 1.0)
    from PIL import Image

    Image.new("RGB", (512, 512), color=(30, 120, 60)).save(task_dir / "broll.png")

    db = factory()
    db.add(
        MvTask(
            id=task_id, machine_id="m", task_type="digital", status="concatenating",
            aspect_ratio="9:16", fingerprint="f" * 64, audio_hash="h" * 64,
            audio_path=str(audio), audio_duration_ms=2000,
            created_at=datetime.now(UTC).replace(tzinfo=None),
        )
    )
    db.flush()
    db.add(
        MvSegment(
            id="seg_x", task_id=task_id, seq=1, start_ms=0, end_ms=1000,
            target_frames=24, video_path=str(seg), status="succeeded",
        )
    )
    for seq, (shot_type, start, end, brief) in enumerate(
        [("presenter", 0, 1000, ""), ("broll_image", 1000, 2000, "示意")], start=1
    ):
        db.add(
            DigitalShot(
                id=f"dsh_exec_{seq}", task_id=task_id, seq=seq, shot_type=shot_type,
                start_ms=start, end_ms=end, script_text="文案", visual_brief=brief,
                caption_text="文案", image_path=str(task_dir / "broll.png") if brief else None,
            )
        )
        db.add(
            DigitalCaption(
                id=f"dcp_exec_{seq}", task_id=task_id, shot_id=f"dsh_exec_{seq}",
                start_ms=start, end_ms=end, text="文案", source="tts", enabled=1,
            )
        )
    db.commit()
    db.close()

    settings = type("S", (), {"media_dir": media_dir, "render_mock": False, "mv_min_free_bytes": 1})()
    monkeypatch.setattr("app.mv.service.get_settings", lambda: settings)
    monkeypatch.setattr("app.mv.digital_render_service.get_settings", lambda: settings)
    monkeypatch.setattr("app.mv.service.video_size", lambda ratio: (320, 240))
    monkeypatch.setattr(executor, "SessionLocal", factory)
    monkeypatch.setattr(executor, "_disk_low", lambda: False)

    executor._execute_concatenation(task_id)

    db = factory()
    task = db.get(MvTask, task_id)
    db.close()
    assert task.status == "succeeded", task.error_message
    assert task.output_path and task.output_path.endswith("digital_timeline.mp4")
    assert task.output_duration_ms == 2000
    assert abs(mv_media.probe_duration_ms(Path(task.output_path)) - 2000) <= 200
    assert not (task_dir / "mv.mp4").exists()


def test_readiness_reports_missing_material_and_retry_generates_image(env, monkeypatch):
    client, _factory, media_dir, task_id = env
    _save_storyboard(client, task_id, [
        {"shot_type": "presenter", "start_ms": 0, "end_ms": 1000,
         "script_text": "主播", "caption_text": "主播"},
        {"shot_type": "broll_image", "start_ms": 1000, "end_ms": 2000,
         "script_text": "插图", "caption_text": "插图"},
    ])

    resp = client.get(f"/api/mv/tasks/{task_id}/storyboard/readiness")
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["ready"] is False
    by_seq = {item["seq"]: item for item in data["shots"]}
    assert by_seq[1]["ready"] is True  # 主播镜头有 succeeded 分段落盘
    assert by_seq[2]["missing"] == ["image_missing"]
    assert by_seq[2]["missing_labels"] == ["缺少图片素材"]
    assert by_seq[2]["retry_action"] == "generate_image"
    assert [item["seq"] for item in data["missing_shots"]] == [2]

    # 单镜重试：模拟配图生成成功（写入文件并绑定到镜头）
    from app.mv import broll as broll_module

    target = media_dir / "mv" / task_id / "broll.png"

    def _fake_generate(db, task, shot):
        shot.image_path = str(target)
        shot.error_code = None
        shot.error_message = None
        db.commit()

    monkeypatch.setattr(broll_module, "generate_shot_broll_image", _fake_generate)
    shot_id = by_seq[2]["shot_id"]
    retried = client.post(f"/api/mv/tasks/{task_id}/shots/{shot_id}/retry")
    assert retried.status_code == 200, retried.text
    body = retried.json()
    assert body["action"] == "generate_image"
    assert body["retried_segment_ids"] == []
    assert body["readiness"]["ready"] is True
    assert body["readiness"]["missing_shots"] == []

    # 缺料清零后合成成片可正常完成
    rendered = client.post(f"/api/mv/tasks/{task_id}/storyboard/render", params={"burn_captions": False})
    assert rendered.status_code == 200, rendered.text
    assert rendered.json()["shot_count"] == 2


def test_retry_rejects_broll_video_and_presenter_without_failed_segment(env):
    client, _factory, _media, task_id = env
    _save_storyboard(client, task_id, [
        {"shot_type": "presenter", "start_ms": 0, "end_ms": 1000,
         "script_text": "主播", "caption_text": "主播"},
        {"shot_type": "broll_video", "start_ms": 1000, "end_ms": 2000,
         "script_text": "视频", "caption_text": "视频"},
    ])
    data = client.get(f"/api/mv/tasks/{task_id}/storyboard/readiness").json()
    by_seq = {item["seq"]: item for item in data["shots"]}
    assert by_seq[2]["missing"] == ["video_missing"]
    assert by_seq[2]["retry_action"] is None

    # broll_video 不支持自动重试
    resp = client.post(f"/api/mv/tasks/{task_id}/shots/{by_seq[2]['shot_id']}/retry")
    assert resp.status_code == 422
    assert resp.json()["detail"]["code"] == "digital_shot_retry_unsupported"

    # 主播镜头没有失败分段时不接受重试
    resp = client.post(f"/api/mv/tasks/{task_id}/shots/{by_seq[1]['shot_id']}/retry")
    assert resp.status_code == 409
    assert resp.json()["detail"]["code"] == "digital_shot_no_failed_segment"


def test_readiness_title_card_needs_no_material(env):
    client, _factory, _media, task_id = env
    _save_storyboard(client, task_id, [
        {"shot_type": "title_card", "start_ms": 0, "end_ms": 2000,
         "script_text": "", "caption_text": "标题", "visual_brief": "副标题"},
    ])
    data = client.get(f"/api/mv/tasks/{task_id}/storyboard/readiness").json()
    assert data["ready"] is True
    assert data["missing_shots"] == []
    assert data["shots"][0]["missing"] == []


def test_async_render_job_reports_progress_and_result(env, monkeypatch):
    client, factory, media_dir, task_id = env
    monkeypatch.setattr(mv_api, "SessionLocal", factory)
    _save_storyboard(client, task_id, [
        {"shot_type": "presenter", "start_ms": 0, "end_ms": 2000,
         "script_text": "整段主播", "caption_text": "整段主播"},
    ])
    start = client.post(f"/api/mv/tasks/{task_id}/storyboard/render/jobs")
    assert start.status_code == 202, start.text
    job_id = start.json()["job_id"]

    resp = client.get(f"/api/mv/tasks/{task_id}/storyboard/render/jobs/{job_id}")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["status"] == "succeeded"
    assert body["percent"] == 100
    assert body["eta_seconds"] is None
    assert body["elapsed_ms"] >= 0
    assert body["result"]["duration_ms"] == 2000
    out = media_dir / "mv" / task_id / "digital_timeline.mp4"
    assert out.is_file()


def test_async_render_job_failure_exposes_error(env, monkeypatch):
    client, factory, media_dir, task_id = env
    monkeypatch.setattr(mv_api, "SessionLocal", factory)
    (media_dir / "mv" / task_id / "audio.wav").unlink()
    start = client.post(f"/api/mv/tasks/{task_id}/storyboard/render/jobs")
    assert start.status_code == 202, start.text
    job_id = start.json()["job_id"]

    body = client.get(f"/api/mv/tasks/{task_id}/storyboard/render/jobs/{job_id}").json()
    assert body["status"] == "failed"
    assert body["error_code"] == "digital_audio_missing"
    assert "主音轨" in body["error"]

    missing = client.get(f"/api/mv/tasks/{task_id}/storyboard/render/jobs/no_such_job")
    assert missing.status_code == 404
    assert missing.json()["detail"]["code"] == "digital_render_job_not_found"
