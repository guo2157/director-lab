"""Phase 3 基础：语义分镜与字幕的确定性校验（纯函数，不依赖 DB/模型）。"""
from __future__ import annotations

from itertools import pairwise

import pytest
from fastapi import HTTPException

from app.mv import storyboard


def test_split_script_sentences_handles_chinese_and_multiline():
    text = "今天我们来认识原子的基本结构。原子由原子核和核外电子组成！\n它很小吗？是的。"
    assert storyboard.split_script_sentences(text) == [
        "今天我们来认识原子的基本结构",
        "原子由原子核和核外电子组成",
        "它很小吗",
        "是的",
    ]
    assert storyboard.split_script_sentences("   ") == []


def test_estimate_sentence_timings_is_marked_estimated_and_contiguous():
    sentences = ["第一句话", "第二句话稍微长一点"]
    rows = storyboard.estimate_sentence_timings(sentences, 10_000)
    assert rows[0]["start_ms"] == 0
    assert rows[-1]["end_ms"] == 10_000
    assert all(row["source"] == "estimated" for row in rows)
    assert all(a["end_ms"] == b["start_ms"] for a, b in pairwise(rows))
    assert storyboard.estimate_sentence_timings([], 1000) == []
    assert storyboard.estimate_sentence_timings(sentences, 0) == []


def _shot(**overrides):
    base = {
        "shot_type": "presenter",
        "start_ms": 0,
        "end_ms": 6000,
        "script_text": "今天我们来认识原子的基本结构",
        "visual_brief": "主播中近景",
    }
    base.update(overrides)
    return base


def test_validate_shots_normalizes_seq_and_orders():
    shots = [
        _shot(start_ms=6000, end_ms=12000, shot_type="broll_image", visual_brief="原子结构示意图"),
        _shot(start_ms=0, end_ms=6000),
    ]
    result = storyboard.validate_shots(shots, 12000)
    assert [item["seq"] for item in result] == [1, 2]
    assert [item["shot_type"] for item in result] == ["presenter", "broll_image"]
    assert result[1]["caption_text"] == "今天我们来认识原子的基本结构"


@pytest.mark.parametrize(
    "shots,code",
    [
        ([], "digital_shots_required"),
        ([_shot(shot_type="unknown")], "digital_shot_invalid"),
        ([_shot(start_ms=6000, end_ms=6000)], "digital_timeline_invalid"),
        ([_shot(start_ms=-10, end_ms=6000)], "digital_timeline_invalid"),
        ([_shot(end_ms=13000)], "digital_timeline_out_of_range"),
        ([_shot(end_ms=500)], "digital_shot_too_short"),
        ([_shot(end_ms=90_000)], "digital_timeline_out_of_range"),
        ([_shot(start_ms=0, end_ms=8000), _shot(start_ms=7000, end_ms=12000)], "digital_timeline_overlap"),
    ],
)
def test_validate_shots_rejects_bad_timelines(shots, code):
    with pytest.raises(HTTPException) as exc:
        storyboard.validate_shots(shots, 12_000)
    assert exc.value.detail["code"] == code


def test_validate_shots_limits_count():
    shots = [_shot(start_ms=i * 2000, end_ms=(i + 1) * 2000) for i in range(storyboard.MAX_SHOTS + 1)]
    with pytest.raises(HTTPException) as exc:
        storyboard.validate_shots(shots, 200_000)
    assert exc.value.detail["code"] == "digital_shots_too_many"


def test_fallback_storyboard_is_single_presenter_shot():
    shots = storyboard.fallback_storyboard("讲解文案", 15_000)
    assert len(shots) == 1
    assert shots[0]["shot_type"] == "presenter"
    assert (shots[0]["start_ms"], shots[0]["end_ms"]) == (0, 15_000)
    # 回退模板本身必须能通过校验
    validated = storyboard.validate_shots(shots, 15_000)
    assert validated[0]["script_text"] == "讲解文案"


def test_validate_captions_and_srt_export():
    captions = [
        {"text": "第一句", "start_ms": 0, "end_ms": 1500, "source": "tts"},
        {"text": "第二句", "start_ms": 1600, "end_ms": 3200, "source": "manual", "enabled": False},
    ]
    rows = storyboard.validate_captions(captions, 5000)
    assert [row["text"] for row in rows] == ["第一句", "第二句"]
    assert rows[1]["enabled"] is False
    srt = storyboard.to_srt(rows)
    assert "00:00:00,000 --> 00:00:01,500" in srt
    assert "2\n00:00:01,600 --> 00:00:03,200\n第二句" in srt

    with pytest.raises(HTTPException) as exc:
        storyboard.validate_captions(
            [{"text": "越界", "start_ms": 4000, "end_ms": 6000}], 5000
        )
    assert exc.value.detail["code"] == "digital_timeline_out_of_range"

    with pytest.raises(HTTPException) as exc:
        storyboard.validate_captions(
            [
                {"text": "a", "start_ms": 0, "end_ms": 2000},
                {"text": "b", "start_ms": 1500, "end_ms": 3000},
            ],
            5000,
        )
    assert exc.value.detail["code"] == "digital_caption_overlap"

    assert storyboard.to_srt([]) == ""


def test_map_shots_to_segments_picks_shot_at_segment_midpoint():
    shots = storyboard.validate_shots(
        [
            _shot(start_ms=0, end_ms=6000),
            _shot(start_ms=6000, end_ms=12000, shot_type="broll_image"),
        ],
        12000,
    )
    segments = [
        {"seq": 1, "start_ms": 0, "end_ms": 5000},
        {"seq": 2, "start_ms": 5000, "end_ms": 10000},
        {"seq": 3, "start_ms": 10000, "end_ms": 12000},
    ]
    mapping = storyboard.map_shots_to_segments(shots, segments)
    assert [item["shot_type"] for item in mapping] == ["presenter", "broll_image", "broll_image"]
    assert mapping[1]["offset_ms"] == 0
    assert mapping[2]["offset_ms"] == 4000
