"""字幕烧录与标题卡渲染（Phase 4）。

方案 §5.4 / §9.3：
- 标题卡（title_card）用程序化文字渲染，不让图像模型生成文字（避免错字/乱码）；
- 字幕按对齐后的时间戳烧录（libass + ASS），安全边距与字号按画幅比例取，
  也可用 `to_srt` 导出独立字幕文件。
"""
from __future__ import annotations

import logging
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

from app.mv import media as mv_media

logger = logging.getLogger(__name__)

FONT_CANDIDATES = (
    "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
)
WINDOWS_FONT_FALLBACK = "C:/Windows/Fonts/msyh.ttc"

# 默认字幕样式：底部居中、半透明底衬、字号随画幅高度取比例
DEFAULT_STYLE = {
    "font_size_ratio": 0.045,
    "margin_v_ratio": 0.08,
    "margin_h_ratio": 0.06,
    "primary": "&H00FFFFFF",  # 白字
    "outline": "&H00000000",
    "back": "&H80000000",  # 半透明黑底
    "bold": 1,
}


def find_cjk_font() -> str | None:
    """找一个可用的中文字体路径；找不到返回 None（调用方需降级处理）。"""
    for candidate in (*FONT_CANDIDATES, WINDOWS_FONT_FALLBACK):
        if Path(candidate).is_file():
            return candidate
    return None


def _load_font(size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    font_path = find_cjk_font()
    if font_path:
        try:
            return ImageFont.truetype(font_path, size)
        except OSError:  # 字体损坏时退回默认位图字体
            pass
    return ImageFont.load_default()


def _wrap_text(text: str, font, max_width: int) -> list[str]:
    """按像素宽度换行（中英文都逐字符累加，足够稳定）。"""
    lines: list[str] = []
    for raw_line in str(text or "").splitlines() or [""]:
        current = ""
        for char in raw_line:
            trial = current + char
            width = font.getbbox(trial)[2] - font.getbbox(trial)[0] if trial else 0
            if current and width > max_width:
                lines.append(current)
                current = char
            else:
                current = trial
        lines.append(current)
    return [line for line in lines if line.strip()] or [""]


def render_title_card(
    out: Path,
    *,
    title: str,
    width: int,
    height: int,
    subtitle: str | None = None,
    background: tuple[int, int, int] = (16, 18, 24),
    foreground: tuple[int, int, int] = (255, 255, 255),
    accent: tuple[int, int, int] = (64, 158, 255),
) -> Path:
    """渲染标题卡 PNG：深色底 + 左侧竖条装饰 + 居中标题（可带副标题）。"""
    image = Image.new("RGB", (width, height), color=background)
    draw = ImageDraw.Draw(image)
    margin = int(min(width, height) * 0.08)
    bar_width = max(4, int(width * 0.006))
    draw.rectangle(
        [margin - bar_width * 2, height * 0.28, margin, height * 0.72], fill=accent
    )
    title_font = _load_font(max(18, int(min(width, height) * 0.075)))
    lines = _wrap_text(title, title_font, width - margin * 2)
    line_height = int(min(width, height) * 0.1)
    block_height = line_height * len(lines)
    y = (height - block_height) // 2
    if subtitle:
        y -= int(line_height * 0.4)
    for line in lines:
        draw.text((margin, y), line, font=title_font, fill=foreground)
        y += line_height
    if subtitle:
        sub_font = _load_font(max(14, int(min(width, height) * 0.038)))
        sub_lines = _wrap_text(subtitle, sub_font, width - margin * 2)
        y += int(line_height * 0.2)
        for line in sub_lines:
            draw.text((margin, y), line, font=sub_font, fill=(190, 196, 208))
            y += int(line_height * 0.7)

    out = Path(out)
    out.parent.mkdir(parents=True, exist_ok=True)
    image.save(out, format="PNG")
    return out


def _ass_time(ms: int) -> str:
    ms = max(0, int(ms))
    hours, rem = divmod(ms, 3_600_000)
    minutes, rem = divmod(rem, 60_000)
    seconds, millis = divmod(rem, 1000)
    return f"{hours}:{minutes:02d}:{seconds:02d}.{millis // 10:02d}"


def _ass_escape(text: str) -> str:
    return (
        str(text or "")
        .replace("\\", "\\\\")
        .replace("{", "（")
        .replace("}", "）")
        .replace("\n", "\\N")
    )


def build_ass(
    captions: list[dict],
    *,
    width: int,
    height: int,
    style: dict | None = None,
    font_name: str = "WenQuanYi Zen Hei",
) -> str:
    """按字幕列表生成 ASS 文本（画幅自适应字号/边距）。"""
    merged = {**DEFAULT_STYLE, **(style or {})}
    font_size = max(16, int(height * float(merged["font_size_ratio"])))
    margin_v = max(8, int(height * float(merged["margin_v_ratio"])))
    margin_h = max(8, int(width * float(merged["margin_h_ratio"])))
    header = [
        "[Script Info]",
        "ScriptType: v4.00+",
        f"PlayResX: {width}",
        f"PlayResY: {height}",
        "WrapStyle: 2",
        "ScaledBorderAndShadow: yes",
        "",
        "[V4+ Styles]",
        ("Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, "
        "BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, "
        "BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding"),
        (f"Style: Default,{font_name},{font_size},{merged['primary']},&H000000FF,"
        f"{merged['outline']},{merged['back']},{merged['bold']},0,0,0,100,100,0,0,3,2,0,2,"
        f"{margin_h},{margin_h},{margin_v},1"),
        "",
        "[Events]",
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text",
    ]
    events = []
    for caption in captions or []:
        if caption.get("enabled") is False:
            continue
        text = str(caption.get("text") or "").strip()
        if not text:
            continue
        events.append(
            f"Dialogue: 0,{_ass_time(caption['start_ms'])},{_ass_time(caption['end_ms'])},"
            f"Default,,0,0,0,,{_ass_escape(text)}"
        )
    return "\n".join([*header, *events]) + "\n"


def burn_captions(
    video: Path,
    out: Path,
    captions: list[dict],
    *,
    width: int,
    height: int,
    style: dict | None = None,
    work_dir: Path | None = None,
    timeout: float = 1800.0,
) -> Path:
    """把字幕烧进视频（libass）；无字幕时直接复制，不改画面。"""
    video = Path(video)
    out = Path(out)
    out.parent.mkdir(parents=True, exist_ok=True)
    ass_text = build_ass(captions, width=width, height=height, style=style)
    has_events = "Dialogue:" in ass_text
    if not has_events:
        command = [
            "ffmpeg", "-y", "-v", "error", "-nostdin", "-i", str(video),
            "-c", "copy", str(out),
        ]
        mv_media._run_ffmpeg(command, timeout=timeout, action="字幕烧录")
        return out
    target_dir = Path(work_dir) if work_dir else out.parent
    target_dir.mkdir(parents=True, exist_ok=True)
    ass_path = target_dir / f"{out.stem}.ass"
    ass_path.write_text(ass_text, encoding="utf-8")
    # 滤镜路径里的冒号与引号需转义（Windows 盘符也有冒号）
    escaped = str(ass_path).replace("\\", "/").replace(":", "\\:").replace("'", "\\'")
    command = [
        "ffmpeg", "-y", "-v", "error", "-nostdin", "-i", str(video),
        "-vf", f"ass='{escaped}'",
        "-c:v", "libx264", "-preset", "fast", "-crf", "18", "-pix_fmt", "yuv420p",
        "-c:a", "copy", str(out),
    ]
    mv_media._run_ffmpeg(command, timeout=timeout, action="字幕烧录")
    if not out.is_file() or out.stat().st_size == 0:
        raise RuntimeError("字幕烧录产物为空")
    return out
