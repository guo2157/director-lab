"""音乐小工具的风格/情绪/人声目录与 Caption 组装。

目录只影响前端下拉与 Caption 初稿；用户始终可以改用自由文本或直接编辑 Caption。
模型侧 Caption 期望三段式结构（Global Metadata / Vocal Details / Arrangement），
与官方 MiniMax Music 3 模板一致。
"""
from __future__ import annotations

STYLES: list[dict[str, str]] = [
    {"value": "pop", "label": "流行 Pop", "caption": "pop music, catchy melody"},
    {"value": "rock", "label": "摇滚 Rock", "caption": "rock music, electric guitar driven"},
    {"value": "folk", "label": "民谣 Folk", "caption": "acoustic folk, fingerstyle guitar"},
    {"value": "electronic", "label": "电子 Electronic", "caption": "electronic music, synth-driven"},
    {"value": "hiphop", "label": "说唱 Hip-hop", "caption": "hip-hop, boom bap beat"},
    {"value": "rnb", "label": "R&B", "caption": "R&B, smooth groove"},
    {"value": "jazz", "label": "爵士 Jazz", "caption": "jazz, swing feel"},
    {"value": "classical", "label": "古典 Classical", "caption": "classical orchestral"},
    {"value": "guofeng", "label": "国风", "caption": "Chinese traditional instruments, guofeng pop"},
    {"value": "citypop", "label": "City Pop", "caption": "city pop, retro 80s groove"},
    {"value": "lofi", "label": "Lo-fi", "caption": "lo-fi hip-hop, chillhop"},
    {"value": "soundtrack", "label": "影视配乐", "caption": "cinematic soundtrack, orchestral"},
]

MOODS: list[dict[str, str]] = [
    {"value": "happy", "label": "欢快", "caption": "upbeat and joyful"},
    {"value": "healing", "label": "治愈", "caption": "warm and healing"},
    {"value": "passionate", "label": "热血", "caption": "passionate and energetic"},
    {"value": "sad", "label": "忧伤", "caption": "melancholic and emotional"},
    {"value": "romantic", "label": "浪漫", "caption": "romantic and tender"},
    {"value": "mysterious", "label": "神秘", "caption": "mysterious and atmospheric"},
    {"value": "tense", "label": "紧张", "caption": "tense and suspenseful"},
    {"value": "epic", "label": "史诗", "caption": "epic and grand"},
    {"value": "lazy", "label": "慵懒", "caption": "laid-back and lazy"},
    {"value": "ethereal", "label": "空灵", "caption": "ethereal and dreamy"},
]

VOCAL_GENDERS: list[dict[str, str]] = [
    {"value": "female", "label": "女声", "caption": "female vocal"},
    {"value": "male", "label": "男声", "caption": "male vocal"},
    {"value": "duet", "label": "男女对唱", "caption": "male and female duet"},
    {"value": "child", "label": "童声", "caption": "child vocal"},
    {"value": "choir", "label": "合唱", "caption": "group choir"},
    {"value": "instrumental", "label": "纯音乐", "caption": "instrumental, no vocals"},
]

LANGUAGES: list[dict[str, str]] = [
    {"value": "mandarin", "label": "普通话", "caption": "Mandarin lyrics"},
    {"value": "cantonese", "label": "粤语", "caption": "Cantonese lyrics"},
    {"value": "english", "label": "英语", "caption": "English lyrics"},
]
LANGUAGE_VALUES = {item["value"] for item in LANGUAGES}

# 前端时长下拉（秒）；上限由配置 music_max_duration_seconds 再收敛一次
DURATIONS: list[int] = [30, 60, 90, 120, 180, 240, 300]


def _caption_of(choices: list[dict[str, str]], value: str) -> str:
    for item in choices:
        if item["value"] == value:
            return item["caption"]
    return ""


def build_caption(
    style: str,
    mood: str,
    vocal_gender: str,
    free_text: str,
    language: str = "",
    structure: list[dict] | None = None,
) -> str:
    """由下拉选项 + 自由文本 + 结构规划组装三段式 Caption 初稿。"""
    style_desc = _caption_of(STYLES, style)
    mood_desc = _caption_of(MOODS, mood)
    vocal_desc = _caption_of(VOCAL_GENDERS, vocal_gender)
    language_desc = _caption_of(LANGUAGES, language)

    global_bits = [bit for bit in (style_desc, mood_desc) if bit]
    global_line = "Global Metadata: " + (". ".join(global_bits) if global_bits else "pop music") + "."
    vocal_bits = [vocal_desc or "clear lead vocal"]
    if language_desc and vocal_gender != "instrumental":
        vocal_bits.append(language_desc)
    vocal_line = "Vocal Details: " + ", ".join(vocal_bits) + "."
    arrangement = free_text.strip() or "Arrangement: standard verse-chorus structure, clear intro and outro."
    if not arrangement.lower().startswith("arrangement"):
        arrangement = "Arrangement: " + arrangement

    # 结构规划作为编曲段的一部分下发，让模型感知段落顺序与时长比例
    if structure:
        parts: list[str] = []
        for item in structure:
            if not isinstance(item, dict):
                continue
            name = str(item.get("name") or "").strip()[:24]
            try:
                seconds = float(item.get("seconds") or 0)
            except (TypeError, ValueError):
                seconds = 0
            if not name or seconds <= 0:
                continue
            emotion = _caption_of(MOODS, str(item.get("emotion") or ""))
            part = f"{name} {seconds:g}s"
            if emotion:
                part += f" ({emotion})"
            parts.append(part)
        if parts:
            arrangement = arrangement.rstrip()
            if not arrangement.endswith("."):
                arrangement += "."
            arrangement += " Structure: " + " → ".join(parts) + "."

    return "\n".join([global_line, vocal_line, arrangement])



def meta_payload(*, enabled: bool, default_duration: int, max_duration: int, history_limit: int) -> dict:
    """GET /api/music/meta 的响应体。"""
    durations = [d for d in DURATIONS if d <= max_duration]
    if default_duration not in durations:
        durations.append(default_duration)
        durations.sort()
    return {
        "enabled": enabled,
        "styles": STYLES,
        "moods": MOODS,
        "vocal_genders": VOCAL_GENDERS,
        "languages": LANGUAGES,
        "durations": durations,
        "default_duration": default_duration,
        "max_duration": max_duration,
        "history_limit": history_limit,
        "sensitive_notice": "歌词、风格描述与自由文本会在本地做敏感内容匹配，命中时拒绝生成。",
    }
