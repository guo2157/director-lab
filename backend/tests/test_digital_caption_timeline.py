"""口播字幕切分与音频停顿对齐回归测试。"""
from __future__ import annotations

import itertools
from datetime import UTC, datetime

import pytest
from sqlalchemy.orm import sessionmaker

from app.core.database import make_engine
from app.models import Base
from app.models.mv import MvTask
from app.mv import caption_timeline, digital_render_service, storyboard_store


def test_split_caption_units_splits_long_sentences_by_punctuation():
    script = (
        "你知道吗？水其实是一种很神奇的物质！"
        "它集成了六大创作功能：短剧创作、音乐创作、音色库、MV 视频、数字人口播和唱歌创作。"
    )
    units = caption_timeline.split_caption_units(script, max_chars=12)
    assert units[:2] == ["你知道吗", "水其实是一种很神奇的物质"]
    assert all(sum(1 for char in unit if not char.isspace()) <= 12 for unit in units)
    assert any("短剧创作" in unit for unit in units)
    # 不能把整段文案塞进同一条字幕
    assert len(units) >= 5


def test_split_caption_units_keeps_english_word():
    units = caption_timeline.split_caption_units(
        "今天给大家介绍一款 AI 视频创作工具——Director-Lab。", max_chars=16
    )
    assert all(sum(1 for char in unit if not char.isspace()) <= 18 for unit in units)
    assert "Director-Lab" in units


def test_align_units_to_chunks_lands_on_speech_boundaries():
    units = ["你知道吗", "水其实是一种很神奇的物质"]
    chunks = [
        {"start_ms": 80, "end_ms": 680},
        {"start_ms": 1300, "end_ms": 1840},
        {"start_ms": 2020, "end_ms": 4080},
    ]
    captions = caption_timeline.align_units_to_chunks(units, chunks, 5000)
    assert captions is not None
    assert len(captions) == 2
    assert captions[0]["start_ms"] == 80
    assert captions[0]["end_ms"] == 800  # 语音 680ms + 120ms 尾巴
    assert captions[1]["start_ms"] == 1300
    assert captions[1]["end_ms"] == 4200
    assert all(caption["source"] == "tts" for caption in captions)


def test_map_units_on_active_timeline_skips_pauses():
    units = ["第一句", "第二句"]
    chunks = [{"start_ms": 1000, "end_ms": 2000}]
    # 片段数少于字幕数时退回有效发声时间轴内部切分，跳过前导静音
    assert caption_timeline.align_units_to_chunks(units, chunks, 4000) is None
    captions = caption_timeline.map_units_on_active_timeline(units, chunks, 4000)
    assert captions is not None
    assert captions[0]["start_ms"] == 1000
    assert 1000 < captions[0]["end_ms"] < 2000
    assert captions[1]["start_ms"] == captions[0]["end_ms"]
    assert captions[1]["end_ms"] == 2120


def test_build_aligned_captions_falls_back_without_audio():
    captions = caption_timeline.build_aligned_captions(
        "你知道吗？水其实是一种很神奇的物质！", 6000, None, max_chars=16
    )
    assert [caption["text"] for caption in captions] == ["你知道吗", "水其实是一种很神奇的物质"]
    assert captions[0]["source"] == "estimated"
    assert captions[0]["start_ms"] == 0
    assert captions[0]["end_ms"] < captions[-1]["end_ms"] == 6000


@pytest.fixture()
def env(tmp_path):
    engine = make_engine(f"sqlite:///{tmp_path / 'cap.db'}")
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    db = factory()
    task = MvTask(
        id="task_cap",
        machine_id="test-machine",
        task_type="digital",
        status="succeeded",
        aspect_ratio="9:16",
        fingerprint="f" * 64,
        audio_duration_ms=12_000,
        audio_path=str(tmp_path / "missing.wav"),
        audio_hash="h" * 64,
        lyrics="你知道吗？水其实是一种很神奇的物质！普通水在零摄氏度左右会结冰。",
        created_at=datetime.now(UTC).replace(tzinfo=None),
    )
    db.add(task)
    db.commit()
    yield db, task, tmp_path
    db.close()


def _single_shot(caption_text: str) -> list[dict]:
    return [
        {
            "shot_type": "presenter",
            "start_ms": 0,
            "end_ms": 12_000,
            "script_text": caption_text,
            "visual_brief": "主播",
            "caption_text": caption_text,
        }
    ]


def test_save_plan_default_captions_are_short_phrases(env):
    db, task, _tmp_path = env
    plan = storyboard_store.save_plan(db, task, _single_shot("整段字幕"))
    texts = [caption["text"] for caption in plan["captions"]]
    assert texts == ["你知道吗", "水其实是一种很神奇的物质", "普通水在零摄氏度左右会结冰"]
    assert all(len(text) <= 16 for text in texts)
    for previous, current in itertools.pairwise(plan["captions"]):
        assert previous["end_ms"] <= current["start_ms"]
    # 不再是整段字幕铺满整个镜头
    assert plan["captions"][0]["end_ms"] < 12_000


def test_save_plan_captions_strictly_follow_spoken_script(env):
    """分镜模型改写/整段合并 caption_text 时，字幕仍必须逐字来自口播原文。"""
    db, task, _tmp_path = env
    plan = storyboard_store.save_plan(db, task, _single_shot("模型改写的整段文案，和口播对不上"))
    captions = plan["captions"]
    assert [caption["text"] for caption in captions] == [
        "你知道吗",
        "水其实是一种很神奇的物质",
        "普通水在零摄氏度左右会结冰",
    ]
    assert "模型改写" not in "".join(caption["text"] for caption in captions)
    # 每条字幕都短于镜头、互不重叠，逐句对应口播
    assert all(caption["end_ms"] - caption["start_ms"] < 12_000 for caption in captions)
    for previous, current in itertools.pairwise(captions):
        assert previous["end_ms"] <= current["start_ms"]


def test_refresh_legacy_shot_captions_before_render(env):
    db, task, tmp_path = env
    legacy_shot = _single_shot("整段字幕")
    storyboard_store.save_plan(
        db,
        task,
        legacy_shot,
        [{"text": "整段字幕", "start_ms": 0, "end_ms": 12_000, "source": "tts"}],
    )
    plan = storyboard_store.get_plan(db, task.id)
    assert digital_render_service._looks_like_legacy_shot_captions(plan["captions"], plan["shots"])

    refreshed = digital_render_service._refresh_legacy_captions(
        db, task, plan, tmp_path / "missing.wav", 12_000
    )
    assert [caption["text"] for caption in refreshed["captions"]] == [
        "你知道吗",
        "水其实是一种很神奇的物质",
        "普通水在零摄氏度左右会结冰",
    ]
    # 落库后再次读取与返回一致
    assert len(storyboard_store.get_plan(db, task.id)["captions"]) == 3


def test_refresh_legacy_skips_manual_edited_captions(env):
    db, task, tmp_path = env
    storyboard_store.save_plan(
        db,
        task,
        _single_shot("整段字幕"),
        [{"text": "手工改过的字幕", "start_ms": 0, "end_ms": 12_000, "source": "manual"}],
    )
    plan = storyboard_store.get_plan(db, task.id)
    assert not digital_render_service._looks_like_legacy_shot_captions(
        plan["captions"], plan["shots"]
    )
    refreshed = digital_render_service._refresh_legacy_captions(
        db, task, plan, tmp_path / "missing.wav", 12_000
    )
    assert [caption["text"] for caption in refreshed["captions"]] == ["手工改过的字幕"]


def test_detect_speech_chunks_missing_file_returns_empty(tmp_path):
    assert caption_timeline.detect_speech_chunks(tmp_path / "nope.wav") == []


def test_align_endpoint_rebuilds_caption_track_from_script(tmp_path, monkeypatch):
    """POST /captions/align 只重建字幕轨，不生成分镜镜头，字幕逐字来自口播原文。"""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from app.core.database import get_db
    from app.mv import api as mv_api

    monkeypatch.setattr("app.mv.service.get_machine_id", lambda: "test-machine")
    engine = make_engine(f"sqlite:///{tmp_path / 'align.db'}")
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)

    def _override():
        session = factory()
        try:
            yield session
        finally:
            session.close()

    db = factory()
    db.add(
        MvTask(
            id="task_align",
            machine_id="test-machine",
            task_type="digital",
            status="succeeded",
            aspect_ratio="9:16",
            fingerprint="a" * 64,
            audio_duration_ms=6000,
            audio_path="missing.wav",
            audio_hash="h" * 64,
            lyrics="你知道吗？水其实是一种很神奇的物质！",
            created_at=datetime.now(UTC).replace(tzinfo=None),
        )
    )
    db.commit()
    db.close()

    app = FastAPI()
    app.include_router(mv_api.router)
    app.dependency_overrides[get_db] = _override
    client = TestClient(app)
    resp = client.post("/api/mv/tasks/task_align/captions/align")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["shots"] == []
    assert [cap["text"] for cap in body["captions"]] == ["你知道吗", "水其实是一种很神奇的物质"]
    assert all(cap["source"] == "estimated" for cap in body["captions"])
