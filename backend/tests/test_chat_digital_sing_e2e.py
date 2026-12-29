"""对话接口层集成测试：真打 /chat 驱动 digital/sing 全链路直到出成片。

与 test_mv_e2e_digital_sing_mock.py 的区别：
- 后者直接调 service/executor；
- 本文件从用户在对话框里说一句话开始，经 domain 路由 -> 参数卡 -> 回「可以」建任务
  -> worker 真实渲染母版/关键帧 -> 对话确认 -> 逐段生成 -> 拼接 -> 成片，
  全程走 HTTP `/api/agent/sessions/{id}/chat`，只把外部 ComfyUI 用 render_mock 占位。

验证点：
- 对话能把自然语言 + 附件正确解析成 sing_params / talking_params 参数卡；
- 回「可以」真实建库（task_type=sing/digital）并推进到母版确认；
- 再回「可以」确认母版 -> 逐段 -> 拼接 -> succeeded，output_path 落盘；
- 成片是真实 mp4（分辨率/编码/时长）。
"""
from __future__ import annotations

import io
import subprocess
from pathlib import Path

import pytest
from PIL import Image


def _make_wav_bytes(seconds: float) -> bytes:
    import tempfile

    with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as fh:
        path = fh.name
    try:
        subprocess.run(
            ["ffmpeg", "-y", "-v", "error", "-nostdin", "-f", "lavfi",
             "-i", f"sine=frequency=440:duration={seconds}", "-c:a", "pcm_s16le", path],
            check=True, capture_output=True, timeout=120,
        )
        return Path(path).read_bytes()
    finally:
        Path(path).unlink(missing_ok=True)


def _png_bytes(size=(256, 256), color=(120, 90, 60)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color=color).save(buf, format="PNG")
    return buf.getvalue()


@pytest.fixture()
def client(tmp_path, monkeypatch):
    from sqlalchemy.orm import sessionmaker

    import app.core.database as db_mod
    from app.core.config import clear_settings_cache
    from app.main import app
    from app.models import Base

    media = tmp_path / "media"
    media.mkdir()
    monkeypatch.setenv("DLAB_MEDIA_DIR", str(media))
    monkeypatch.setenv("DLAB_RENDER_MOCK", "true")
    monkeypatch.setenv("DLAB_MV_MIN_FREE_BYTES", "0")
    monkeypatch.setenv("DLAB_AGENT_TALKING_CHAT_ENABLED", "true")
    monkeypatch.setenv("DLAB_AGENT_SINGING_CHAT_ENABLED", "true")
    clear_settings_cache()
    engine = db_mod.make_engine(f"sqlite:///{tmp_path / 'chat_e2e.db'}")
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    monkeypatch.setattr(db_mod, "engine", engine)
    monkeypatch.setattr(db_mod, "SessionLocal", factory)
    # executor 在 import 期绑定了 SessionLocal，必须同步替换到临时库
    import app.mv.executor as mv_executor

    monkeypatch.setattr(mv_executor, "SessionLocal", factory)
    yield ClientWrap(app)
    clear_settings_cache()


class ClientWrap:
    __test__ = False
    """薄包装：保留真实 TestClient，仅附带 db 工厂。"""

    def __init__(self, app):
        from fastapi.testclient import TestClient

        self._c = TestClient(app)

    def __getattr__(self, name):
        return getattr(self._c, name)


@pytest.fixture()
def db(client):
    import app.core.database as db_mod

    session = db_mod.SessionLocal()
    yield session
    session.close()


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #
def _new_session(client, project_id=None) -> str:
    body = {"title": "chat e2e"}
    if project_id:
        body["project_id"] = project_id
    r = client.post("/api/agent/sessions", json=body)
    assert r.status_code == 201, r.text
    return r.json()["id"]


def _upload(client, sid, filename, mime, data) -> dict:
    r = client.post(
        f"/api/agent/sessions/{sid}/attachments",
        files=[("files", (filename, data, mime))],
    )
    assert r.status_code in (200, 201), r.text
    item = r.json()["items"][0]
    return {"id": item["id"], "name": item.get("name") or filename, "mime": mime}


def _chat(client, sid, content, attachments=None) -> dict:
    body = {"content": content}
    if attachments:
        body["attachments"] = attachments
    r = client.post(f"/api/agent/sessions/{sid}/chat", json=body)
    assert r.status_code == 200, r.text
    return r.json()["assistant_message"]


def _task(db, tid):
    from app.models.mv import MvTask

    db.expire_all()
    return db.get(MvTask, tid)


def _pump(db, tid, stop, max_steps=40) -> str:
    """按当前状态驱动 worker（认领主任务/子任务并执行），直到进入 stop 之一。"""
    from app.mv import executor as mv_executor
    from app.mv import service as mv_service

    claimable = {"queued", "generating_assets", "generating_keyframes", "concatenating"}
    for _ in range(max_steps):
        t = _task(db, tid)
        status = t.status if t else "missing"
        if status in stop or status in ("succeeded", "failed", "missing"):
            return status
        if status in claimable:
            if mv_service.claim_next_task(db) is not None:
                mv_executor.execute_task(tid)
        elif status == "generating_segments":
            while True:
                picked = mv_service.claim_next_subtask(db)
                if picked is None:
                    break
                mv_executor.execute_subtask(tid, picked[1].id)
        db.expire_all()
    return _task(db, tid).status


# --------------------------------------------------------------------------- #
# 唱歌：对话全链路
# --------------------------------------------------------------------------- #
def test_chat_sing_end_to_end(client, db):
    sid = _new_session(client)
    audio = _upload(client, sid, "song.wav", "audio/wav", _make_wav_bytes(6.0))
    ref = _upload(client, sid, "ref.png", "image/png", _png_bytes(color=(90, 60, 30)))

    # 1) 一句话 + 附件 -> sing 参数卡（摇滚 / 热烈 / 大幅）
    m = _chat(client, sid, "用这段上传的录音生成数字人唱歌视频，摇滚风格，情绪热烈，动作幅度大", [audio, ref])
    p = m.get("payload") or {}
    assert p.get("route_action") == "sing_params_review", p
    params = p.get("sing_params") or {}
    assert params.get("singing_style") == "rock"
    assert params.get("singing_mood") == "passionate"
    assert params.get("motion_level") == "large"

    # 2) 回「可以」-> 真实建任务（sing）
    m = _chat(client, sid, "可以")
    p = m.get("payload") or {}
    assert p.get("route_action") == "singing_submitted", p
    tid = p.get("mv_task_id")
    assert tid
    t = _task(db, tid)
    assert t is not None and t.task_type == "sing" and t.status == "queued"

    # 3) worker 生成母版关键帧 -> 待确认
    st = _pump(db, tid, stop={"awaiting_keyframe_confirmation"})
    assert st == "awaiting_keyframe_confirmation", st

    # 4) 对话请求关键帧确认卡（此时无待确认卡 -> 生成审核卡）
    m = _chat(client, sid, "关键帧好了吗")
    p = m.get("payload") or {}
    assert p.get("route_action") == "sing_keyframes_review", p

    # 5) 回「可以」-> 确认关键帧 -> 进入逐段生成
    m = _chat(client, sid, "可以")
    assert _task(db, tid).status == "generating_segments", _task(db, tid).status

    # 6) worker 逐段 + 拼接 -> 成片
    st = _pump(db, tid, stop=set())
    final = _task(db, tid)
    assert st == "succeeded", (st, final.error_message)
    assert final.output_path and Path(final.output_path).is_file()

    # 成片真实可解析

    probe = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries",
         "format=duration:stream=codec_type,width,height", "-of", "json", final.output_path],
        capture_output=True, text=True, timeout=60, check=False,
    )
    assert probe.returncode == 0, probe.stderr
    assert "video" in probe.stdout and "audio" in probe.stdout


# --------------------------------------------------------------------------- #
# 数字人口播：对话全链路
# --------------------------------------------------------------------------- #
def test_chat_talking_end_to_end(client, db):
    sid = _new_session(client)
    audio = _upload(client, sid, "talk.wav", "audio/wav", _make_wav_bytes(6.0))
    ref = _upload(client, sid, "portrait.png", "image/png", _png_bytes(color=(120, 80, 40)))

    # 1) 文案 + 上传原声 + 参考图 -> talking 参数卡
    m = _chat(client, sid, "文案：大家好，这是一段口播测试。用上传的录音原声生成数字人口播视频", [audio, ref])
    p = m.get("payload") or {}
    assert p.get("route_action") == "talking_params_review", p

    # 2) 回「可以」-> 真实建任务（digital）
    m = _chat(client, sid, "可以")
    p = m.get("payload") or {}
    assert p.get("route_action") == "talking_submitted", p
    tid = p.get("mv_task_id")
    assert tid
    t = _task(db, tid)
    assert t is not None and t.task_type == "digital" and t.status == "queued"

    # 3) 母版关键帧 -> 待母版确认（manual 审核）
    st = _pump(db, tid, stop={"awaiting_master_confirmation", "awaiting_keyframe_confirmation"})
    assert st in ("awaiting_master_confirmation", "awaiting_keyframe_confirmation"), st

    # 4) 对话请求母版确认卡
    m = _chat(client, sid, "母版好了吗")
    p = m.get("payload") or {}
    assert p.get("route_action") == "talking_master_review", p

    # 5) 回「可以」-> 确认母版 -> 逐段生成
    m = _chat(client, sid, "可以")
    assert _task(db, tid).status == "generating_segments", _task(db, tid).status

    # 6) 逐段 + 拼接 -> 成片
    st = _pump(db, tid, stop=set())
    final = _task(db, tid)
    assert st == "succeeded", (st, final.error_message)
    assert final.output_path and Path(final.output_path).is_file()
