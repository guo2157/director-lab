"""系列公共库角色音色三来源回归测试：系统预设 / 参考音频克隆 / 提示词生成。

覆盖：草稿上传校验、三来源保存与回显、试听任务参数与工作流路由、
新项目（新集）继承 VoiceProfile / 参考音频 Asset、TTS 参数构建。
"""
from __future__ import annotations

import io
import wave
from datetime import datetime
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.core.database import make_engine
from app.main import app
from app.models import (
    Asset,
    Base,
    Character,
    Job,
    SeriesEpisode,
    SeriesLibraryAsset,
    VoiceLibrary,
    VoiceProfile,
)
from app.models import ids as model_ids
from app.models.production import Workflow
from app.services import tts_params
from app.services.series import library_service
from app.services.series.asset_library_service import normalize_name


@pytest.fixture()
def env(tmp_path, monkeypatch):
    db_file = tmp_path / "test.db"
    engine = make_engine(f"sqlite:///{db_file}")
    Base.metadata.create_all(engine)
    import app.core.database as db_mod
    from sqlalchemy.orm import sessionmaker

    new_session = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    monkeypatch.setattr(db_mod, "engine", engine)
    monkeypatch.setattr(db_mod, "SessionLocal", new_session)
    media_dir = tmp_path / "media"
    media_dir.mkdir()
    import app.core.config as cfg_mod

    monkeypatch.setenv("DLAB_MEDIA_DIR", str(media_dir))
    cfg_mod.clear_settings_cache()
    yield TestClient(app), tmp_path, new_session
    cfg_mod.clear_settings_cache()


def _norm_caps(*, audio_input: bool) -> dict:
    return {
        "workflow_type": "tts",
        "generation_modes": ["text_to_speech"],
        "modalities": {
            "image_input": False,
            "audio_input": audio_input,
            "video_input": False,
            "image_output": False,
            "video_output": False,
            "audio_output": True,
        },
        "audio": {
            "accepts_tts_reference_audio": audio_input,
            "max_audio_inputs": 1 if audio_input else 0,
            "audio_output_mode": "separate",
            "supports_native_audio": False,
            "voice_mode": None,
        },
        "video": {},
        "reference": {
            "supports_multi_reference": False,
            "max_image_references": 0,
            "slots": [],
        },
        "constraints": {"resolution": None, "required_params": []},
        "source": {"tier": None, "local_only": None, "cost": None, "schema_errors": []},
    }


def _schema(params: dict) -> dict:
    return {
        "schema_version": "1.0",
        "parser_version": "1.0",
        "params": params,
        "outputs": [{"key": "voice", "label": "生成配音", "media_type": "audio"}],
        "errors": [],
        "warnings": [],
    }


def _wav_bytes(seconds: float = 4.0, rate: int = 16000) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(b"\x00\x00" * int(rate * seconds))
    return buf.getvalue()


def _insert_workflow(session, *, wf_id: str, params: dict, audio_input: bool) -> str:
    db = session()
    try:
        db.add(
            Workflow(
                id=wf_id,
                name=wf_id,
                workflow_type="tts",
                definition={"1": {"class_type": "SaveAudioMP3"}},
                capabilities=_norm_caps(audio_input=audio_input),
                parsed_schema=_schema(params),
                created_at=datetime.now(),
            )
        )
        db.commit()
    finally:
        db.close()
    return wf_id


def _insert_design_workflow(session) -> str:
    return _insert_workflow(
        session,
        wf_id="wf_design_test",
        audio_input=False,
        params={
            "tts_text": {"key": "tts_text", "type": "textarea", "semantic": "tts_text"},
            "tts_design_prompt": {
                "key": "tts_design_prompt",
                "type": "textarea",
                "semantic": "tts_design_prompt",
            },
            "tts_lang": {"key": "tts_lang", "type": "select", "semantic": "tts_lang"},
            "seed": {"key": "seed", "type": "number", "semantic": "seed"},
        },
    )


def _insert_clone_workflow(session) -> str:
    return _insert_workflow(
        session,
        wf_id="wf_clone_test",
        audio_input=True,
        params={
            "tts_voice_ref": {
                "key": "tts_voice_ref",
                "type": "audio",
                "semantic": "tts_voice_ref",
            },
            "tts_text": {"key": "tts_text", "type": "textarea", "semantic": "tts_text"},
            "tts_ref_text": {
                "key": "tts_ref_text",
                "type": "textarea",
                "semantic": "tts_ref_text",
            },
            "tts_lang": {"key": "tts_lang", "type": "select", "semantic": "tts_lang"},
        },
    )


def _create_series_and_item(env) -> tuple[str, str]:
    client, tmp_path, session = env
    r = client.post("/api/series", json={"name": "声纹测试系列"})
    assert r.status_code in (200, 201), r.text
    series_id = r.json()["id"]
    img = tmp_path / "portrait.png"
    img.write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 32)
    db = session()
    try:
        item = SeriesLibraryAsset(
            series_id=series_id,
            asset_type="character",
            name="林晓",
            normalized_name=normalize_name("林晓"),
            file_path=str(img),
            created_at=datetime.now(),
        )
        db.add(item)
        db.commit()
        return series_id, item.id
    finally:
        db.close()


def _create_project_and_char(client, name: str = "第1集") -> tuple[str, str]:
    r = client.post("/api/projects", json={"name": name, "aspect_ratio": "16:9"})
    assert r.status_code in (200, 201), r.text
    project_id = r.json()["id"]
    r = client.post(
        "/api/characters", json={"project_id": project_id, "name": "林晓"}
    )
    assert r.status_code in (200, 201), r.text
    return project_id, r.json()["id"]


def test_design_voice_preview_and_inheritance(env):
    client, _tmp_path, session = env
    series_id, item_id = _create_series_and_item(env)
    wf_id = _insert_design_workflow(session)
    project_id, char_id = _create_project_and_char(client)

    prompt = "清澈温柔的年轻女声，语速偏慢"
    r = client.patch(
        f"/api/series/{series_id}/library/{item_id}/voice",
        json={
            "mode": "design",
            "voice_name": "温柔旁白音",
            "design_prompt": prompt,
            "language": "Chinese",
            "seed": 7,
        },
    )
    assert r.status_code == 200, r.text
    voice = r.json()["voice"]
    assert voice["mode"] == "design"
    assert voice["voice_name"] == "温柔旁白音"
    assert voice["design_prompt"] == prompt
    assert voice["seed"] == 7
    assert voice["language"] == "Chinese"
    assert voice["reference_audio_url"] is None

    items = client.get(
        f"/api/series/{series_id}/library", params={"asset_type": "character"}
    ).json()["items"]
    assert items[0]["voice"]["mode"] == "design"

    r = client.post(
        f"/api/series/{series_id}/library/{item_id}/voice/preview",
        json={
            "mode": "design",
            "text": "你好，这是试听",
            "language": "English",
            "design_prompt": "更温柔的旁白",
            "seed": 11,
        },
    )
    assert r.status_code == 200, r.text
    result = r.json()
    assert result["workflow_id"] == wf_id

    db = session()
    try:
        job = db.get(Job, result["job_id"])
        assert job is not None
        assert job.job_type == "generate_audio"
        assert job.workflow_id == wf_id
        assert job.params["tts_text"] == "你好，这是试听"
        assert job.params["tts_design_prompt"] == "更温柔的旁白"
        assert job.params["tts_lang"] == "English"
        assert job.params["seed"] == 11
        assert job.input_snapshot["library_voice_preview"] is True
        assert job.input_snapshot["voice_source"] == "design"
    finally:
        db.close()

    db = session()
    try:
        item = db.get(SeriesLibraryAsset, item_id)
        char = db.get(Character, char_id)
        assert (
            library_service._inherit_library_voice(
                db, project_id=project_id, entity=char, item=item
            )
            is True
        )
        db.commit()
        vp = (
            db.query(VoiceProfile)
            .filter_by(project_id=project_id, character_id=char_id)
            .one()
        )
        assert vp.mode == "voice_design"
        assert vp.default_instruct == prompt
        assert vp.voice_seed == 7
        assert vp.approved is True
        assert vp.is_default is True
        # 已存在音色时不覆盖（不追溯）
        assert (
            library_service._inherit_library_voice(
                db, project_id=project_id, entity=char, item=item
            )
            is False
        )
        snapshot = library_service._approved_voice_snapshot(
            db,
            series_id=series_id,
            item_id=item_id,
            project_id=project_id,
            character_id=char_id,
        )
        assert snapshot["voice_mode"] == "design"
        assert snapshot["voice_design_prompt"] == prompt
        assert snapshot["voice_seed"] == 7
    finally:
        db.close()


def test_clone_voice_upload_preview_and_inheritance(env):
    client, _tmp_path, session = env
    series_id, item_id = _create_series_and_item(env)
    wf_id = _insert_clone_workflow(session)
    project_id, _char_id = _create_project_and_char(client)
    ref_url = f"/api/series/{series_id}/library/{item_id}/voice/reference"

    # 非音频格式 / 时长不足的参考音频都拒绝
    r = client.post(
        ref_url, files={"file": ("a.txt", b"hello", "text/plain")}
    )
    assert r.status_code == 400, r.text
    r = client.post(
        ref_url, files={"file": ("short.wav", _wav_bytes(1.0), "audio/wav")}
    )
    assert r.status_code == 400, r.text

    r = client.post(
        ref_url, files={"file": ("ref.wav", _wav_bytes(4.0), "audio/wav")}
    )
    assert r.status_code == 200, r.text
    draft = r.json()
    assert 3900 <= draft["duration_ms"] <= 4100
    token = draft["token"]

    # 草稿即可试听：Job 参数带 __media__ 指向草稿文件
    preview_url = f"/api/series/{series_id}/library/{item_id}/voice/preview"
    r = client.post(
        preview_url,
        json={
            "mode": "clone",
            "reference_audio_token": token,
            "reference_text": "大家好",
            "text": "测试台词",
        },
    )
    assert r.status_code == 200, r.text
    first_job_id = r.json()["job_id"]
    db = session()
    try:
        job = db.get(Job, first_job_id)
        assert job.workflow_id == wf_id
        ref_path = Path(job.params["__media__"]["tts_voice_ref"])
        assert ref_path.exists()
        assert ref_path.read_bytes()[:4] == b"RIFF"
        assert job.params["tts_ref_text"] == "大家好"
        assert job.params["tts_lang"] == "Chinese"
        assert "tts_design_prompt" not in job.params
    finally:
        db.close()

    # 保存克隆音色：草稿转正，返回参考音频地址
    r = client.patch(
        f"/api/series/{series_id}/library/{item_id}/voice",
        json={
            "mode": "clone",
            "voice_name": "林晓专属",
            "reference_audio_token": token,
            "reference_text": "大家好",
            "language": "Chinese",
        },
    )
    assert r.status_code == 200, r.text
    voice = r.json()["voice"]
    assert voice["mode"] == "clone"
    assert voice["voice_name"] == "林晓专属"
    assert voice["reference_text"] == "大家好"
    assert voice["reference_audio_url"]
    assert 3900 <= voice["reference_duration_ms"] <= 4100
    r = client.get(voice["reference_audio_url"])
    assert r.status_code == 200, r.text
    assert r.content[:4] == b"RIFF"

    # 已保存参考音频可直接试听（不再传 token）
    r = client.post(preview_url, json={"mode": "clone"})
    assert r.status_code == 200, r.text
    second_job_id = r.json()["job_id"]
    db = session()
    try:
        job2 = db.get(Job, second_job_id)
        assert job2.workflow_id == wf_id
        assert Path(job2.params["__media__"]["tts_voice_ref"]).exists()
    finally:
        db.close()

    # 新项目（新集）继承克隆音色：复制参考音频为项目音频 Asset
    project2_id, char2_id = _create_project_and_char(client, name="第2集")
    db = session()
    try:
        item = db.get(SeriesLibraryAsset, item_id)
        char2 = db.get(Character, char2_id)
        assert (
            library_service._inherit_library_voice(
                db, project_id=project2_id, entity=char2, item=item
            )
            is True
        )
        db.commit()
        vp = (
            db.query(VoiceProfile)
            .filter_by(project_id=project2_id, character_id=char2_id)
            .one()
        )
        assert vp.mode == "voice_clone"
        assert vp.voice_reference_text == "大家好"
        assert vp.voice_reference_asset_id
        asset = db.get(Asset, vp.voice_reference_asset_id)
        assert asset is not None
        assert asset.asset_type == "audio"
        assert asset.project_id == project2_id
        assert Path(asset.file_path).exists()
    finally:
        db.close()


def test_tts_param_builders_for_custom_voice_modes():
    from app.models.audio import AudioSegment

    seg = AudioSegment(id="seg_test", project_id="p1", text="你好", track_type="dialogue")
    clone = VoiceProfile(
        id="vp_clone",
        project_id="p1",
        mode="voice_clone",
        language="English",
        voice_reference_asset_id="asset_ref",
        voice_reference_text="hello",
        voice_seed=9,
    )
    params = tts_params.build_params(seg, clone)
    assert params == {
        "tts_text": "你好",
        "tts_lang": "English",
        "tts_ref_text": "hello",
        "tts_voice_ref": "asset_ref",
        "seed": 9,
    }

    design = VoiceProfile(
        id="vp_design",
        project_id="p1",
        mode="voice_design",
        language="中文",
        default_instruct="温柔女声",
        voice_seed=None,
    )
    params = tts_params.build_params(seg, design)
    assert params["tts_design_prompt"] == "温柔女声"
    assert params["tts_lang"] == "Chinese"
    assert params["seed"] == 42

    preview = tts_params.build_preview_params(design, "试听一句")
    assert preview == {
        "tts_text": "试听一句",
        "tts_design_prompt": "温柔女声",
        "tts_lang": "Chinese",
        "seed": 42,
    }


def _link_episode(session, *, series_id: str, project_id: str, number: int) -> None:
    db = session()
    try:
        db.add(
            SeriesEpisode(
                series_id=series_id,
                project_id=project_id,
                episode_number=number,
                title=f"第 {number} 集",
            )
        )
        db.commit()
    finally:
        db.close()


def test_library_voice_syncs_to_all_episode_characters(env):
    """公共库角色音色设置/变更/清除时同步到本系列各集同名角色。"""
    client, _tmp_path, session = env
    series_id, item_id = _create_series_and_item(env)
    _insert_clone_workflow(session)
    _insert_design_workflow(session)

    ep1_project, ep1_char = _create_project_and_char(client, "第1集")
    ep2_project, ep2_char = _create_project_and_char(client, "第2集")
    ep3_project, ep3_char = _create_project_and_char(client, "第3集")
    _link_episode(session, series_id=series_id, project_id=ep1_project, number=1)
    _link_episode(session, series_id=series_id, project_id=ep2_project, number=2)
    _link_episode(session, series_id=series_id, project_id=ep3_project, number=3)

    # 第1集已有手工音色，第2集无音色，第3集同名角色不同名则不参与同步
    db = session()
    try:
        other_char = Character(project_id=ep3_project, name="路人甲")
        db.add(other_char)
        db.add(
            VoiceProfile(
                id="vp_ep1_manual",
                project_id=ep1_project,
                character_id=ep1_char,
                mode="custom_voice",
                voice_id="speaker_male_a",
                voice_name="旧男声",
                language="Chinese",
                approved=True,
                is_default=True,
                enabled=True,
                source="manual",
                created_at=datetime.now(),
                updated_at=datetime.now(),
            )
        )
        db.add(
            VoiceLibrary(
                id="vl_female_sync",
                voice_code="test_female_sync",
                name="同步女声",
                speaker_id="speaker_female_sync",
                gender_presentation="female",
                description="清亮",
                enabled=True,
                sort_order=1,
            )
        )
        db.commit()
        other_char_id = other_char.id
    finally:
        db.close()

    # 1) 提示词生成：覆盖第1集手工音色（保留 profile id），并为第2集创建默认音色
    prompt = "清冷克制的少女音，停顿自然"
    r = client.patch(
        f"/api/series/{series_id}/library/{item_id}/voice",
        json={
            "mode": "design",
            "voice_name": "同步设计音",
            "design_prompt": prompt,
            "language": "Chinese",
            "seed": 9,
        },
    )
    assert r.status_code == 200, r.text
    db = session()
    try:
        vp1 = (
            db.query(VoiceProfile)
            .filter_by(project_id=ep1_project, character_id=ep1_char)
            .one()
        )
        vp2 = (
            db.query(VoiceProfile)
            .filter_by(project_id=ep2_project, character_id=ep2_char)
            .one()
        )
        assert vp1.id == "vp_ep1_manual"
        for vp in (vp1, vp2):
            assert vp.mode == "voice_design"
            assert vp.voice_id.startswith("design_")
            assert vp.voice_name == "同步设计音"
            assert vp.default_instruct == prompt
            assert vp.voice_seed == 9
            assert vp.source == "inherited"
            assert vp.approved is True and vp.is_default is True
            assert vp.enabled is True
        assert (
            db.query(VoiceProfile)
            .filter_by(project_id=ep3_project, character_id=other_char_id)
            .first()
            is None
        )
        ep2_profile_id = vp2.id
    finally:
        db.close()

    # 2) 系统预设：两集同步更新为同一预设音色
    r = client.patch(
        f"/api/series/{series_id}/library/{item_id}/voice",
        json={
            "mode": "preset",
            "voice_library_id": "vl_female_sync",
            "voice_id": "speaker_female_sync",
            "voice_name": "同步女声",
            "language": "Chinese",
        },
    )
    assert r.status_code == 200, r.text
    db = session()
    try:
        vp1 = (
            db.query(VoiceProfile)
            .filter_by(project_id=ep1_project, character_id=ep1_char)
            .one()
        )
        vp2 = (
            db.query(VoiceProfile)
            .filter_by(project_id=ep2_project, character_id=ep2_char)
            .one()
        )
        assert vp1.id == "vp_ep1_manual"
        assert vp2.id == ep2_profile_id
        for vp in (vp1, vp2):
            assert vp.mode == "custom_voice"
            assert vp.voice_id == "speaker_female_sync"
            assert vp.voice_library_id == "vl_female_sync"
            assert vp.voice_name == "同步女声"
            assert vp.default_instruct == ""
            assert vp.voice_seed is None
            assert vp.approved is True and vp.is_default is True
    finally:
        db.close()

    # 3) 参考音频克隆：每集复制独立参考音频 Asset，音色参数一致
    upload = client.post(
        f"/api/series/{series_id}/library/{item_id}/voice/reference",
        files={"file": ("ref.wav", _wav_bytes(4.0), "audio/wav")},
    )
    assert upload.status_code == 200, upload.text
    token = upload.json()["token"]
    r = client.patch(
        f"/api/series/{series_id}/library/{item_id}/voice",
        json={
            "mode": "clone",
            "voice_name": "同步克隆音",
            "reference_audio_token": token,
            "reference_text": "大家好",
            "language": "Chinese",
        },
    )
    assert r.status_code == 200, r.text
    db = session()
    try:
        vp1 = (
            db.query(VoiceProfile)
            .filter_by(project_id=ep1_project, character_id=ep1_char)
            .one()
        )
        vp2 = (
            db.query(VoiceProfile)
            .filter_by(project_id=ep2_project, character_id=ep2_char)
            .one()
        )
        assert vp1.mode == "voice_clone" and vp2.mode == "voice_clone"
        assert vp1.voice_name == "同步克隆音" and vp2.voice_name == "同步克隆音"
        assert vp1.voice_reference_text == "大家好"
        assert vp2.voice_reference_text == "大家好"
        assert vp1.voice_reference_asset_id and vp2.voice_reference_asset_id
        assert vp1.voice_reference_asset_id != vp2.voice_reference_asset_id
        for ref_asset_id in (vp1.voice_reference_asset_id, vp2.voice_reference_asset_id):
            asset = db.get(Asset, ref_asset_id)
            assert asset is not None and asset.asset_type == "audio"
            path = Path(asset.file_path)
            assert path.is_file() and path.read_bytes()[:4] == b"RIFF"
    finally:
        db.close()

    # 4) 清除公共库音色：同步产生的默认音色一并移除
    r = client.patch(
        f"/api/series/{series_id}/library/{item_id}/voice",
        json={"voice_library_id": None},
    )
    assert r.status_code == 200, r.text
    db = session()
    try:
        assert (
            db.query(VoiceProfile)
            .filter(VoiceProfile.character_id.in_([ep1_char, ep2_char]))
            .count()
            == 0
        )
    finally:
        db.close()

