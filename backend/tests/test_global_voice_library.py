import json
import uuid
from datetime import UTC, datetime

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import sessionmaker

from app.core.database import make_engine
from app.main import app
from app.models import Base, Job, VoiceLibrary, VoiceProfile, ids
from app.models.production import Workflow


@pytest.fixture()
def env(tmp_path, monkeypatch):
    engine = make_engine(f"sqlite:///{tmp_path / 'test.db'}")
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    import app.core.database as db_mod
    monkeypatch.setattr(db_mod, "engine", engine)
    monkeypatch.setattr(db_mod, "SessionLocal", session)
    monkeypatch.setenv("DLAB_MEDIA_DIR", str(tmp_path / "media"))
    import app.core.config as cfg_mod
    cfg_mod.clear_settings_cache()
    db = session()
    now = datetime.now(UTC).replace(tzinfo=None)
    for source, name, node in (
        ("preset", "wf_tts_qwen3_custom_voice", "Qwen3TTSCustomVoice"),
        ("design", "wf_tts_qwen3_voice_design", "Qwen3TTSVoiceDesign"),
        ("clone", "wf_tts_qwen3_voice_clone", "Qwen3TTSVoiceClone"),
    ):
        db.add(Workflow(
            id=f"wf_{source}", name=name, workflow_type="tts",
            definition={"1": {"class_type": node}},
            capabilities={"audio": {"voice_mode": source, "accepts_tts_reference_audio": source == "clone"}},
            parsed_schema={"params": {
                "tts_text": {"key": "tts_text", "type": "textarea", "semantic": "tts_text"},
                "tts_voice": {"key": "tts_voice", "type": "string", "semantic": "tts_voice"},
            }, "outputs": [], "errors": [], "warnings": []},
            created_at=now, updated_at=now,
        ))
    db.commit()
    return TestClient(app), session, tmp_path


def _clone_upload(env):
    from app.api.v1.voice_library import _draft_root
    token = uuid.uuid4().hex
    root = _draft_root()
    (root / f"{token}.wav").write_bytes(b"reference")
    (root / f"{token}.json").write_text(json.dumps({"filename": f"{token}.wav", "duration_ms": 5000}))
    return token


def test_crud_three_sources_filters_and_immutable_source(env):
    client, _db, _ = env
    preset = client.post("/api/voice-library", json={
        "name": "薇薇安", "source_type": "preset", "voice_code": "female_f", "speaker_id": "Vivian",
        "speaking_styles": ["温柔"], "gender_presentation": "female",
    })
    assert preset.status_code == 200, preset.text
    assert preset.json()["source_type"] == "preset"
    design = client.post("/api/voice-library", json={
        "name": "设计音色", "source_type": "design", "design_prompt": "沉稳的中年男声", "seed": 7,
    })
    assert design.status_code == 200, design.text
    assert design.json()["voice_code"].startswith("global_design_")
    clone = client.post("/api/voice-library", json={
        "name": "克隆音色", "source_type": "clone", "upload_token": _clone_upload(env),
        "reference_text": "参考文本",
    })
    assert clone.status_code == 200, clone.text
    assert clone.json()["reference_duration_ms"] == 5000

    listed = client.get("/api/voice-library", params={"source": "design", "enabled": True}).json()
    assert listed["total"] == 1 and listed["items"][0]["design_prompt"] == "沉稳的中年男声"
    assert client.patch(f"/api/voice-library/{design.json()['id']}", json={"design_prompt": "换声音"}).status_code == 409
    patched = client.patch(f"/api/voice-library/{design.json()['id']}", json={"description": "新资料", "enabled": False})
    assert patched.status_code == 200 and patched.json()["description"] == "新资料" and not patched.json()["enabled"]


def test_language_normalization_filter_and_language_preview_text(env, monkeypatch):
    client, _db, _ = env
    cn = client.post("/api/voice-library", json={
        "name": "预设中文", "source_type": "preset", "voice_code": "female_f", "speaker_id": "Vivian",
        "language": "中文", "gender_presentation": "female",
    })
    assert cn.status_code == 200, cn.text
    assert cn.json()["language"] == "Chinese", "纯中文别名入库应归一为枚举码"
    dialect = client.post("/api/voice-library", json={
        "name": "预设京腔", "source_type": "preset", "voice_code": "male_b", "speaker_id": "Dylan",
        "language": "中文（京腔）", "gender_presentation": "male",
    }).json()
    assert dialect["language"] == "中文（京腔）", "带口音修饰的标签保留原文"
    en = client.post("/api/voice-library", json={
        "name": "预设英文", "source_type": "preset", "voice_code": "male_d", "speaker_id": "Ryan",
        "language": "英文", "gender_presentation": "male",
    }).json()
    assert en["language"] == "English"

    # 按语种码筛选能覆盖库内中文写法（中文 / 中文（京腔）），且不混入其他语种
    listed_cn = {item["name"] for item in client.get("/api/voice-library", params={"language": "Chinese"}).json()["items"]}
    assert listed_cn == {"预设中文", "预设京腔"}
    listed_en = {item["name"] for item in client.get("/api/voice-library", params={"language": "English"}).json()["items"]}
    assert listed_en == {"预设英文"}
    # 传中文别名查询也等价
    assert {item["name"] for item in client.get("/api/voice-library", params={"language": "英文"}).json()["items"]} == {"预设英文"}

    # patch 也走同一归一
    patched = client.patch(f"/api/voice-library/{dialect['id']}", json={"language": "日语"})
    assert patched.status_code == 200 and patched.json()["language"] == "Japanese"

    # 标准试听文本按语种选句：英文音色不再用中文试听句
    seen = []

    class _FakeJob:
        id = "job_fake"

    def _fake_create(snapshot):
        seen.append(snapshot)
        return _FakeJob()

    import app.api.v1.voice_library as vl

    monkeypatch.setattr(vl, "_create_preview_job", _fake_create)
    monkeypatch.setattr(vl, "_enqueue", lambda job, db: None)
    resp = client.post(f"/api/voice-library/{en['id']}/preview", json={})
    assert resp.status_code == 200, resp.text
    assert seen[-1]["standard_text"] == "Hello, this is a voice preview."
    resp_cn = client.post(f"/api/voice-library/{cn.json()['id']}/preview", json={})
    assert resp_cn.status_code == 200, resp_cn.text
    assert seen[-1]["standard_text"] == "你好，这是音色试听。"


def test_preview_routes_standard_cache_and_custom_draft(env):
    client, db, _ = env
    voice = client.post("/api/voice-library", json={
        "name": "设计音色", "source_type": "design", "design_prompt": "清澈年轻女声",
    }).json()
    standard = client.post(f"/api/voice-library/{voice['id']}/preview", json={})
    assert standard.status_code == 200, standard.text
    job = db().get(Job, standard.json()["job_id"])
    assert job.input_snapshot["standard_preview"] is True
    assert job.input_snapshot["tts_params"]["tts_design_prompt"] == "清澈年轻女声"
    custom = client.post(f"/api/voice-library/{voice['id']}/preview", json={"text": "只试听这一句"})
    custom_job = db().get(Job, custom.json()["job_id"])
    assert custom_job.input_snapshot["standard_preview"] is False
    assert custom_job.input_snapshot["tts_params"]["tts_text"] == "只试听这一句"
    draft = client.post("/api/voice-library/draft-preview", json={
        "source_type": "clone", "upload_token": _clone_upload(env), "reference_text": "可选文本",
    })
    assert draft.status_code == 200, draft.text
    draft_job = db().get(Job, draft.json()["job_id"])
    assert draft_job.input_snapshot["standard_preview"] is False
    assert draft_job.input_snapshot["tts_params"]["__media__"]["tts_voice_ref"].endswith(".wav")


def test_referenced_voice_is_disabled_not_deleted_and_global_tts_params(env):
    client, session, _ = env
    voice = client.post("/api/voice-library", json={
        "name": "克隆音色", "source_type": "clone", "upload_token": _clone_upload(env),
        "reference_text": "参考文本",
    }).json()
    db = session()
    pid = client.post("/api/projects", json={"name": "引用测试", "aspect_ratio": "16:9"}).json()["id"]
    character = client.post("/api/characters", json={"project_id": pid, "name": "角色"}).json()
    profile = VoiceProfile(id=ids.voice_profile_id(), project_id=pid, character_id=character["id"], voice_library_id=voice["id"], voice_id="old")
    db.add(profile)
    db.commit()
    deleted = client.delete(f"/api/voice-library/{voice['id']}")
    assert deleted.status_code == 200 and deleted.json() == {
        "deleted": False, "disabled": True, "voice": deleted.json()["voice"],
    }
    assert db.get(VoiceLibrary, voice["id"]).enabled is False

    from app.services import tts_params
    resolved = tts_params.resolve_voice_profile(VoiceProfile(voice_library_id=voice["id"]), db)
    params = tts_params.build_preview_params(resolved, "测试")
    assert resolved.mode == "voice_clone"
    assert params["tts_voice_ref"].endswith(".wav")
    assert params["tts_text"] == "测试"


def test_narration_accepts_global_voice_and_legacy_speaker(env):
    client, _, _ = env
    voice = client.post("/api/voice-library", json={
        "name": "薇薇安", "source_type": "preset", "voice_code": "female_f", "speaker_id": "Vivian",
    }).json()
    pid = client.post("/api/projects", json={"name": "旁白音色", "aspect_ratio": "16:9"}).json()["id"]
    response = client.put(f"/api/audio/projects/{pid}/narrator-voice", json={
        "narrator_voice": {"voice_library_id": voice["id"]},
    })
    assert response.status_code == 200, response.text
    assert response.json()["narrator_voice"]["speaker"] == "female_f"
    assert response.json()["narrator_voice"]["voice_library_id"] == voice["id"]
    legacy = client.put(f"/api/audio/projects/{pid}/narrator-voice", json={"narrator_voice": {"speaker": "Dylan"}})
    assert legacy.status_code == 200

def test_save_voice_reuses_draft_preview_asset(env):
    """保存设计/克隆音色时，把已完成的草稿试听音频复用为标准试听缓存（不重复合成）。"""
    client, session, _ = env
    from app.models import Asset
    draft = client.post("/api/voice-library/draft-preview", json={
        "source_type": "design", "design_prompt": "清澈年轻女声", "name": "草稿音色",
    })
    assert draft.status_code == 200, draft.text
    db = session()
    job = db.get(Job, draft.json()["job_id"])
    project_id = client.post("/api/projects", json={"name": "音色缓存", "aspect_ratio": "16:9"}).json()["id"]
    db.add(Asset(id="ast_draftprev", project_id=project_id, asset_type="audio", name="draft_preview",
                 version=1, file_path="data/media/ast_draftprev_v1.mp3"))
    job.status = "succeeded"
    job.result = {"assets": [{"asset_id": "ast_draftprev", "asset_type": "audio"}]}
    db.commit()

    saved = client.post("/api/voice-library", json={
        "name": "清亮女声", "source_type": "design", "design_prompt": "清澈年轻女声",
        "preview_job_id": draft.json()["job_id"],
    })
    assert saved.status_code == 200, saved.text
    assert saved.json()["preview_asset_id"] == "ast_draftprev"
    assert saved.json()["preview_url"] == "/api/assets/ast_draftprev/file"

    # 提示词不一致的草稿音频不允许挂到新音色上
    mismatched = client.post("/api/voice-library", json={
        "name": "另一个设计音色", "source_type": "design", "design_prompt": "低沉沧桑男声",
        "preview_job_id": draft.json()["job_id"],
    })
    assert mismatched.status_code == 200, mismatched.text
    assert mismatched.json()["preview_asset_id"] is None

def test_clone_without_reference_text_is_rejected(env):
    """克隆必须提供参考文本。

    节点（Qwen3VoiceClone）缺 ref_text 直接 ValueError；留空若沿用工作流模板里的示例
    文本「你好。」则与参考音频不符，实测合成出 163.8s（2048 token 打满）的循环长音。
    """
    client, session, _ = env
    draft = client.post("/api/voice-library/draft-preview", json={
        "source_type": "clone", "upload_token": _clone_upload(env),
    })
    assert draft.status_code == 422
    assert draft.json()["detail"]["code"] == "voice_reference_text_required"

    save = client.post("/api/voice-library", json={
        "name": "克隆音色", "source_type": "clone", "upload_token": _clone_upload(env),
    })
    assert save.status_code == 422
    assert client.get("/api/voice-library/capabilities").json()["clone_upload"]["reference_text_optional"] is False

    provided = client.post("/api/voice-library/draft-preview", json={
        "source_type": "clone", "upload_token": _clone_upload(env), "reference_text": "这是参考文本",
    })
    assert provided.status_code == 200, provided.text
    job = session().get(Job, provided.json()["job_id"])
    assert job.input_snapshot["tts_params"]["tts_ref_text"] == "这是参考文本"

def test_preset_voice_is_unique_by_speaker(env):
    """同一模型音色（speaker_id）不允许在预设音色库里建两条。

    从「模型音色」下拉新建时 voice_code 是模型别名（如 Sohee），历史条目是
    voice_code=female_i + speaker_id=Sohee，只比 voice_code 拦不住重复条目。
    """
    client, _, _ = env
    first = client.post("/api/voice-library", json={
        "name": "女性音色 I", "source_type": "preset", "voice_code": "female_i", "speaker_id": "Sohee",
    })
    assert first.status_code == 200, first.text
    dup = client.post("/api/voice-library", json={
        "name": "素熙", "source_type": "preset", "voice_code": "Sohee", "speaker_id": "Sohee",
    })
    assert dup.status_code == 409
    assert dup.json()["detail"]["code"] == "voice_preset_exists"
    assert "女性音色 I" in dup.json()["detail"]["message"]

def test_preset_library_voice_uses_speaker_alias_for_generation(env):
    """预设音色走角色/旁白生成时，tts_voice 必须是模型别名（speaker_id）。

    resolve_voice_profile 曾把 voice_id 写成库内编号 voice_code（female_f），
    ComfyUI 会 value_not_in_list；与 voice_library._tts_snapshot / voice_matching 同口径。
    """
    client, session, _ = env
    voice = client.post("/api/voice-library", json={
        "name": "薇薇安", "source_type": "preset", "voice_code": "female_f", "speaker_id": "Vivian",
    }).json()
    from app.services import tts_params
    db = session()
    resolved = tts_params.resolve_voice_profile(
        VoiceProfile(voice_library_id=voice["id"], mode="custom_voice"), db)
    assert resolved is not None
    assert resolved.mode == tts_params.VOICE_MODE_PRESET
    assert resolved.voice_id == "Vivian"
    assert tts_params.build_preview_params(resolved, "测试")["tts_voice"] == "Vivian"

    design = client.post("/api/voice-library", json={
        "name": "设计音色", "source_type": "design", "design_prompt": "清亮女声",
    }).json()
    resolved_design = tts_params.resolve_voice_profile(
        VoiceProfile(voice_library_id=design["id"]), db)
    assert resolved_design.voice_id == design["voice_code"]
