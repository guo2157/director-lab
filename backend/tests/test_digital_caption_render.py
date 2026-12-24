"""字幕烧录（libass/ASS）与标题卡程序化渲染（Phase 4）。"""
from __future__ import annotations

import subprocess
from pathlib import Path

from PIL import Image

from app.mv import caption_render, timeline
from app.mv import media as mv_media

CAPTIONS = [
    {"text": "今天我们来认识原子的基本结构", "start_ms": 0, "end_ms": 1200, "enabled": True},
    {"text": "原子由原子核和核外电子组成", "start_ms": 1200, "end_ms": 2000, "enabled": True},
]


def test_build_ass_scales_style_to_canvas_and_escapes():
    ass = caption_render.build_ass(CAPTIONS, width=1080, height=1920)
    assert "PlayResX: 1080" in ass and "PlayResY: 1920" in ass
    assert "Style: Default,WenQuanYi Zen Hei,86," in ass  # 0.045 * 1920
    assert "Dialogue: 0,0:00:00.00,0:00:01.20" in ass
    assert "Dialogue: 0,0:00:01.20,0:00:02.00" in ass

    # 禁用/空文本字幕不写入；花括号被替换（ASS 里 {} 是覆盖标签）
    ass2 = caption_render.build_ass(
        [
            {"text": "{测试}", "start_ms": 0, "end_ms": 1000, "enabled": True},
            {"text": "隐藏", "start_ms": 0, "end_ms": 1000, "enabled": False},
            {"text": "   ", "start_ms": 0, "end_ms": 1000, "enabled": True},
        ],
        width=320,
        height=240,
    )
    assert "（测试）" in ass2 and "隐藏" not in ass2
    assert ass2.count("Dialogue:") == 1


def test_render_title_card_draws_text(tmp_path):
    out = caption_render.render_title_card(
        tmp_path / "card.png", title="原子的基本结构", subtitle="第一章 概念", width=360, height=640
    )
    with Image.open(out) as image:
        assert image.size == (360, 640)
        colors = image.convert("RGB").getcolors(maxcolors=100000) or []
    # 至少出现文字白色与装饰蓝，证明不是纯色底
    assert len(colors) > 2


def test_burn_captions_changes_pixels_and_keeps_duration(tmp_path):
    image = tmp_path / "still.png"
    Image.new("RGB", (320, 240), color=(30, 30, 30)).save(image)
    base = tmp_path / "base.mp4"
    timeline.compose_kenburns_clip(image, base, duration_ms=2000, width=320, height=240, fps=24)
    assert mv_media.probe_duration_ms(base) == 2000

    out = tmp_path / "burned.mp4"
    caption_render.burn_captions(base, out, CAPTIONS, width=320, height=240, work_dir=tmp_path)
    assert out.is_file() and out.stat().st_size > 0
    assert abs(mv_media.probe_duration_ms(out) - 2000) <= 200
    assert (tmp_path / "burned.ass").is_file()

    def _bright_pixels(path: Path) -> int:
        frame = path.with_suffix(".png")
        subprocess.run(
            ["ffmpeg", "-y", "-v", "error", "-nostdin", "-ss", "0.5", "-i", str(path),
             "-frames:v", "1", str(frame)],
            check=True, capture_output=True, timeout=60,
        )
        with Image.open(frame) as im:
            region = im.convert("L").crop((0, 150, 320, 240))
            data = list(region.getdata())
        return sum(1 for value in data if value > 150)

    # 烧字幕后在画面底部多出白色字幕像素（原片为纯暗色，几乎没有亮像素）
    assert _bright_pixels(base) == 0
    assert _bright_pixels(out) > 50


def test_burn_captions_without_events_copies_video(tmp_path):
    image = tmp_path / "still.png"
    Image.new("RGB", (320, 240), color=(40, 40, 40)).save(image)
    base = tmp_path / "base.mp4"
    timeline.compose_kenburns_clip(image, base, duration_ms=1000, width=320, height=240)
    out = tmp_path / "copy.mp4"
    caption_render.burn_captions(base, out, [], width=320, height=240, work_dir=tmp_path)
    assert out.is_file()
    assert not (tmp_path / "copy.ass").exists()


def test_find_cjk_font_returns_existing_path():
    font = caption_render.find_cjk_font()
    assert font is None or __import__("pathlib").Path(font).is_file()
