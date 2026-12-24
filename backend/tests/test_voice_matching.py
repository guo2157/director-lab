"""角色音色智能匹配测试（2026-11-07）。

覆盖：
- 系统音色库 API：列表/过滤/结构
- 程序评分：性别/年龄/标签维度计算正确
- 批量匹配：LLM 降级（无密钥）仍可运行；锁定角色排除；speaker_id 只能来自真实音色库
- 音色确认：approved 置位 + waiting_voice_confirmation 对白放行
- 锁定/解锁与绑定详情
"""
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.core.database import make_engine
from app.models import Base


@pytest.fixture()
def env(tmp_path, monkeypatch):
    """与 test_audio_policy.env 相同的隔离环境（独立临时库 + 独立媒体目录）。"""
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
    # 本文件默认验证「无 LLM 时确定性降级」。服务器 .env 已配置真实 LLM，
    # 不显式清空就会真的发请求（A00b 守卫会拦下并让用例失败）。
    monkeypatch.setenv("DLAB_LLM_API_KEY", "")
    monkeypatch.setenv("DLAB_LLM_BASE_URL", "")
    cfg_mod.clear_settings_cache()
    client = TestClient(app)
    return client, tmp_path, new_session


def _seed_voices(db):
    from app.models import VoiceLibrary
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    rows = [
        VoiceLibrary(id="vl_m1", voice_code="male_a", name="男性音色 A", speaker_id="Uncle_Fu",
                     display_name="傅叔叔", gender_presentation="male", perceived_age="mature",
                     pitch="low", timbre=["低沉", "醇厚"], personality_tags=["成熟"],
                     speaking_styles=[], language="中文", enabled=True, sort_order=1, created_at=now),
        VoiceLibrary(id="vl_m2", voice_code="male_b", name="男性音色 B", speaker_id="Dylan",
                     display_name="迪伦", gender_presentation="male", perceived_age="young",
                     pitch="unknown", timbre=["清亮", "自然"], personality_tags=[],
                     speaking_styles=["自然"], language="中文", enabled=True, sort_order=2, created_at=now),
        VoiceLibrary(id="vl_f1", voice_code="female_f", name="女性音色 F", speaker_id="Vivian",
                     display_name="薇薇安", gender_presentation="female", perceived_age="young",
                     pitch="unknown", timbre=["明亮"], personality_tags=[],
                     speaking_styles=[], language="中文", enabled=True, sort_order=6, created_at=now),
    ]
    db.add_all(rows)
    db.commit()
    return rows


def _seed_project(env):
    client = env[0]
    # 与 test_audio_policy._seed_project 一致：aspect_ratio 为项目创建必填项
    r = client.post("/api/projects", json={"name": "音色测试项目", "aspect_ratio": "16:9"})
    assert r.status_code in (200, 201), r.text
    return r.json()["id"]


def _seed_characters(db, pid, names):
    from app.models import Character
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    rows = []
    for i, n in enumerate(names):
        c = Character(id=f"chr_test_{i}", project_id=pid, name=n,
                      description=f"测试角色{n}", created_at=now + timedelta(seconds=i))
        db.add(c)
        rows.append(c)
    db.commit()
    return rows


def test_system_voices_list(env):
    client, tmp_path, Session = env
    db = Session()
    _seed_voices(db)
    db.close()
    r = client.get("/api/voices/system")
    assert r.status_code == 200
    data = r.json()
    assert data["total"] == 3
    assert data["male_count"] == 2 and data["female_count"] == 1
    male_a = next(v for v in data["items"] if v["voice_code"] == "male_a")
    assert male_a["speaker_id"] == "Uncle_Fu"
    assert "低沉" in male_a["timbre"]
    r2 = client.get("/api/voices/system", params={"gender": "female"})
    assert r2.json()["total"] == 1
    r3 = client.get("/api/voices/system", params={"enabled": False})
    assert r3.json()["total"] == 0


def test_score_voice_dimensions():
    from app.models.audio import VoiceLibrary
    from app.services import voice_matching as vm
    v = VoiceLibrary(voice_code="male_a", speaker_id="Uncle_Fu", gender_presentation="male",
                     perceived_age="mature", timbre=["低沉"], personality_tags=["成熟"],
                     speaking_styles=[])
    p = {"gender_presentation": "male", "perceived_age": "mature",
         "timbre": ["低沉"], "personality": ["成熟"], "speaking_style": []}
    s = vm.score_voice(v, p)
    assert s["gender"] == 100 and s["age"] == 100 and s["timbre"] == 100
    p2 = {**p, "gender_presentation": "female"}
    s2 = vm.score_voice(v, p2)
    assert s2["gender"] == 0
    p3 = {"gender_presentation": "unknown", "perceived_age": "unknown",
          "timbre": [], "personality": [], "speaking_style": []}
    s3 = vm.score_voice(v, p3)
    assert s3["gender"] == 60 and s3["age"] == 50


def test_match_degrades_without_llm_and_respects_lock(env):
    client, tmp_path, Session = env
    db = Session()
    _seed_voices(db)
    pid = _seed_project(env)
    chars = _seed_characters(db, pid, ["小马", "小兔"])
    from app.models import VoiceProfile
    from app.models import ids
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    vp_lock = VoiceProfile(id=ids.voice_profile_id(), project_id=pid,
                           character_id=chars[1].id, voice_id="Vivian", voice_name="女性音色 F",
                           is_default=True, approved=True, is_locked=True, source="manual",
                           created_at=now, updated_at=now)
    db.add(vp_lock)
    db.commit()
    db.close()
    r = client.post(f"/api/projects/{pid}/voices/match", json={})
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["total"] == 1
    assert data["skipped"][0]["character_id"] == chars[1].id
    assert data["skipped"][0]["reason"] == "已锁定"
    m = data["matched"][0]
    assert m["character_id"] == chars[0].id
    assert m["match_score"] > 0
    assert m["speaker_id"] in ("Uncle_Fu", "Dylan", "Vivian")


def test_confirm_voice_releases_waiting_segments(env):
    client, tmp_path, Session = env
    db = Session()
    _seed_voices(db)
    pid = _seed_project(env)
    chars = _seed_characters(db, pid, ["小马"])
    from app.models import AudioSegment, VoiceProfile
    from app.models import ids
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    vp = VoiceProfile(id=ids.voice_profile_id(), project_id=pid,
                      character_id=chars[0].id, voice_id="Dylan", voice_name="男性音色 B",
                      is_default=True, approved=False, source="ai",
                      created_at=now, updated_at=now)
    db.add(vp)
    seg = AudioSegment(id=ids.audio_segment_id(), project_id=pid, episode=1,
                       track_type="dialogue", segment_type="character_dialogue",
                       character_id=chars[0].id, text="你好呀",
                       generation_status="waiting_voice_confirmation",
                       review_status="pending", version=1)
    db.add(seg)
    seg2 = AudioSegment(id=ids.audio_segment_id(), project_id=pid, episode=1,
                        track_type="dialogue", segment_type="character_dialogue",
                        character_id=chars[0].id, text="第二条",
                        generation_status="pending", review_status="pending", version=1)
    db.add(seg2)
    db.commit()
    db.close()
    r = client.post(f"/api/projects/{pid}/characters/{chars[0].id}/voice/confirm", json={})
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["released_segments"] == 1
    db = Session()
    from sqlalchemy import select
    seg_after = db.get(AudioSegment, seg.id)
    assert seg_after.generation_status == "pending"
    seg2_after = db.get(AudioSegment, seg2.id)
    assert seg2_after.generation_status == "pending"
    vp_after = db.execute(select(VoiceProfile).where(VoiceProfile.character_id == chars[0].id)).scalars().first()
    assert vp_after.approved is True
    db.close()


def test_lock_unlock_and_binding_detail(env):
    client, tmp_path, Session = env
    db = Session()
    _seed_voices(db)
    pid = _seed_project(env)
    chars = _seed_characters(db, pid, ["老牛"])
    from app.models import VoiceProfile
    from app.models import ids
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    vp = VoiceProfile(id=ids.voice_profile_id(), project_id=pid,
                      character_id=chars[0].id, voice_id="Uncle_Fu", voice_name="男性音色 A",
                      is_default=True, approved=False, source="ai", match_score=88.5,
                      match_reason="测试原因", created_at=now, updated_at=now)
    db.add(vp)
    db.commit()
    cid = chars[0].id
    db.close()
    r = client.get(f"/api/projects/{pid}/characters/{cid}/voice/binding")
    assert r.status_code == 200
    b = r.json()["binding"]
    assert b["voice_id"] == "Uncle_Fu"
    assert b["match_score"] == 88.5
    assert b["status"] == "pending"
    r = client.post(f"/api/projects/{pid}/characters/{cid}/voice/lock")
    assert r.status_code == 200 and r.json()["is_locked"] is True
    r = client.post(f"/api/projects/{pid}/characters/{cid}/voice/unlock")
    assert r.status_code == 200 and r.json()["is_locked"] is False
    r = client.post(f"/api/projects/{pid}/characters/chr_none/voice/lock")
    assert r.status_code == 404


_DESIGN_WF = {
    "1": {
        "class_type": "Qwen3VoiceDesign",
        "_meta": {
            "title": "提示词生成音色, $tts_text.text!, $tts_design_prompt.instruct!, $tts_lang.language, $seed"
        },
        "inputs": {
            "text": "你好。",
            "instruct": "温柔清亮、自然亲切的年轻女声，吐字清晰，语速适中",
            "language": "Auto",
            "seed": 42,
        },
    },
    "2": {
        "class_type": "SaveAudioMP3",
        "_meta": {"title": "$output.voice"},
        "inputs": {"audio": ["1", 0], "filename_prefix": "audio/voice_design", "quality": "320k"},
    },
}


def test_match_design_voices_skips_existing(env, monkeypatch):
    """单集资产库一键匹配自定义音色：已有音色跳过，其余生成提示词音色并排队试听。"""
    import json

    client, tmp_path, Session = env
    pid = _seed_project(env)
    db = Session()
    chars = _seed_characters(db, pid, ["林晓", "陈默"])
    from app.models import Job, VoiceProfile
    from app.models import ids

    now = datetime.now(timezone.utc).replace(tzinfo=None)
    db.add(
        VoiceProfile(
            id=ids.voice_profile_id(),
            project_id=pid,
            character_id=chars[1].id,
            voice_id="Vivian",
            voice_name="既有音色",
            mode="custom_voice",
            is_default=True,
            approved=True,
            source="manual",
            created_at=now,
            updated_at=now,
        )
    )
    db.commit()
    db.close()

    from app.services.series import library_voice_design as voice_design_mod

    design_prompt = "温柔清亮、自然亲切的年轻女声，吐字清晰，语速适中"
    design_name = "林晓·清澈少女音"

    class _FakeDesignLLM:
        def __init__(self, *args, **kwargs):
            pass

        def chat_json(self, system_prompt, prompt, **kwargs):
            return {
                "characters": [
                    {
                        "item_id": chars[0].id,
                        "voice_name": design_name,
                        "design_prompt": design_prompt,
                        "audition_text": "你好，我是林晓。",
                    }
                ]
            }

    monkeypatch.setattr(voice_design_mod, "LLMClient", _FakeDesignLLM)

    # 没有提示词音色工作流：直接阻断，不生成任何音色
    r = client.post(f"/api/projects/{pid}/voices/design-match", json={})
    assert r.status_code == 422, r.text
    assert r.json()["detail"]["code"] == "voice_design_workflow_missing"
    db = Session()
    assert db.query(VoiceProfile).filter(VoiceProfile.character_id == chars[0].id).count() == 0
    db.close()

    wf = client.post(
        "/api/workflows",
        data={"name": "提示词生成音色", "workflow_type": "tts"},
        files={"file": ("voice_design.json", json.dumps(_DESIGN_WF), "application/json")},
    )
    assert wf.status_code == 201, wf.text
    wf_id = wf.json()["id"]

    r = client.post(f"/api/projects/{pid}/voices/design-match", json={})
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["total"] == 1
    assert data["inherited"] == 0 and data["generated"] == 1
    assert data["skipped"] == [
        {"character_id": chars[1].id, "name": "陈默", "reason": "已存在音色"}
    ]
    m = data["matched"][0]
    assert m["character_id"] == chars[0].id
    assert m["voice_mode"] == "voice_design"
    assert m["voice_name"] == design_name
    assert m["design_prompt"] == design_prompt
    assert m["preview_text"] == "你好，这是音色试听。"
    assert m["source"] == "generated"
    assert m["preview_cached"] is False
    assert m["library_synced"] is False
    assert m["library_item_id"] is None
    assert m["job_id"] == data["jobs"][chars[0].id]

    from app.services import tts_params

    db = Session()
    vp = db.get(VoiceProfile, m["voice_profile_id"])
    assert vp is not None
    assert vp.mode == "voice_design"
    assert vp.voice_id.startswith("design_")
    assert vp.voice_name == design_name
    assert vp.default_instruct == design_prompt
    assert vp.voice_seed == 42
    assert vp.approved is True and vp.is_default is True and vp.enabled is True
    assert vp.source == "ai"
    assert vp.preview_asset_id is None

    job = db.get(Job, m["job_id"])
    assert job is not None
    assert job.job_type == "generate_audio"
    assert job.status == "queued"
    assert job.workflow_id == wf_id
    assert job.priority == 50
    assert job.input_snapshot["voice_preview"] is True
    assert job.input_snapshot["voice_profile_id"] == vp.id
    assert job.input_snapshot["preview_text"] == "你好，这是音色试听。"
    assert job.input_snapshot["preview_signature"] == tts_params.preview_signature(
        vp, "你好，这是音色试听。"
    )
    db.close()

    # 再次执行：已有音色的角色全部跳过，不重复生成音色和试听任务
    r2 = client.post(f"/api/projects/{pid}/voices/design-match", json={})
    assert r2.status_code == 200
    data2 = r2.json()
    assert data2["total"] == 0
    assert data2["inherited"] == 0 and data2["generated"] == 0
    assert len(data2["skipped"]) == 2
    db = Session()
    assert db.query(VoiceProfile).filter(VoiceProfile.project_id == pid).count() == 2
    assert db.query(Job).filter(Job.job_type == "generate_audio").count() == 1
    db.close()


def test_match_design_voices_reuses_library_voice_with_audition(env):
    """公共库对应角色已有音色与试听音频：直接沿用，不重新生成任务，试听缓存命中。"""
    from pathlib import Path

    from app.models import Asset, Job, SeriesEpisode, SeriesLibraryAsset, VoiceProfile
    from app.services import tts_params
    from app.services.series.asset_library_service import normalize_name

    client, tmp_path, Session = env
    pid = _seed_project(env)
    series = client.post("/api/series", json={"name": "复用公共库音色系列"}).json()
    db = Session()
    chars = _seed_characters(db, pid, ["林晓"])
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    audition = tmp_path / "library_audition.wav"
    audition.write_bytes(b"RIFFfake-audition")
    item = SeriesLibraryAsset(
        series_id=series["id"],
        asset_type="character",
        name="林晓",
        normalized_name=normalize_name("林晓"),
        file_path="",
        voice_mode="design",
        voice_id="design_public",
        voice_name="公共库少女音",
        voice_language="Chinese",
        voice_design_prompt="清亮少女音，语气温柔",
        voice_seed=7,
        voice_audition_path=str(audition),
        voice_audition_text="你好，我是林晓。",
        created_at=now,
    )
    db.add(item)
    db.add(
        SeriesEpisode(
            series_id=series["id"], project_id=pid, episode_number=1, title="第 1 集"
        )
    )
    db.commit()
    item_id = item.id
    char_id = chars[0].id
    db.close()

    r = client.post(f"/api/projects/{pid}/voices/design-match", json={})
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["total"] == 1
    assert data["inherited"] == 1 and data["generated"] == 0
    assert data["jobs"] == {}
    m = data["matched"][0]
    assert m["character_id"] == char_id
    assert m["source"] == "library"
    assert m["preview_cached"] is True
    assert m["job_id"] is None
    assert m["library_synced"] is True
    assert m["library_item_id"] == item_id
    assert m["voice_mode"] == "voice_design"
    assert m["voice_name"] == "公共库少女音"
    assert m["design_prompt"] == "清亮少女音，语气温柔"
    assert m["seed"] == 7

    db = Session()
    try:
        vp = (
            db.query(VoiceProfile)
            .filter_by(project_id=pid, character_id=char_id)
            .one()
        )
        assert vp.mode == "voice_design"
        assert vp.voice_name == "公共库少女音"
        assert vp.default_instruct == "清亮少女音，语气温柔"
        assert vp.voice_seed == 7
        assert vp.source == "inherited"
        assert vp.preview_asset_id
        assert vp.preview_text == "你好，这是音色试听。"
        assert vp.preview_signature == tts_params.preview_signature(
            vp, "你好，这是音色试听。"
        )
        asset = db.get(Asset, vp.preview_asset_id)
        assert asset is not None and asset.asset_type == "audio"
        assert asset.project_id == pid
        assert asset.input_snapshot["source_series_library_asset_id"] == item_id
        assert Path(asset.file_path).exists()
        # 仅沿用公共库已有音色，不新建合成任务，也不改动公共库音色
        assert db.query(Job).filter(Job.project_id == pid).count() == 0
        lib = db.get(SeriesLibraryAsset, item_id)
        assert lib.voice_design_prompt == "清亮少女音，语气温柔"
        assert lib.voice_id == "design_public"
    finally:
        db.close()

    cache = client.get(f"/api/audio/voices/{m['voice_profile_id']}/preview/cache")
    assert cache.status_code == 200, cache.text
    assert cache.json()["cached"] is True
    # 前端 assets 走 /api 前缀（nginx 把 /assets 当静态目录）
    assert cache.json()["audio_url"].startswith("/api/assets/")


def test_match_design_voices_reuses_library_voice_without_audition_queues_preview(env):
    """公共库已有音色但尚无试听音频：直接沿用音色，只为试听排队且不改公共库。"""
    import json

    from app.models import Job, SeriesEpisode, SeriesLibraryAsset
    from app.services.series.asset_library_service import normalize_name

    client, _tmp_path, Session = env
    pid = _seed_project(env)
    series = client.post("/api/series", json={"name": "沿用公共库无试听系列"}).json()
    db = Session()
    chars = _seed_characters(db, pid, ["林晓"])
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    item = SeriesLibraryAsset(
        series_id=series["id"],
        asset_type="character",
        name="林晓",
        normalized_name=normalize_name("林晓"),
        file_path="",
        voice_mode="design",
        voice_id="design_public",
        voice_name="公共库少女音",
        voice_language="Chinese",
        voice_design_prompt="清亮少女音",
        voice_seed=7,
        created_at=now,
    )
    db.add(item)
    db.add(
        SeriesEpisode(
            series_id=series["id"], project_id=pid, episode_number=1, title="第 1 集"
        )
    )
    db.commit()
    item_id = item.id
    db.close()

    wf = client.post(
        "/api/workflows",
        data={"name": "提示词生成音色", "workflow_type": "tts"},
        files={"file": ("voice_design.json", json.dumps(_DESIGN_WF), "application/json")},
    )
    assert wf.status_code == 201, wf.text
    wf_id = wf.json()["id"]

    r = client.post(f"/api/projects/{pid}/voices/design-match", json={})
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["total"] == 1
    assert data["inherited"] == 1 and data["generated"] == 0
    m = data["matched"][0]
    assert m["source"] == "library"
    assert m["preview_cached"] is False
    assert m["job_id"] == data["jobs"][m["character_id"]]

    db = Session()
    try:
        job = db.get(Job, m["job_id"])
        assert job.workflow_id == wf_id
        assert job.input_snapshot["voice_preview"] is True
        assert "library_voice_audition" not in job.input_snapshot
        lib = db.get(SeriesLibraryAsset, item_id)
        assert lib.voice_audition_path is None
        assert lib.voice_design_prompt == "清亮少女音"
    finally:
        db.close()


def test_match_design_voices_generates_and_syncs_to_library(env, monkeypatch):
    """公共库对应角色无音色：生成提示词音色并回写公共库，同时排队试听并回填公共库试听。"""
    import json

    from app.models import Job, SeriesEpisode, SeriesLibraryAsset, VoiceProfile
    from app.services.series import library_service
    from app.services.series import library_voice_design as voice_design_mod
    from app.services.series.asset_library_service import normalize_name

    client, tmp_path, Session = env
    pid = _seed_project(env)
    series = client.post("/api/series", json={"name": "同步公共库音色系列"}).json()
    db = Session()
    chars = _seed_characters(db, pid, ["林晓", "陈默"])
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    item_new = SeriesLibraryAsset(
        series_id=series["id"],
        asset_type="character",
        name="林晓",
        normalized_name=normalize_name("林晓"),
        file_path="",
        created_at=now,
    )
    audition = tmp_path / "chenmo_audition.wav"
    audition.write_bytes(b"RIFFfake-chenmo")
    item_existing = SeriesLibraryAsset(
        series_id=series["id"],
        asset_type="character",
        name="陈默",
        normalized_name=normalize_name("陈默"),
        file_path="",
        voice_mode="design",
        voice_id="design_chenmo",
        voice_name="陈默公共音色",
        voice_language="Chinese",
        voice_design_prompt="低沉男声",
        voice_seed=9,
        voice_audition_path=str(audition),
        created_at=now,
    )
    db.add_all([item_new, item_existing])
    db.add(
        SeriesEpisode(
            series_id=series["id"], project_id=pid, episode_number=1, title="第 1 集"
        )
    )
    db.commit()
    item_new_id = item_new.id
    char_new_id, char_existing_id = chars[0].id, chars[1].id
    db.close()

    design_prompt = "清亮少女音，语速轻快"
    design_name = "林晓·新声音"

    class _FakeDesignLLM:
        def __init__(self, *args, **kwargs):
            pass

        def chat_json(self, system_prompt, prompt, **kwargs):
            return {
                "characters": [
                    {
                        "item_id": char_new_id,
                        "voice_name": design_name,
                        "design_prompt": design_prompt,
                        "audition_text": "你好，我是林晓。",
                    }
                ]
            }

    monkeypatch.setattr(voice_design_mod, "LLMClient", _FakeDesignLLM)
    wf = client.post(
        "/api/workflows",
        data={"name": "提示词生成音色", "workflow_type": "tts"},
        files={"file": ("voice_design.json", json.dumps(_DESIGN_WF), "application/json")},
    )
    assert wf.status_code == 201, wf.text

    r = client.post(f"/api/projects/{pid}/voices/design-match", json={})
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["total"] == 2
    assert data["inherited"] == 1 and data["generated"] == 1
    assert [m["character_id"] for m in data["matched"]] == [
        char_new_id,
        char_existing_id,
    ]
    gen_m, inherited_m = data["matched"]
    assert gen_m["source"] == "generated"
    assert gen_m["library_synced"] is True
    assert gen_m["library_item_id"] == item_new_id
    assert gen_m["preview_cached"] is False
    assert gen_m["job_id"] == data["jobs"][char_new_id]
    assert inherited_m["source"] == "library"
    assert inherited_m["preview_cached"] is True
    assert inherited_m["job_id"] is None

    db = Session()
    try:
        vp = db.get(VoiceProfile, gen_m["voice_profile_id"])
        assert vp.mode == "voice_design" and vp.source == "ai"
        item = db.get(SeriesLibraryAsset, item_new_id)
        assert item.voice_mode == "design"
        assert item.voice_name == design_name
        assert item.voice_design_prompt == design_prompt
        assert item.voice_language == "Chinese"
        assert item.voice_seed == 42
        assert item.voice_id.startswith("design_")
        assert item.voice_library_id is None
        assert item.voice_audition_text == "你好，这是音色试听。"
        assert item.voice_audition_path is None

        job = db.get(Job, gen_m["job_id"])
        snapshot = job.input_snapshot
        assert snapshot["voice_preview"] is True
        assert snapshot["library_voice_audition"] is True
        assert snapshot["series_id"] == series["id"]
        assert snapshot["library_item_id"] == item_new_id
        assert snapshot["voice_design_prompt"] == design_prompt
        assert snapshot["voice_language"] == "Chinese"
        assert snapshot["voice_seed"] == 42
        assert snapshot["audition_text"] == "你好，这是音色试听。"

        # 模拟执行器产出试听音频后回填公共库角色条目
        generated_audio = tmp_path / "generated_audition.wav"
        generated_audio.write_bytes(b"RIFFfake-generated")
        job.status = "succeeded"
        assert (
            library_service.save_voice_audition_from_job(
                db, job, [{"asset_type": "audio", "file_path": str(generated_audio)}]
            )
            is True
        )
        db.flush()
        db.refresh(item)
        assert item.voice_audition_path
        assert item.voice_audition_text == "你好，这是音色试听。"
        db.commit()
    finally:
        db.close()
