"""Phase 4：数字人唱歌（sing → task_type="sing"）对话链路。

覆盖：
- 独立 feature flag 关闭时回 domain_chat_disabled、不进生成；
- 缺音频 / 缺参考图 时追问；
- 参数齐全 → sing_params 参数卡；
- 参数卡通过 → 真实调用 create_task_from_paths（task_type=sing、commit=False、风格/情绪/动作透传）；
- 关键帧确认卡 → confirm_keyframes 推进。

重媒体（ffmpeg 切片/探测、音频解码）在叶子函数层桩化；断言聚焦『是否按 sing 真实链路调用』。
"""
from __future__ import annotations

import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient


@pytest.fixture()
def client(tmp_path, monkeypatch):
    from sqlalchemy.orm import sessionmaker

    import app.core.database as db_mod
    from app.core.config import clear_settings_cache
    from app.main import app
    from app.models import Base

    monkeypatch.setenv("DLAB_MEDIA_DIR", str(tmp_path / "media"))
    monkeypatch.setenv("DLAB_AGENT_SINGING_CHAT_ENABLED", "true")
    clear_settings_cache()
    engine = db_mod.make_engine(f"sqlite:///{tmp_path / 'sing.db'}")
    Base.metadata.create_all(engine)
    monkeypatch.setattr(db_mod, "engine", engine)
    monkeypatch.setattr(
        db_mod, "SessionLocal",
        sessionmaker(bind=engine, autoflush=False, expire_on_commit=False),
    )
    yield TestClient(app)
    clear_settings_cache()


@pytest.fixture()
def db(client):
    import app.core.database as db_mod

    session = db_mod.SessionLocal()
    yield session
    session.close()


def _make_session(client, project_id=None) -> str:
    body = {"title": "唱歌会话"}
    if project_id:
        body["project_id"] = project_id
    resp = client.post("/api/agent/sessions", json=body)
    assert resp.status_code == 201, resp.text
    return resp.json()["id"]


def _write(session_id, suffix, mime):
    from app.api.v1 import agent as agent_mod

    root = agent_mod._attachment_root(session_id)
    root.mkdir(parents=True, exist_ok=True)
    fid = uuid.uuid4().hex + suffix
    (root / fid).write_bytes(b"\x00" * 128)
    return {"id": fid, "name": f"x{suffix}", "mime": mime}


def _stub(monkeypatch, captured):
    """桩化落盘 + 最底层 create_task_from_paths（真实 adapter 参数转换照跑）。"""
    import app.mv.references as mv_refs
    import app.mv.service as mv_service
    from app.services.chat import singing_handler as sh

    monkeypatch.setattr(sh, "_save_audio", lambda p: (Path(p), "h", 128))
    monkeypatch.setattr(sh, "_save_reference", lambda p: (Path(p), "h"))
    monkeypatch.setattr(mv_refs, "validate_manifest", lambda *a, **k: None)

    def _fake_create(db_, **kwargs):
        captured.update(kwargs)
        return SimpleNamespace(id="mvt_sing1", segment_count=3)

    monkeypatch.setattr(mv_service, "create_task_from_paths", _fake_create)
    return captured


def _pending(db, session_id, target_type):
    from app.models import AgentConfirmation
    from app.services import review_confirmation as rc

    db.expire_all()
    rows = (
        db.query(AgentConfirmation)
        .filter(AgentConfirmation.session_id == session_id,
                AgentConfirmation.target_type == target_type,
                AgentConfirmation.status == rc.STATUS_PENDING)
        .all()
    )
    return rows[-1] if rows else None


class TestSingFlagAndCollect:
    def test_关闭时禁用提示(self, client, db, monkeypatch):
        from app.core.config import clear_settings_cache
        from app.services.chat.handlers import registry

        monkeypatch.setenv("DLAB_AGENT_SINGING_CHAT_ENABLED", "false")
        clear_settings_cache()
        ses = _make_session(client)
        resp = client.post(f"/api/agent/sessions/{ses}/chat",
                           json={"content": "让数字人小雪唱这首歌，生成唱歌视频"})
        payload = resp.json()["assistant_message"]["payload"]
        assert payload.get("route_action") == "domain_chat_disabled", payload
        assert payload.get("domain") == "sing"
        assert registry.handlers_for("sing") == []

    def test_缺音频追问(self, client, db, monkeypatch):
        _stub(monkeypatch, {})
        ses = _make_session(client)
        resp = client.post(f"/api/agent/sessions/{ses}/chat",
                           json={"content": "生成一个数字人唱歌视频"})
        payload = resp.json()["assistant_message"]["payload"]
        assert payload.get("route_action") in ("sing_need_audio", "sing_need_reference"), payload

    def test_有音频缺参考图追问(self, client, db, monkeypatch):
        _stub(monkeypatch, {})
        ses = _make_session(client)
        audio = _write(ses, ".mp3", "audio/mpeg")
        resp = client.post(f"/api/agent/sessions/{ses}/chat",
                           json={"content": "生成数字人唱歌视频", "attachments": [audio]})
        payload = resp.json()["assistant_message"]["payload"]
        assert payload.get("route_action") == "sing_need_reference", payload

    def test_参数齐全进参数卡(self, client, db, monkeypatch):
        _stub(monkeypatch, {})
        ses = _make_session(client)
        audio = _write(ses, ".mp3", "audio/mpeg")
        img = _write(ses, ".png", "image/png")
        resp = client.post(
            f"/api/agent/sessions/{ses}/chat",
            json={
                "content": "生成数字人唱歌视频，摇滚风格，情绪激情，动作幅度大一点",
                "attachments": [audio, img],
            },
        )
        payload = resp.json()["assistant_message"]["payload"]
        assert payload.get("route_action") == "sing_params_review", payload
        card = _pending(db, ses, "sing_params")
        assert card is not None
        p = card.args["params"]
        assert p["singing_style"] == "rock"
        assert p["singing_mood"] == "passionate"
        assert p["motion_level"] == "large"


class TestSingSubmit:
    def test_参数卡通过按sing建任务(self, client, db, monkeypatch):
        captured = _stub(monkeypatch, {})
        from app.api.v1 import agent as agent_mod
        from app.models import AgentSession
        from app.services.chat import singing_handler as sh
        from app.services.chat.pending_resolver import pending_resolver

        ses = _make_session(client)
        session = db.get(AgentSession, ses)
        root = agent_mod._attachment_root(ses)
        root.mkdir(parents=True, exist_ok=True)
        audio_id = uuid.uuid4().hex + ".mp3"
        (root / audio_id).write_bytes(b"\x00" * 128)
        img_id = uuid.uuid4().hex + ".png"
        (root / img_id).write_bytes(b"\x00" * 128)

        params = {
            "audio": {"kind": "upload", "path": str(root / audio_id)},
            "reference_ids": [img_id],
            "singing_style": "rock",
            "singing_mood": "passionate",
            "motion_level": "large",
            "aspect_ratio": "16:9",
            "keep_bgm": False,
            "lyrics": None,
        }
        card = sh.create_sing_confirmation(
            db, ses, target_type=sh.TARGET_PARAMS, confirmation_type=sh.TYPE_PARAMS_REVIEW,
            question="确认？", args={"params": params},
        )
        db.commit()
        result = pending_resolver.apply(
            db, session, card, action="approve", user_response="可以", matched_by="test"
        )
        db.commit()
        assert captured.get("task_type") == "sing", captured
        assert captured.get("commit") is False, captured
        assert captured.get("singing_style") == "rock", captured
        assert captured.get("singing_mood") == "passionate", captured
        assert captured.get("motion_level") == "large", captured
        assert result.payload.get("route_action") == "singing_submitted", result.payload


class TestSingKeyframes:
    def test_关键帧确认推进(self, client, db, monkeypatch):
        from app.models import AgentSession
        from app.mv import service as mv_service
        from app.services.chat import singing_handler as sh
        from app.services.chat.pending_resolver import pending_resolver

        task = SimpleNamespace(id="mvt_singkf", status="awaiting_keyframe_confirmation")
        monkeypatch.setattr(sh, "load_task", lambda db_, tid: task)
        monkeypatch.setattr(mv_service, "confirm_keyframes",
                            lambda db_, tid: SimpleNamespace(id=tid, status="generating_segments"))
        ses = _make_session(client)
        session = db.get(AgentSession, ses)
        card = sh.create_sing_confirmation(
            db, ses, target_type=sh.TARGET_REVIEW, confirmation_type=sh.TYPE_KEYFRAMES_REVIEW,
            question="关键帧？", args={"task_id": "mvt_singkf"},
        )
        db.commit()
        result = pending_resolver.apply(
            db, session, card, action="approve", user_response="可以", matched_by="test"
        )
        db.commit()
        assert "关键帧已确认" in result.reply


class TestServiceSingBranch:
    """直接验证 create_task_from_paths(task_type='sing') 的 sing 规划分支真的跑到。"""

    def test_sing分支产出正确参数(self, client, db, monkeypatch, tmp_path):
        import app.mv.media as mv_media
        import app.mv.service as mv_service
        from app.mv import singing

        audio = tmp_path / "song.mp3"
        audio.write_bytes(b"\x00" * 256)
        ref = tmp_path / "face.png"
        ref.write_bytes(b"\x00" * 64)

        monkeypatch.setattr(mv_media, "probe_audio",
                            lambda p: SimpleNamespace(duration_ms=30000))
        plan = [{"start_ms": 0, "end_ms": 15000, "target_frames": 362},
                {"start_ms": 15000, "end_ms": 30000, "target_frames": 362}]
        monkeypatch.setattr(mv_media, "build_segment_plan", lambda **k: [dict(x) for x in plan])
        monkeypatch.setattr(mv_media, "slice_audio",
                            lambda src, dst, p: dst.mkdir(parents=True, exist_ok=True))
        monkeypatch.setattr(singing, "build_singing_plan",
                            lambda path, p, lyrics, **k: ([dict(x) for x in p], {"bpm": 120}))

        def _task_dir(tid):
            d = tmp_path / tid
            d.mkdir(parents=True, exist_ok=True)
            return d

        monkeypatch.setattr(mv_service, "task_dir", _task_dir)
        captured = {}

        def _fake_create(db_, **kwargs):
            captured.update(kwargs)
            return SimpleNamespace(id="mvt_svc_sing")

        monkeypatch.setattr(mv_service, "create_task", _fake_create)

        mv_service.create_task_from_paths(
            db,
            audio_tmp_path=audio,
            audio_source="upload",
            theme="唱歌视频",
            lyrics="[Verse]\n啦啦啦",
            reference_tmp_paths=[(ref, "h")],
            task_type="sing",
            singing_style="rock",
            singing_mood="passionate",
            motion_level="large",
            commit=False,
        )
        kwargs = captured
        assert kwargs.get("task_type") == "sing", kwargs
        assert kwargs.get("commit") is False
        assert kwargs.get("expression_style") == "passionate", kwargs
        assert kwargs.get("theme") == singing.singing_theme("rock", "passionate", "large"), kwargs
        # 每段都带演唱表现描述
        assert all(seg.get("description") for seg in kwargs.get("segment_plan") or [])


class TestSingMaterialGuard:
    def test_参考图校验失败回友好回复而非抛HTTP(self, client, db, monkeypatch):
        """露到落盘/校验阶段的 biz_error（如参考图过小）必须变成可操作回复，不能以 422 冒到对话接口。"""
        import uuid
        from pathlib import Path

        from app.api.v1 import agent as agent_mod
        from app.models import AgentSession
        from app.services.chat import singing_handler as sh
        from app.services.chat.pending_resolver import pending_resolver
        from app.services.errors import biz_error

        ses = _make_session(client)
        session = db.get(AgentSession, ses)
        root = agent_mod._attachment_root(ses)
        root.mkdir(parents=True, exist_ok=True)
        audio_id = uuid.uuid4().hex + ".mp3"
        (root / audio_id).write_bytes(b"\x00" * 128)
        img_id = uuid.uuid4().hex + ".png"
        (root / img_id).write_bytes(b"\x00" * 32)

        def _boom(p):
            raise biz_error(code="mv_reference_invalid", http=422, message="参考图短边需不小于 256px")

        monkeypatch.setattr(sh, "_save_audio", lambda p: (Path(p), "h", 128))
        monkeypatch.setattr(sh, "_save_reference", _boom)

        params = {
            "audio": {"kind": "upload", "path": str(root / audio_id)},
            "reference_ids": [img_id],
            "singing_style": "pop", "singing_mood": "gentle", "motion_level": "subtle",
            "aspect_ratio": "16:9", "keep_bgm": False, "lyrics": None,
        }
        card = sh.create_sing_confirmation(
            db, ses, target_type=sh.TARGET_PARAMS, confirmation_type=sh.TYPE_PARAMS_REVIEW,
            question="确认？", args={"params": params},
        )
        db.commit()
        res = pending_resolver.apply(db, session, card, action="approve", user_response="可以", matched_by="test")
        db.commit()
        assert res.payload.get("sing_error") == "mv_reference_invalid", res.payload
        assert "256px" in res.reply


class TestSingLyricsPolicy:
    """唱歌歌词是可选的（音频来自上传/音乐历史本无歌词），但不允许空歌词被当成必填报错；
    非空时仍需过敏感词校验。"""

    def _mk_task(self, db, tmp_path, lyrics):
        import subprocess

        from app.mv import service as mv_service

        wav = tmp_path / "s.wav"
        if not wav.exists():
            subprocess.run(["ffmpeg", "-y", "-v", "error", "-nostdin", "-f", "lavfi",
                            "-i", "sine=frequency=440:duration=3", "-c:a", "pcm_s16le", str(wav)],
                           check=True, capture_output=True, timeout=60)
        import io as _io

        from PIL import Image
        png = tmp_path / "r.png"
        buf = _io.BytesIO(); Image.new("RGB", (256, 256), (1, 2, 3)).save(buf, "PNG")
        png.write_bytes(buf.getvalue())
        return mv_service.create_task_from_paths(
            db, audio_tmp_path=wav, audio_source="upload",
            theme="唱歌", lyrics=lyrics,
            reference_tmp_paths=[(png, "h1")], reference_roles=["composite"],
            task_type="sing", aspect_ratio="16:9",
            singing_style="pop", singing_mood="gentle", motion_level="subtle",
            commit=True,
        )

    def test_空歌词可建任务(self, db, tmp_path):
        task = self._mk_task(db, tmp_path, None)
        assert task.task_type == "sing" and task.status == "queued"
        assert (task.lyrics or "") == ""

    def test_敏感歌词被拒(self, db, tmp_path):
        import pytest
        from fastapi import HTTPException

        from app.services.errors import biz_error  # noqa: F401

        with pytest.raises(HTTPException) as ei:
            self._mk_task(db, tmp_path, "这里夹带毒品两个字")
        assert ei.value.status_code == 422
        assert (ei.value.detail or {}).get("code") == "mv_sensitive_content"
