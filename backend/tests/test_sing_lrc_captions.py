from pathlib import Path

import pytest
from fastapi import HTTPException
from sqlalchemy.orm import sessionmaker

from app.core.config import Settings
from app.core.database import make_engine
from app.core.machine import get_machine_id
from app.models import ids
from app.models.base import Base
from app.models.mv import MvTask
from app.mv import executor, service, singing


def test_parse_lrc_supports_fraction_offset_multiple_timestamps_and_metadata():
    captions = singing.parse_lrc_captions(
        "[ti:歌名]\n[offset:100]\n[00:01.20][00:04.50]同一行\n[00:07.890]下一句",
        10_000,
    )
    assert [(item["text"], item["start_ms"], item["end_ms"]) for item in captions] == [
        ("同一行", 1300, 4600),
        ("同一行", 4600, 7990),
        ("下一句", 7990, 10000),
    ]
    assert all(item["source"] == "lrc" for item in captions)


def test_parse_lrc_rejects_plain_lyrics_and_out_of_range_only_timestamps():
    assert singing.parse_lrc_captions("普通歌词\n没有时间戳", 10_000) == []
    assert singing.parse_lrc_captions("[00:11.00]超出时长", 10_000) == []


def test_singing_lrc_takes_precedence_over_estimated_segment_captions():
    captions = singing.parse_lrc_captions("[00:01.00]准确时间", 10_000)
    assert captions == [{
        "text": "准确时间", "start_ms": 1000, "end_ms": 10000,
        "source": "lrc", "enabled": True,
    }]
    estimated = executor._singing_captions([
        (1, "succeeded", "v.mp4", 0, 10000, "估算歌词")
    ])
    assert estimated[0]["start_ms"] == 0


def test_burn_singing_lrc_preserves_existing_output_and_updates_task(monkeypatch, tmp_path):
    engine = make_engine(f"sqlite:///{tmp_path / 'mv.db'}")
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    monkeypatch.setattr(service, "get_settings", lambda: Settings(
        data_dir=tmp_path, media_dir=tmp_path / "media", mv_tool_enabled=True,
    ))
    db = factory()
    task_id = ids.mv_task_id()
    source = tmp_path / "media" / "mv" / task_id / "mv.mp4"
    source.parent.mkdir(parents=True)
    source.write_bytes(b"original-video-and-audio")
    task = MvTask(
        id=task_id, machine_id=get_machine_id(), audio_source="upload",
        audio_path=(source.parent / "audio.mp3").as_posix(), audio_hash="hash",
        audio_duration_ms=10_000, audio_size_bytes=100, theme="唱歌视频",
        lyrics="", reference_paths="[]", reference_hash="", fingerprint="fp",
        status="succeeded", task_type="sing", aspect_ratio="9:16",
        output_path=source.as_posix(), output_duration_ms=10_000,
    )
    db.add(task)
    db.commit()
    captured = {}

    def fake_burn(video, out, captions, **kwargs):
        captured["captions"] = captions
        captured["kwargs"] = kwargs
        assert Path(video).read_bytes() == b"original-video-and-audio"
        out.write_bytes(b"captioned-video-original-audio")

    monkeypatch.setattr("app.mv.caption_render.burn_captions", fake_burn)
    try:
        service.burn_singing_lrc(db, task_id, "[00:01.00]一句歌词")
        assert source.read_bytes() == b"captioned-video-original-audio"
        assert captured["captions"][0]["start_ms"] == 1000
        assert task.lyrics == "[00:01.00]一句歌词"
        with pytest.raises(HTTPException) as exc:
            service.burn_singing_lrc(db, task_id, "没有时间戳的歌词")
        assert exc.value.status_code == 422
        assert exc.value.detail["code"] == "singing_lrc_invalid"
    finally:
        db.close()
