"""连续集简化后的公共素材库 + 三集剧本到视频全流程（mock）。

覆盖：
1. 单集剧本提交 → 制作解析 → 解析确认；
2. 生成的角色/场景/道具资产自动进入公共素材库（无需手工收录）；
3. 解析确认后按同名把公共素材自动引入本集项目（快照复制、可追溯、幂等）；
4. 公共素材支持改名、上传替换、移除；同名冲突拒绝、跨系列拒绝；
5. 三集各自的资产 → 分镜图 → 视频（mock 渲染，不依赖 LLM / ComfyUI）；
6. 删除公共素材不影响已引入的集。
"""
import json

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import sessionmaker

from app.core.database import make_engine
from app.main import app
from app.models import Asset, Base, Character, ParseVersion, Project, Prop, Scene

FAKE_OUTLINE = {
    "total_episodes": 1,
    "estimated_total_duration": 60,
    "dialogue_char_estimate": 40,
    "episodes": [
        {"episode": 1, "title": "第1集", "estimated_duration": 60, "estimated_shots": 2},
    ],
}

FAKE_PARSE = {
    "project_analysis": {
        "summary": "教室里的笔记本",
        "theme": "误会",
        "highlights": [],
        "foreshadowing": [],
    },
    "characters": [{"name": "林晓", "description": "学生", "traits": "细心", "appearance": "短发"}],
    "props": [{"name": "笔记本", "description": "蓝色封面", "appearance": "磨损"}],
    "scenes": [
        {
            "episode": 1,
            "title": "教室",
            "description": "午后教室",
            "time_note": "白天",
            "shots": [
                {
                    "episode": 1,
                    "seq": 1,
                    "scene_id": "教室",
                    "character_id": "林晓",
                    "dialogue": "你看见我的笔记本了吗？",
                    "duration": 5,
                    "image_prompt": "教室里的 @林晓",
                    "shot_kind": "dialogue",
                }
            ],
        }
    ],
    "episodes": [
        {
            "episode": 1,
            "goal": "建立误会",
            "rhythm_curve": "平稳",
            "cliffhanger_type": "信息缺失",
            "hook_to_next": "笔记本下落",
            "locked": False,
        }
    ],
}

_IMAGE_WF = {
    "1": {
        "class_type": "EmptyLatentImage",
        "_meta": {"title": "$~width, $~height"},
        "inputs": {"width": 512, "height": 288, "batch_size": 1},
    },
    "2": {
        "class_type": "SaveImage",
        "_meta": {"title": "$output.cover"},
        "inputs": {"images": ["1", 0]},
    },
}

_VIDEO_WF = {
    "1": {
        "class_type": "EmptyLatentImage",
        "_meta": {"title": "$~width, $~height"},
        "inputs": {"width": 512, "height": 288, "batch_size": 1},
    },
    "2": {
        "class_type": "SaveVideo",
        "_meta": {"title": "$output.clip"},
        "inputs": {"images": ["1", 0]},
    },
}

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


class FakeLLM:
    """确定性 LLM：解析只返回固定 JSON，不触达外网。"""

    def __init__(self, *args, **kwargs):
        self.model = "mock-llm"
        self.last_metadata = {}

    def chat_stream(self, system_prompt, prompt, **kwargs):
        text = json.dumps(FAKE_PARSE, ensure_ascii=False)
        on_delta = kwargs.get("on_delta")
        if on_delta:
            on_delta(text)
        return text

    def chat_json(self, system_prompt, prompt, **kwargs):
        return dict(FAKE_PARSE)


@pytest.fixture()
def env(tmp_path, monkeypatch):
    engine = make_engine(f"sqlite:///{tmp_path / 'series_library.db'}")
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)

    import app.core.database as db_mod

    monkeypatch.setattr(db_mod, "engine", engine)
    monkeypatch.setattr(db_mod, "SessionLocal", factory)

    import app.services.script_agent as sa_mod

    monkeypatch.setattr(sa_mod, "SessionLocal", factory)
    monkeypatch.setattr(sa_mod, "LLMClient", FakeLLM)
    monkeypatch.setattr(sa_mod, "analyze_script_outline", lambda *a, **kw: {
        "algorithm_version": "llm-outline-v1.0",
        "char_count": 120,
        "dialogue_char_estimate": FAKE_OUTLINE["dialogue_char_estimate"],
        "estimated_total_duration": FAKE_OUTLINE["estimated_total_duration"],
        "estimated_episodes": 1,
        "episode_breakdown": FAKE_OUTLINE["episodes"],
        "exceeds_batch_limit": False,
        "suggestion": None,
    })

    import app.core.config as cfg_mod

    settings = cfg_mod.Settings(render_mock=True, media_dir=tmp_path / "media")
    monkeypatch.setattr(cfg_mod, "get_settings", lambda: settings)
    import app.worker.executor as ex_mod

    monkeypatch.setattr(ex_mod, "get_settings", lambda: settings)
    import app.services.series.library_service as lib_mod

    monkeypatch.setattr(lib_mod, "get_settings", lambda: settings)
    import app.services.series.asset_library_service as al_mod

    monkeypatch.setattr(al_mod, "get_settings", lambda: settings)
    # 场景板编译走规则兜底，禁止测试触网
    import app.services.scene_plate as plate_mod

    monkeypatch.setattr(plate_mod, "_call_llm", lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("no llm")))

    client = TestClient(app)
    yield client, factory
    engine.dispose()


def _workflow(client: TestClient, name: str, wf_type: str, definition: dict) -> str:
    r = client.post(
        "/api/workflows",
        data={"name": name, "workflow_type": wf_type},
        files={"file": (f"{name}.json", json.dumps(definition), "application/json")},
    )
    assert r.status_code == 201, r.text
    return r.json()["id"]


def _execute(job_id: str) -> dict:
    from app.worker.executor import execute_generate_job

    result = execute_generate_job(job_id)
    assert result.get("ok") is True, result
    return result


def _generate(client: TestClient, url: str, payload: dict) -> str:
    r = client.post(url, json=payload)
    assert r.status_code == 202, r.text
    return r.json()["id"]


def _create_episode(client: TestClient, series_id: str, number: int) -> dict:
    r = client.post(
        f"/api/series/{series_id}/episodes",
        json={"episode_number": number, "title": f"第 {number} 集"},
    )
    assert r.status_code == 201, r.text
    return r.json()


def _submit_and_parse(client: TestClient, series_id: str, episode: dict, text: str) -> dict:
    r = client.post(
        f"/api/series/{series_id}/episodes/{episode['id']}/script-versions",
        json={"content": text, "title": episode["title"], "client_request_id": f"lib-{episode['id']}"},
    )
    assert r.status_code == 201, r.text
    body = r.json()
    project_id = body["project_id"]

    r = client.post(f"/api/episodes/{episode['id']}/analysis", json={})
    assert r.status_code == 202, r.text
    assert set(r.json()["jobs"].keys()) == {"project_parse"}
    job_id = r.json()["jobs"]["project_parse"]

    from app.services.script_agent import execute_script_agent_job

    result = execute_script_agent_job(job_id)
    assert result.get("ok") is True, result

    db = _session()
    try:
        pv = (
            db.query(ParseVersion)
            .filter(ParseVersion.project_id == project_id)
            .order_by(ParseVersion.created_at.desc())
            .first()
        )
        assert pv is not None
        pv_id = pv.id
    finally:
        db.close()

    r = client.post(
        f"/api/projects/{project_id}/parse-versions/{pv_id}/confirm",
        json={"current_parse_version_id": None},
    )
    assert r.status_code == 200, r.text

    # 解析确认后：实体与镜头可由资产/分镜流程使用
    return {"project_id": project_id, "parse_version_id": pv_id, **body}


def _session():
    from app.core.database import SessionLocal

    return SessionLocal()


def _png_bytes(color: tuple[int, int, int], size: tuple[int, int]) -> bytes:
    import io

    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, format="PNG")
    return buf.getvalue()


def _generate_all_assets(client: TestClient, project_id: str, image_wf: str) -> dict:
    db = _session()
    try:
        chars = db.query(Character).filter(Character.project_id == project_id).all()
        scenes = db.query(Scene).filter(Scene.project_id == project_id).all()
        props = db.query(Prop).filter(Prop.project_id == project_id).all()
        char_ids = [c.id for c in chars]
        scene_ids = [s.id for s in scenes]
        prop_ids = [p.id for p in props]
    finally:
        db.close()

    for cid in char_ids:
        _execute(_generate(client, f"/api/characters/{cid}/generate", {"workflow_id": image_wf}))
    for sid in scene_ids:
        _execute(_generate(client, f"/api/scenes/{sid}/generate-baseline", {"workflow_id": image_wf}))
    for pid in prop_ids:
        _execute(_generate(client, f"/api/props/{pid}/generate", {"workflow_id": image_wf}))

    db = _session()
    try:
        project = db.get(Project, project_id)
        project.assets_review_status = "approved"
        db.commit()
    finally:
        db.close()
    return {"characters": char_ids, "scenes": scene_ids, "props": prop_ids}


def _generate_shots(client: TestClient, project_id: str, image_wf: str, video_wf: str) -> None:
    from app.models import Shot

    db = _session()
    try:
        shot_ids = [
            s.id
            for s in db.query(Shot)
            .join(Scene, Shot.scene_id == Scene.id)
            .filter(Scene.project_id == project_id)
            .order_by(Shot.seq)
            .all()
        ]
    finally:
        db.close()
    assert shot_ids, "解析后应有镜头"
    for sid in shot_ids:
        _execute(
            _generate(
                client,
                f"/api/shots/{sid}/generate",
                {"target": "keyframe", "workflow_id": image_wf},
            )
        )
        _execute(
            _generate(
                client,
                f"/api/shots/{sid}/generate",
                {"target": "clip", "workflow_id": video_wf},
            )
        )


def test_library_import_and_three_episode_video_flow(env):
    client, _factory = env

    series = client.post(
        "/api/series", json={"name": "素材库三集", "genre": "校园", "style": "写实"}
    ).json()
    series_id = series["id"]

    image_wf = _workflow(client, "lib-image", "image", _IMAGE_WF)
    video_wf = _workflow(client, "lib-video", "video", _VIDEO_WF)

    # ---------- 第 1 集 ----------
    ep1 = _create_episode(client, series_id, 1)
    ep1_ctx = _submit_and_parse(
        client, series_id, ep1, "场景一：教室。林晓翻开书包，笔记本不见了。"
    )
    ids1 = _generate_all_assets(client, ep1_ctx["project_id"], image_wf)

    # 生成资产后自动进入公共资产（无需手动收录）
    r = client.get(f"/api/series/{series_id}/library", params={"asset_type": "character"})
    assert r.status_code == 200
    char_items = r.json()["items"]
    assert [i["name"] for i in char_items] == ["林晓"]
    assert char_items[0]["source_asset"] and char_items[0]["file_url"]
    library_ids = {"林晓": char_items[0]["id"]}
    for asset_type, name in (("scene", "教室"), ("prop", "笔记本")):
        r = client.get(f"/api/series/{series_id}/library", params={"asset_type": asset_type})
        assert r.status_code == 200, r.text
        rows = r.json()["items"]
        assert [i["name"] for i in rows] == [name]
        library_ids[name] = rows[0]["id"]

    # 出图并进入公共库后：对应系列实体视为已完成「资产出图 → 存入公共资产库」必须环节
    db = _session()
    try:
        from app.models import SeriesAsset

        for row in (
            db.query(SeriesAsset)
            .filter(SeriesAsset.series_id == series_id)
            .all()
        ):
            row.entity_status = "confirmed"
            row.approved_asset_version = 1
        db.commit()
    finally:
        db.close()

    # 手动收录接口仍保留：同名同类型会拒绝
    db = _session()
    try:
        char = db.get(Character, ids1["characters"][0])
        char_asset_id = char.portrait_asset_id
    finally:
        db.close()
    r = client.post(
        f"/api/series/{series_id}/library",
        json={"asset_id": char_asset_id, "name": "林晓"},
    )
    assert r.status_code == 409, r.text

    # 改名不影响已引入的集；改回后同名匹配继续生效
    r = client.patch(
        f"/api/series/{series_id}/library/{library_ids['笔记本']}", json={"name": "旧笔记本"}
    )
    assert r.status_code == 200, r.text
    assert r.json()["name"] == "旧笔记本"
    r = client.patch(
        f"/api/series/{series_id}/library/{library_ids['笔记本']}", json={"name": "笔记本"}
    )
    assert r.status_code == 200, r.text

    # 公共图文件服务 + 上传替换
    r = client.get(f"/api/series/{series_id}/library/{library_ids['林晓']}/file")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("image/")
    before = r.content
    replacement = _png_bytes((240, 60, 60), (90, 90))
    r = client.post(
        f"/api/series/{series_id}/library/{library_ids['林晓']}/replace",
        files={"file": ("new.png", replacement, "image/png")},
    )
    assert r.status_code == 200, r.text
    after = client.get(
        f"/api/series/{series_id}/library/{library_ids['林晓']}/file"
    ).content
    assert after != before
    assert after == replacement

    _generate_shots(client, ep1_ctx["project_id"], image_wf, video_wf)

    # ---------- 第 2 集：解析后自动同名引入，无需再手工生成资产 ----------
    ep2 = _create_episode(client, series_id, 2)
    ep2_ctx = _submit_and_parse(
        client, series_id, ep2, "场景一：教室。林晓在讲台下找到笔记本。"
    )

    db = _session()
    try:
        char2 = (
            db.query(Character).filter(Character.project_id == ep2_ctx["project_id"]).one()
        )
        scene2 = db.query(Scene).filter(Scene.project_id == ep2_ctx["project_id"]).one()
        prop2 = db.query(Prop).filter(Prop.project_id == ep2_ctx["project_id"]).one()
        assert char2.portrait_asset_id, "同名角色应自动引入公共素材"
        assert scene2.baseline_asset_id
        assert prop2.anchor_asset_id
        for entity_asset_id, item_id in (
            (char2.portrait_asset_id, library_ids["林晓"]),
            (scene2.baseline_asset_id, library_ids["教室"]),
            (prop2.anchor_asset_id, library_ids["笔记本"]),
        ):
            row = db.get(Asset, entity_asset_id)
            assert row.input_snapshot["source_series_library_asset_id"] == item_id
    finally:
        db.close()

    # 资产列表接口带出「来自公共库」标记，供前端卡片展示
    r = client.get(
        "/api/assets",
        params={"project_id": ep2_ctx["project_id"], "asset_type": "character"},
    )
    assert r.status_code == 200, r.text
    assert any(a.get("series_library_item_id") for a in r.json()["items"])

    # 手动重跑引入幂等：不新增资产行
    r = client.post(
        f"/api/series/{series_id}/library/import", json={"episode_id": ep2["id"]}
    )
    assert r.status_code == 200, r.text
    assert r.json()["imported"] == 0

    _generate_shots(client, ep2_ctx["project_id"], image_wf, video_wf)

    # ---------- 第 3 集 ----------
    ep3 = _create_episode(client, series_id, 3)
    ep3_ctx = _submit_and_parse(
        client, series_id, ep3, "场景一：教室。林晓把笔记本交给同桌。"
    )
    _generate_shots(client, ep3_ctx["project_id"], image_wf, video_wf)

    # 每集都有 clip 产物
    db = _session()
    try:
        for ctx in (ep1_ctx, ep2_ctx, ep3_ctx):
            clips = (
                db.query(Asset)
                .filter(Asset.project_id == ctx["project_id"], Asset.asset_type == "clip")
                .all()
            )
            assert clips, f"第 {ctx['project_id']} 集应有视频产物"
    finally:
        db.close()

    # 工作台摘要：公共素材计数来自新表
    summary = client.get(f"/api/series/{series_id}/workspace-summary").json()
    assert summary["library_asset_total"] == 3
    assert len(summary["episodes"]) == 3
    assert all(e["project_parse_status"] == "confirmed" for e in summary["episodes"])

    # ---------- 删除公共素材：不影响已引入的集 ----------
    r = client.delete(f"/api/series/{series_id}/library/{library_ids['林晓']}")
    assert r.status_code == 200, r.text
    db = _session()
    try:
        char2 = (
            db.query(Character).filter(Character.project_id == ep2_ctx["project_id"]).one()
        )
        assert char2.portrait_asset_id
        assert db.get(Asset, char2.portrait_asset_id) is not None
    finally:
        db.close()


def test_series_library_character_voice_inheritance(env):
    """公共库角色音色：快照、设置/清除、同步到单集角色、新集继承、自动匹配跳过。"""
    from app.models import VoiceLibrary, VoiceProfile, ids as model_ids

    client, _factory = env
    series = client.post(
        "/api/series", json={"name": "音色继承系列", "genre": "校园", "style": "写实"}
    ).json()
    series_id = series["id"]
    image_wf = _workflow(client, "voice-image", "image", _IMAGE_WF)

    ep1 = _create_episode(client, series_id, 1)
    ep1_ctx = _submit_and_parse(
        client, series_id, ep1, "场景一：教室。林晓翻开书包。"
    )

    db = _session()
    try:
        char1 = (
            db.query(Character).filter(Character.project_id == ep1_ctx["project_id"]).one()
        )
        male_voice = VoiceLibrary(
            id=model_ids.voice_library_id(),
            voice_code="test_male_a",
            name="测试男声",
            speaker_id="speaker_male_a",
            gender_presentation="male",
            description="低沉",
            enabled=True,
            sort_order=1,
        )
        female_voice = VoiceLibrary(
            id=model_ids.voice_library_id(),
            voice_code="test_female_a",
            name="测试女声",
            speaker_id="speaker_female_a",
            gender_presentation="female",
            description="清亮",
            enabled=True,
            sort_order=2,
        )
        db.add_all([male_voice, female_voice])
        db.add(
            VoiceProfile(
                project_id=ep1_ctx["project_id"],
                character_id=char1.id,
                voice_id=male_voice.speaker_id,
                voice_name=male_voice.name,
                voice_library_id=male_voice.id,
                approved=True,
                is_default=True,
                source="manual",
            )
        )
        db.commit()
        char1_id = char1.id
        male_id, female_id = male_voice.id, female_voice.id
        female_payload = {
            "mode": "preset",
            "voice_library_id": female_id,
            "voice_id": "speaker_female_a",
            "voice_name": "测试女声",
        }
    finally:
        db.close()

    # 生成资产并自动同步公共库：已确认音色应被快照到公共角色条目
    _generate_all_assets(client, ep1_ctx["project_id"], image_wf)
    char_items = client.get(
        f"/api/series/{series_id}/library", params={"asset_type": "character"}
    ).json()["items"]
    assert char_items[0]["voice"]["mode"] == "preset"
    assert char_items[0]["voice"]["voice_library_id"] == male_id
    assert char_items[0]["voice"]["voice_id"] == "speaker_male_a"
    assert char_items[0]["voice"]["voice_name"] == "测试男声"
    char_item_id = char_items[0]["id"]

    scene_items = client.get(
        f"/api/series/{series_id}/library", params={"asset_type": "scene"}
    ).json()["items"]
    r = client.patch(
        f"/api/series/{series_id}/library/{scene_items[0]['id']}/voice",
        json={"voice_library_id": female_id},
    )
    assert r.status_code == 400, r.text

    # 设置 → 替换 → 清除 → 再设置
    r = client.patch(
        f"/api/series/{series_id}/library/{char_item_id}/voice",
        json={"voice_library_id": female_id},
    )
    assert r.status_code == 200, r.text
    voice = r.json()["voice"]
    assert {k: voice[k] for k in female_payload} == female_payload
    r = client.patch(
        f"/api/series/{series_id}/library/{char_item_id}/voice",
        json={"voice_library_id": "not-exist"},
    )
    assert r.status_code == 404, r.text
    r = client.patch(
        f"/api/series/{series_id}/library/{char_item_id}/voice",
        json={"voice_library_id": None},
    )
    assert r.status_code == 200, r.text
    assert r.json()["voice"] is None
    r = client.patch(
        f"/api/series/{series_id}/library/{char_item_id}/voice",
        json={"voice_library_id": female_id},
    )
    assert r.status_code == 200, r.text
    voice = r.json()["voice"]
    assert {k: voice[k] for k in female_payload} == female_payload

    # 已引入的单集同名角色会同步公共库音色（覆盖为已确认默认音色）
    r = client.post(
        f"/api/series/{series_id}/library/import", json={"episode_id": ep1["id"]}
    )
    assert r.status_code == 200, r.text
    assert r.json()["voice_inherited"] == 0
    db = _session()
    try:
        vp1 = (
            db.query(VoiceProfile)
            .filter(
                VoiceProfile.project_id == ep1_ctx["project_id"],
                VoiceProfile.character_id == char1_id,
            )
            .one()
        )
        assert vp1.source == "inherited"
        assert vp1.voice_library_id == female_id
        assert vp1.voice_id == "speaker_female_a"
        assert vp1.voice_name == "测试女声"
        assert vp1.approved is True and vp1.is_default is True
    finally:
        db.close()

    # 新集解析确认时继承公共库角色音色为已确认默认音色
    db = _session()
    try:
        from app.models import SeriesAsset

        for row in (
            db.query(SeriesAsset).filter(SeriesAsset.series_id == series_id).all()
        ):
            row.entity_status = "confirmed"
            row.approved_asset_version = 1
        db.commit()
    finally:
        db.close()

    ep2 = _create_episode(client, series_id, 2)
    ep2_ctx = _submit_and_parse(
        client, series_id, ep2, "场景一：教室。林晓找到笔记本。"
    )
    db = _session()
    try:
        char2 = (
            db.query(Character).filter(Character.project_id == ep2_ctx["project_id"]).one()
        )
        vp2 = (
            db.query(VoiceProfile)
            .filter(
                VoiceProfile.project_id == ep2_ctx["project_id"],
                VoiceProfile.character_id == char2.id,
            )
            .one()
        )
        assert vp2.source == "inherited"
        assert vp2.approved is True and vp2.is_default is True
        assert vp2.voice_library_id == female_id
        assert vp2.voice_id == "speaker_female_a"
        assert vp2.voice_name == "测试女声"
        char2_id = char2.id

        # 自动匹配不再覆盖继承音色
        from app.services.voice_matching import run_match

        res = run_match(db, ep2_ctx["project_id"], [char2.id])
        assert res["matched"] == []
        assert any("继承" in s["reason"] for s in res["skipped"])
    finally:
        db.close()

    # 已有 VoiceProfile 时引入只填空不覆盖
    db = _session()
    try:
        vp2 = (
            db.query(VoiceProfile)
            .filter(
                VoiceProfile.project_id == ep2_ctx["project_id"],
                VoiceProfile.character_id == char2_id,
            )
            .one()
        )
        vp2.source = "manual"
        vp2.voice_library_id = None
        vp2.voice_id = "custom_speaker"
        vp2.voice_name = "自己选的音色"
        char2 = db.get(Character, char2_id)
        char2.portrait_asset_id = None
        db.commit()
    finally:
        db.close()

    r = client.post(
        f"/api/series/{series_id}/library/import", json={"episode_id": ep2["id"]}
    )
    assert r.status_code == 200, r.text
    assert r.json()["voice_inherited"] == 0
    db = _session()
    try:
        vp2 = (
            db.query(VoiceProfile)
            .filter(
                VoiceProfile.project_id == ep2_ctx["project_id"],
                VoiceProfile.character_id == char2_id,
            )
            .one()
        )
        assert vp2.source == "manual"
        assert vp2.voice_name == "自己选的音色"
        char2 = db.get(Character, char2_id)
        # 公共库图片仍会回填已清空的图片指针，但音色不被覆盖
        assert char2.portrait_asset_id
    finally:
        db.close()


def test_series_library_auto_match_voices(env, monkeypatch):
    """公共库角色一键自动生成音色：LLM 生成方案 → 入队生成试听 → 服务端落库。"""
    from pathlib import Path

    from app.integrations.llm import LLMError
    from app.models import Job, SeriesLibraryAsset
    from app.services.series import library_voice_design as voice_design_mod

    client, _factory = env
    design_calls: list[dict] = []
    design_prompt = "年轻女声，清澈明亮，带一点书卷气；语速偏快，情绪表达真诚细腻，适合校园题材。"
    voice_name = "林晓·清澈少女音"
    audition_text = "你看见我的笔记本了吗？我找了它整整一节课。"

    class _FakeDesignLLM:
        def __init__(self, *args, **kwargs):
            self.model = "mock-llm"

        def chat_json(self, system_prompt, prompt, **kwargs):
            payload = json.loads(prompt)
            design_calls.append(payload)
            return {
                "characters": [
                    {
                        "item_id": c["item_id"],
                        "design_prompt": design_prompt,
                        "voice_name": voice_name,
                        "audition_text": audition_text,
                    }
                    for c in payload["characters"]
                ]
            }

    series = client.post(
        "/api/series", json={"name": "公共库自动生成音色系列", "genre": "校园", "style": "写实"}
    ).json()
    series_id = series["id"]
    image_wf = _workflow(client, "voice-design-image", "image", _IMAGE_WF)

    ep1 = _create_episode(client, series_id, 1)
    ctx = _submit_and_parse(client, series_id, ep1, "场景一：教室。林晓翻开书包。")
    _generate_all_assets(client, ctx["project_id"], image_wf)

    items = client.get(
        f"/api/series/{series_id}/library", params={"asset_type": "character"}
    ).json()["items"]
    assert len(items) == 1 and items[0]["voice"] is None
    item_id = items[0]["id"]

    def _audio_job_count() -> int:
        db = _session()
        try:
            return db.query(Job).filter(Job.job_type == "generate_audio").count()
        finally:
            db.close()

    # 缺少提示词生成音色工作流：整次 422，不调用 LLM、不落半成品
    monkeypatch.setattr(voice_design_mod, "LLMClient", _FakeDesignLLM)
    r = client.post(f"/api/series/{series_id}/library/voices/match", json={})
    assert r.status_code == 422, r.text
    assert r.json()["detail"]["code"] == "voice_design_workflow_missing"
    assert design_calls == []
    assert _audio_job_count() == 0

    design_wf = _workflow(client, "voice-design", "tts", _DESIGN_WF)

    class _UnconfiguredLLM:
        def __init__(self, *args, **kwargs):
            pass

        def chat_json(self, system_prompt, prompt, **kwargs):
            raise LLMError("llm_unconfigured", "未配置语言模型")

    monkeypatch.setattr(voice_design_mod, "LLMClient", _UnconfiguredLLM)
    r = client.post(f"/api/series/{series_id}/library/voices/match", json={})
    assert r.status_code == 422, r.text
    assert r.json()["detail"]["code"] == "voice_design_llm_failed"
    assert "未配置" in r.json()["detail"]["message"]
    assert _audio_job_count() == 0
    voice = client.get(
        f"/api/series/{series_id}/library", params={"asset_type": "character"}
    ).json()["items"][0]["voice"]
    assert voice is None

    class _IncompleteLLM:
        def __init__(self, *args, **kwargs):
            pass

        def chat_json(self, system_prompt, prompt, **kwargs):
            payload = json.loads(prompt)
            return {
                "characters": [
                    {
                        "item_id": c["item_id"],
                        "design_prompt": design_prompt,
                        "voice_name": voice_name,
                        "audition_text": "",
                    }
                    for c in payload["characters"]
                ]
            }

    monkeypatch.setattr(voice_design_mod, "LLMClient", _IncompleteLLM)
    r = client.post(f"/api/series/{series_id}/library/voices/match", json={})
    assert r.status_code == 422, r.text
    assert r.json()["detail"]["code"] == "voice_design_llm_failed"
    assert _audio_job_count() == 0
    voice = client.get(
        f"/api/series/{series_id}/library", params={"asset_type": "character"}
    ).json()["items"][0]["voice"]
    assert voice is None

    # 成功：保存提示词音色快照并入队试听音频任务
    design_calls.clear()
    monkeypatch.setattr(voice_design_mod, "LLMClient", _FakeDesignLLM)
    r = client.post(f"/api/series/{series_id}/library/voices/match", json={})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["total"] == 1
    assert body["skipped"] == []
    batch_id = body["batch_id"]
    assert batch_id.startswith("vmb_")
    matched = body["matched"][0]
    job_id = body["jobs"][item_id]
    assert matched["item_id"] == item_id
    assert matched["name"] == "林晓"
    assert matched["voice_mode"] == "design"
    assert matched["voice_id"].startswith("design_")
    assert matched["voice_name"] == voice_name
    assert matched["language"] == "Chinese"
    assert matched["design_prompt"] == design_prompt
    assert matched["seed"] == 42
    assert matched["audition_text"] == audition_text
    assert matched["job_id"] == job_id

    assert len(design_calls) == 1
    call = design_calls[0]
    assert call["series"] == {
        "name": "公共库自动生成音色系列",
        "genre": "校园",
        "visual_style": "写实",
        "language": "Chinese",
    }
    assert call["characters"][0]["name"] == "林晓"

    db = _session()
    try:
        job = db.get(Job, job_id)
        assert job is not None
        assert job.job_type == "generate_audio"
        assert job.status == "queued"
        assert job.workflow_id == design_wf
        assert job.project_id == ctx["project_id"]
        assert job.params == {
            "tts_text": audition_text,
            "tts_design_prompt": design_prompt,
            "tts_lang": "Chinese",
            "seed": 42,
        }
        snapshot = job.input_snapshot
        assert snapshot["library_voice_audition"] is True
        assert snapshot["series_id"] == series_id
        assert snapshot["library_item_id"] == item_id
        assert snapshot["voice_design_prompt"] == design_prompt
        assert snapshot["voice_language"] == "Chinese"
        assert snapshot["voice_seed"] == 42
        assert snapshot["audition_text"] == audition_text
        assert snapshot["voice_match_batch_id"] == batch_id
        assert snapshot["voice_match_batch_total"] == 1
        item = db.get(SeriesLibraryAsset, item_id)
        assert item.voice_mode == "design"
        assert item.voice_design_prompt == design_prompt
        assert item.voice_audition_text == audition_text
        assert item.voice_audition_path is None
    finally:
        db.close()

    payload = client.get(
        f"/api/series/{series_id}/library", params={"asset_type": "character"}
    ).json()
    items = payload["items"]
    voice = items[0]["voice"]
    assert voice["mode"] == "design"
    assert voice["voice_name"] == voice_name
    assert voice["language"] == "Chinese"
    assert voice["design_prompt"] == design_prompt
    assert voice["seed"] == 42
    assert voice["audition_text"] == audition_text
    assert voice["audition_audio_url"] is None
    assert items[0]["voice_generation"]["status"] == "queued"
    assert items[0]["voice_generation"]["job_id"] == job_id
    assert items[0]["voice_generation"]["batch_id"] == batch_id
    assert payload["voice_match_batch"] == {
        "batch_id": batch_id,
        "total": 1,
        "done": 0,
        "succeeded": 0,
        "failed": 0,
        "running": 0,
        "queued": 1,
        "active": True,
    }

    # 任务开始执行后展示「处理中」；整批状态同步为 running
    db = _session()
    try:
        job = db.get(Job, job_id)
        job.status = "running"
        db.commit()
    finally:
        db.close()
    payload = client.get(
        f"/api/series/{series_id}/library", params={"asset_type": "character"}
    ).json()
    assert payload["items"][0]["voice_generation"]["status"] == "running"
    assert payload["voice_match_batch"]["running"] == 1
    assert payload["voice_match_batch"]["queued"] == 0
    assert payload["voice_match_batch"]["active"] is True
    db = _session()
    try:
        job = db.get(Job, job_id)
        job.status = "queued"
        db.commit()
    finally:
        db.close()

    # 试听任务执行成功：服务端自动把音频副本持久化到公共库角色
    _execute(job_id)
    payload = client.get(
        f"/api/series/{series_id}/library", params={"asset_type": "character"}
    ).json()
    items = payload["items"]
    assert items[0]["voice_generation"]["status"] == "succeeded"
    assert payload["voice_match_batch"]["active"] is False
    assert payload["voice_match_batch"]["done"] == 1
    assert payload["voice_match_batch"]["succeeded"] == 1
    assert payload["voice_match_batch"]["failed"] == 0
    voice = items[0]["voice"]
    assert voice["audition_text"] == audition_text
    audition_url = voice["audition_audio_url"]
    assert audition_url.startswith(
        f"/api/series/{series_id}/library/{item_id}/voice/audition?v="
    )
    r_audio = client.get(audition_url)
    assert r_audio.status_code == 200, r_audio.text
    assert r_audio.content[:4] == b"RIFF"
    assert "immutable" in r_audio.headers.get("cache-control", "")

    db = _session()
    try:
        item = db.get(SeriesLibraryAsset, item_id)
        stored = Path(item.voice_audition_path)
        assert stored.is_file()
        assert item.voice_audition_text == audition_text
    finally:
        db.close()

    # 弹窗内选择「试听当前音色」：表单与已保存快照一致时，成功后自动覆盖保存试听
    preview_text = "我把笔记本落在教室里了，你能陪我回去找找吗？"
    r = client.post(
        f"/api/series/{series_id}/library/{item_id}/voice/preview",
        json={
            "mode": "design",
            "text": preview_text,
            "language": "Chinese",
            "design_prompt": design_prompt,
            "seed": 42,
        },
    )
    assert r.status_code == 200, r.text
    preview_job_id = r.json()["job_id"]
    db = _session()
    try:
        preview_job = db.get(Job, preview_job_id)
        assert preview_job.input_snapshot["library_voice_audition"] is True
        assert preview_job.input_snapshot["voice_design_prompt"] == design_prompt
        assert preview_job.input_snapshot["voice_language"] == "Chinese"
        assert preview_job.input_snapshot["voice_seed"] == 42
        assert preview_job.input_snapshot["audition_text"] == preview_text
    finally:
        db.close()
    _execute(preview_job_id)
    items = client.get(
        f"/api/series/{series_id}/library", params={"asset_type": "character"}
    ).json()["items"]
    voice = items[0]["voice"]
    assert voice["audition_text"] == preview_text
    assert voice["audition_audio_url"].startswith(
        f"/api/series/{series_id}/library/{item_id}/voice/audition?v="
    )

    # 改了表单再试听：只临时生成试听，不覆盖已保存方案与音频
    r = client.post(
        f"/api/series/{series_id}/library/{item_id}/voice/preview",
        json={
            "mode": "design",
            "text": "临时试听台词",
            "language": "English",
            "design_prompt": "更温柔的旁白",
            "seed": 11,
        },
    )
    assert r.status_code == 200, r.text
    db = _session()
    try:
        temp_job = db.get(Job, r.json()["job_id"])
        assert "library_voice_audition" not in (temp_job.input_snapshot or {})
        item = db.get(SeriesLibraryAsset, item_id)
        assert item.voice_design_prompt == design_prompt
        assert item.voice_audition_text == preview_text
    finally:
        db.close()

    # 再次请求：已设置提示词音色的角色跳过，不覆盖
    r = client.post(f"/api/series/{series_id}/library/voices/match", json={})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["total"] == 0
    assert body["jobs"] == {}
    assert body["skipped"] == [
        {"item_id": item_id, "name": "林晓", "reason": "已设置音色（提示词生成）"}
    ]

    # 清除音色：试听音频一并清理，接口返回 404
    r = client.patch(
        f"/api/series/{series_id}/library/{item_id}/voice",
        json={"voice_library_id": None},
    )
    assert r.status_code == 200, r.text
    assert r.json()["voice"] is None
    assert not stored.exists()
    r_audio = client.get(audition_url.split("?")[0])
    assert r_audio.status_code == 404, r_audio.text
    assert r_audio.json()["detail"]["code"] == "voice_audition_not_found"

    # 语言跟随系列 language：en → English 透传 LLM 与任务参数
    r = client.patch(f"/api/series/{series_id}", json={"language": "en"})
    assert r.status_code == 200, r.text
    r = client.post(f"/api/series/{series_id}/library/voices/match", json={})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["total"] == 1
    assert body["matched"][0]["language"] == "English"
    assert design_calls[-1]["series"]["language"] == "English"
    db = _session()
    try:
        job2 = db.get(Job, body["jobs"][item_id])
        assert job2.params["tts_lang"] == "English"
        assert job2.input_snapshot["voice_language"] == "English"
        assert job2.input_snapshot["voice_match_batch_total"] == 1
    finally:
        db.close()
    payload = client.get(
        f"/api/series/{series_id}/library", params={"asset_type": "character"}
    ).json()
    assert payload["items"][0]["voice_generation"]["status"] == "queued"
    assert payload["voice_match_batch"]["batch_id"] == body["batch_id"]
    assert payload["voice_match_batch"]["active"] is True

    # 试听任务失败时状态变为「生成失败」并带错误摘要，批次结束
    db = _session()
    try:
        job2 = db.get(Job, body["jobs"][item_id])
        job2.status = "failed"
        job2.error_msg = "ComfyUI 执行失败：节点校验未通过"
        db.commit()
    finally:
        db.close()
    payload = client.get(
        f"/api/series/{series_id}/library", params={"asset_type": "character"}
    ).json()
    generation = payload["items"][0]["voice_generation"]
    assert generation["status"] == "failed"
    assert "节点校验未通过" in generation["error"]
    assert payload["voice_match_batch"]["active"] is False
    assert payload["voice_match_batch"]["failed"] == 1
    assert payload["voice_match_batch"]["done"] == 1


def test_series_script_normalize_endpoint(env, monkeypatch):
    """连续集保存前的校验优化接口：只读返回优化稿，不落库。"""
    client, _factory = env
    series = client.post("/api/series", json={"name": "校验优化系列", "genre": "悬疑"}).json()

    import app.services.script_writing as writing

    def _fake_normalize(source_text: str, config: dict) -> dict:
        return {
            "normalized_text": "场景一 教室 日 内\n" + source_text,
            "level": 1,
            "changes": [{"category": "format", "summary": "补充场次标题", "evidence": "场景一", "ai_generated": True}],
            "questions": [],
            "checks": {
                "characters_preserved": True,
                "dialogue_preserved": True,
                "missing_characters": [],
                "missing_dialogues": [],
                "blocked": False,
            },
            "original_chars": len(source_text),
            "normalized_chars": len(source_text) + 10,
        }

    monkeypatch.setattr(writing, "normalize_script", _fake_normalize)
    r = client.post(
        f"/api/series/{series['id']}/script-normalize",
        json={"source_text": "林晓推开教室门。"},
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["normalized_text"].startswith("场景一")
    assert body["changes"][0]["category"] == "format"
    assert body["checks"]["blocked"] is False


def test_promote_rejects_asset_from_other_series(env):
    client, _factory = env
    s1 = client.post("/api/series", json={"name": "系列甲"}).json()
    s2 = client.post("/api/series", json={"name": "系列乙"}).json()
    ep = _create_episode(client, s1["id"], 1)
    ctx = _submit_and_parse(client, s1["id"], ep, "场景一：教室。林晓推门。")

    db = _session()
    try:
        db.query(Character).filter(Character.project_id == ctx["project_id"]).one()
        asset = (
            db.query(Asset)
            .filter(Asset.project_id == ctx["project_id"], Asset.asset_type == "character")
            .first()
        )
        if asset is None:
            # 解析本身不产出图片：构造一条本集资产用于校验跨系列归属
            from app.models import ids

            asset = Asset(
                id=ids.asset_id(),
                project_id=ctx["project_id"],
                asset_type="character",
                name="林晓",
                version=1,
                file_path="data/media/fake.png",
                validity="current",
                updated_at=__import__("datetime").datetime.now(),
            )
            db.add(asset)
            db.commit()
        asset_id = asset.id
    finally:
        db.close()

    r = client.post(f"/api/series/{s2['id']}/library", json={"asset_id": asset_id, "name": "林晓"})
    assert r.status_code == 400, r.text
