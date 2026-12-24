"""字幕 ASR 时间对齐（纯函数）：句子 → 时间窗，字符占比映射 + 置信度。"""
from __future__ import annotations

import pytest

from app.mv import asr_align as align
from app.mv import storyboard as sb


def _asr(*segments):
    return [
        {"text": text, "start_ms": start_ms, "end_ms": end_ms}
        for text, start_ms, end_ms in segments
    ]


def test_normalize_text_strips_punctuation_and_folds_width():
    assert align.normalize_text("原子，结构！ＡＢＣ 123。") == "原子结构abc123"


def test_aligned_sentences_cover_duration_monotonically():
    sentences = ["今天我们来认识原子的基本结构", "原子由原子核和核外电子组成"]
    asr = _asr(
        ("今天我们来认识", 0, 1800),
        ("原子的基本结构", 1800, 3200),
        ("原子由原子核", 3200, 4600),
        ("和核外电子组成", 4600, 6400),
    )
    captions = align.align_sentences_to_asr(sentences, asr, duration_ms=6600)
    assert [c["text"] for c in captions] == sentences
    assert all(c["source"] == "asr" for c in captions)
    assert captions[0]["start_ms"] == 0
    assert captions[-1]["end_ms"] == 6400
    assert captions[0]["end_ms"] <= captions[1]["start_ms"]
    assert all(c["confidence"] > 0.9 for c in captions)
    # 可直接过字幕轨校验
    validated = sb.validate_captions(captions, 6600)
    assert len(validated) == 2


def test_alignment_tracks_asr_speed_not_char_proportion():
    """第一句慢（2.4s）、第二句快（0.6s）时，分界点应跟 ASR 而不是按字数平分。"""
    sentences = ["第一句占八个字", "第二句四个字"]
    asr = _asr(("第一句占八个字", 0, 2400), ("第二句四个字", 2400, 3000))
    captions = align.align_sentences_to_asr(sentences, asr, duration_ms=3000)
    assert captions[0]["end_ms"] == 2400
    assert captions[1]["start_ms"] == 2400 and captions[1]["end_ms"] == 3000


def test_extra_asr_text_still_maps_and_reports_confidence():
    sentences = ["原子由原子核和电子组成"]
    asr = _asr(("嗯这个原子由原子核和电子组成啊", 200, 2600))
    captions = align.align_sentences_to_asr(sentences, asr, duration_ms=3000)
    assert len(captions) == 1
    assert captions[0]["start_ms"] >= 200 and captions[0]["end_ms"] <= 2600
    assert 0.5 < captions[0]["confidence"] <= 1.0


def test_clamps_to_duration_and_handles_last_sentence_tail():
    sentences = ["第一句", "第二句"]
    asr = _asr(("第一句", 0, 900), ("第二句", 900, 1500))
    captions = align.align_sentences_to_asr(sentences, asr, duration_ms=1500)
    assert captions[-1]["end_ms"] <= 1500
    # 文本完全对不上时置信度为 0，但仍返回时间窗
    mismatch = align.align_sentences_to_asr(["完全不同的文本"], _asr(("甲乙丙", 100, 400)), duration_ms=600)
    assert mismatch[0]["confidence"] == 0.0 and mismatch[0]["end_ms"] >= mismatch[0]["start_ms"]


def test_empty_inputs_raise_or_return():
    with pytest.raises(ValueError, match="ASR 结果为空"):
        align.align_sentences_to_asr(["x"], [], duration_ms=1000)
    with pytest.raises(ValueError, match="缺少音频时长"):
        align.align_sentences_to_asr(["x"], _asr(("x", 0, 100)), duration_ms=0)
    assert align.align_sentences_to_asr(["  。。"], _asr(("x", 0, 100)), duration_ms=500) == []


def test_merge_keeps_manual_edits():
    aligned = [
        {"text": "第一句", "start_ms": 0, "end_ms": 900, "source": "asr", "confidence": 1.0},
        {"text": "第二句", "start_ms": 900, "end_ms": 2000, "source": "asr", "confidence": 1.0},
    ]
    existing = [
        {"text": "手改第一句", "start_ms": 50, "end_ms": 800, "source": "manual", "enabled": False},
        {"text": "第二句", "start_ms": 900, "end_ms": 2000, "source": "tts", "enabled": True},
    ]
    merged = align.merge_with_existing(aligned, existing)
    texts = [item["text"] for item in merged]
    assert texts == ["手改第一句", "第二句"] or texts == ["第一句", "手改第一句", "第二句"]
    assert any(item["text"] == "手改第一句" and item["enabled"] is False for item in merged)
    assert any(item["source"] == "asr" for item in merged)
    replaced = align.merge_with_existing(aligned, existing, keep_manual=False)
    assert [item["text"] for item in replaced] == ["第一句", "第二句"]
