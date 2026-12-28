"""TTS 参数构建（单一事实来源）。

为什么单独成模块：A4 依赖指纹要求「生成时写入的指纹」与「复用判定时重算的指纹」**逐字段同构**。
之前生成侧在 `api/v1/audio.py`、复用侧在 `worker/executor.py::_tts_params_for` 各写一份，
两处已经漂移：

- 生成侧不写 `tts_speed`，复用侧却从 `seg.speed` 补 → 只要片段设过 speed 就必然失配；
- 生成侧 `tts_lang` 取 `voice.language`，复用侧硬编码 `"Chinese"` → 非中文音色必然失配；
- 生成侧无 instruct 时回退 `voice.default_instruct`，复用侧漏了这一步 → 情绪字段必然失配。

三者叠加的后果是「几乎每个片段都被判为 stale」，指纹形同禁用。故合并为一份构建逻辑，
两侧都调用它，从机制上消除漂移（v2 §13.5）。
"""

from __future__ import annotations

import hashlib
from types import SimpleNamespace

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.audio import AudioSegment, VoiceProfile
from app.models.narrative import Character, Project

# VoiceProfile.mode 规范值（兼容系列公共库的简写 preset/clone/design）
VOICE_MODE_PRESET = "custom_voice"
VOICE_MODE_CLONE = "voice_clone"
VOICE_MODE_DESIGN = "voice_design"
_VOICE_MODE_ALIASES = {
    "preset": VOICE_MODE_PRESET,
    "custom_voice": VOICE_MODE_PRESET,
    "clone": VOICE_MODE_CLONE,
    "voice_clone": VOICE_MODE_CLONE,
    "design": VOICE_MODE_DESIGN,
    "voice_design": VOICE_MODE_DESIGN,
}


def normalize_voice_mode(value: str | None) -> str:
    """把音色来源统一为 VoiceProfile.mode 规范值；未知值按系统预设处理。"""
    raw = (value or "").strip().lower()
    return _VOICE_MODE_ALIASES.get(raw, VOICE_MODE_PRESET)


def source_to_voice_mode(source: str | None) -> str:
    """系列公共库来源（preset/clone/design）→ VoiceProfile.mode。"""
    return normalize_voice_mode(source)

# TTS 工作流节点（如 Qwen3CustomVoice）的 language 枚举为英文规范值；
# 系统音色库展示的是中文标签（如「中文（京腔）」「英文（美式）」），
# 直接透传会被 ComfyUI 判为非法枚举导致试听/生成失败。
_TTS_LANG_CANONICAL = {
    "auto": "Auto",
    "chinese": "Chinese",
    "english": "English",
    "japanese": "Japanese",
    "korean": "Korean",
    "german": "German",
    "french": "French",
    "russian": "Russian",
    "portuguese": "Portuguese",
    "spanish": "Spanish",
    "italian": "Italian",
}
_TTS_LANG_ALIASES = {
    "中文": "Chinese",
    "普通话": "Chinese",
    "国语": "Chinese",
    "粤语": "Chinese",
    "广东话": "Chinese",
    "英文": "English",
    "英语": "English",
    "日文": "Japanese",
    "日语": "Japanese",
    "韩文": "Korean",
    "韩语": "Korean",
    "德文": "German",
    "德语": "German",
    "法文": "French",
    "法语": "French",
    "俄文": "Russian",
    "俄语": "Russian",
    "葡萄牙文": "Portuguese",
    "葡萄牙语": "Portuguese",
    "西班牙文": "Spanish",
    "西班牙语": "Spanish",
    "意大利文": "Italian",
    "意大利语": "Italian",
}


def normalize_tts_lang(value: str | None) -> str:
    """把音色库展示语言归一为 TTS 工作流可接受的枚举值。"""
    raw = (value or "").strip()
    if not raw:
        return "Chinese"
    base = raw.split("（")[0].split("(")[0].strip()
    key = base.lower()
    return _TTS_LANG_ALIASES.get(base) or _TTS_LANG_CANONICAL.get(key) or raw


# 音色库默认试听文案：按语种选对应语言的句子，避免英文/日文/韩文音色
# 被中文试听句（「你好，这是音色试听。」）喂出怪异读音。
PREVIEW_TEXTS = {
    "Chinese": "你好，这是音色试听。",
    "English": "Hello, this is a voice preview.",
    "Japanese": "こんにちは、声の試聴です。",
    "Korean": "안녕하세요, 목소리 미리듣기입니다.",
}


def default_preview_text(language: str | None) -> str:
    """按音色语种取标准试听句；未知/空语言回退中文。"""
    return PREVIEW_TEXTS.get(normalize_tts_lang(language), PREVIEW_TEXTS["Chinese"])


def normalize_language_storage(value: str | None) -> str | None:
    """入库口径：纯语言别名（中文/英文/日语/韩语…）归一成枚举码；带口音修饰的
    标签（如「中文（京腔）」「英文（美式）」）保留原文，避免丢失展示信息。"""
    raw = (value or "").strip()
    if not raw:
        return None
    if "（" in raw or "(" in raw:
        return raw
    return _TTS_LANG_ALIASES.get(raw) or _TTS_LANG_CANONICAL.get(raw.lower(), raw)


def language_storage_variants(value: str | None) -> tuple[list[str], list[str]]:
    """按语种查询时需匹配的库内写法：精确值列表 + 中文口音前缀（如「中文（京腔）」）。"""
    canonical = normalize_tts_lang(value or "Chinese")
    mapping = {
        "Chinese": (["Chinese", "中文"], ["中文（"]),
        "English": (["English", "英文"], ["英文（"]),
        "Japanese": (["Japanese", "日语"], []),
        "Korean": (["Korean", "韩语"], []),
    }
    if canonical in mapping:
        return mapping[canonical]
    raw = (value or "").strip()
    return ([raw] if raw else [], [])


# 口播页的情绪/语速选项（与前端 MvToolView 的 emotionOptions / speedOptions 同源）：
# 生成音频与试听必须使用同一套指令，否则同一音色试听是中性语气、成片却是「亲切活泼」，
# 听感差异会被误判成「音色不一致」。
DIGITAL_EMOTION_PROMPTS = {
    "neutral": "语气自然",
    "happy": "语气开心",
    "calm": "语气沉稳",
    "serious": "语气严肃",
    "friendly_lively": "语气亲切、活泼，像知识类短视频主播",
}
DIGITAL_SPEED_PROMPTS = {
    0.75: "语速中等偏慢",
    1.0: "语速中等",
    1.25: "语速中等偏快",
    1.5: "语速较快",
}


def digital_instruct(emotion: str | None, speed: float | None) -> str:
    """把口播页的情绪/语速选项合成一句 tts_emotion 指令（生成与试听共用）。"""
    emotion_text = DIGITAL_EMOTION_PROMPTS.get(emotion or "neutral", emotion or "语气自然")
    try:
        speed_value = float(speed) if speed is not None else 1.0
    except (TypeError, ValueError):
        speed_value = 1.0
    speed_text = DIGITAL_SPEED_PROMPTS.get(speed_value)
    if not speed_text:
        speed_text = f"语速按 {speed_value:g} 倍控制"
    return f"{emotion_text}，{speed_text}"


def resolve_voice_profile(vp: VoiceProfile | None, db: Session) -> VoiceProfile | SimpleNamespace | None:
    if vp is None or not getattr(vp, "voice_library_id", None):
        return vp
    from app.models.audio import VoiceLibrary
    library = db.get(VoiceLibrary, vp.voice_library_id)
    if library is None:
        raise ValueError("voice_library_not_found")
    values = {key: value for key, value in vars(vp).items() if not key.startswith("_")}
    values.update({
        # 预设音色的 voice_id 必须传模型别名（speaker_id）：voice_code（female_f）只是库内
        # 编号，直接提交 ComfyUI 会 value_not_in_list；与 voice_library._tts_snapshot 同口径。
        "voice_id": library.speaker_id if library.source_type == "preset" else library.voice_code,
        "voice_name": library.name,
        "language": library.language, "voice_reference_asset_id": None,
        "voice_reference_audio_path": library.reference_audio_path,
        "voice_reference_text": library.reference_text, "voice_seed": library.seed,
    })
    if library.source_type == "design":
        values.update(mode=VOICE_MODE_DESIGN, default_instruct=library.design_prompt or "")
    elif library.source_type == "clone":
        values.update(mode=VOICE_MODE_CLONE)
    else:
        values.update(mode=VOICE_MODE_PRESET)
    return SimpleNamespace(**values)


def resolve_library_voice(db: Session, voice_library_id: str) -> VoiceProfile | SimpleNamespace:
    return resolve_voice_profile(VoiceProfile(voice_library_id=voice_library_id), db)


def resolve_voice(db: Session, seg: AudioSegment) -> VoiceProfile | SimpleNamespace | None:
    """片段音色解析：片段覆盖 → 角色默认音色 → 兼容 Character.voice_id → 项目旁白音色。

    与 `api/v1/audio.py::_resolve_voice` 同序；旁白分支返回临时 VoiceProfile（不落库），
    只为统一后续字段读取。
    """
    if seg.voice_profile_id:
        vp = db.get(VoiceProfile, seg.voice_profile_id)
        if vp:
            return resolve_voice_profile(vp, db)
    if seg.character_id:
        vp = db.execute(
            select(VoiceProfile).where(
                VoiceProfile.character_id == seg.character_id,
                VoiceProfile.is_default == True,  # noqa: E712
                VoiceProfile.enabled == True,  # noqa: E712
            )
        ).scalars().first()
        if vp:
            return resolve_voice_profile(vp, db)
        ch = db.get(Character, seg.character_id)
        if ch and ch.voice_id:
            return VoiceProfile(voice_id=ch.voice_id, voice_name=ch.voice_id, language="Chinese")
    if seg.track_type == "narration":
        project = db.get(Project, seg.project_id)
        nv = ((project.settings or {}) if project else {}).get("narrator_voice") or {}
        if nv.get("voice_library_id"):
            return resolve_library_voice(db, nv["voice_library_id"])
        if nv.get("speaker"):
            return VoiceProfile(
                voice_id=nv["speaker"],
                voice_name=nv.get("speaker", ""),
                language=nv.get("language", "Chinese"),
                default_instruct=nv.get("default_instruct", ""),
            )
    return None


def build_params(
    seg: AudioSegment,
    voice: VoiceProfile | None,
    *,
    instruct_override: str | None = None,
    emotion_override: str | None = None,
) -> dict:
    """构建影响音频内容的 TTS 参数（生成侧与复用侧共用）。

    优先级与历史行为严格保持一致（不改动真实生成语义）：
    - instruct：显式覆盖 → 片段 instruct
    - 情绪：显式 emotion 覆盖 → 片段 emotion → neutral；若音色配置了 default_instruct
      且片段没有 instruct，则以音色默认 instruct 为准（这是既有行为，此处只做统一，不顺手改）
    - 音色：片段/角色解析出的 speaker（固定，禁止随机）
    - 语言：音色 language，缺省 Chinese
    - 语速：仅当片段显式设置时注入；未设置不写键（避免与未声明该输入的工作流冲突）
    """
    mode = normalize_voice_mode(getattr(voice, "mode", None)) if voice is not None else VOICE_MODE_PRESET
    params: dict = {"tts_text": seg.text}

    if mode == VOICE_MODE_CLONE:
        if voice is not None:
            params["tts_lang"] = normalize_tts_lang(getattr(voice, "language", None))
            params["tts_ref_text"] = getattr(voice, "voice_reference_text", None) or ""
            reference = voice.voice_reference_asset_id or getattr(voice, "voice_reference_audio_path", None)
            if reference:
                # 作为内容指纹的一部分；执行时由 __media__ 上传结果覆盖为 ComfyUI 文件名
                params["tts_voice_ref"] = reference
            if getattr(voice, "voice_seed", None) is not None:
                params["seed"] = int(voice.voice_seed)
        return params

    if mode == VOICE_MODE_DESIGN:
        if voice is not None:
            params["tts_design_prompt"] = getattr(voice, "default_instruct", "") or ""
            params["tts_lang"] = normalize_tts_lang(getattr(voice, "language", None))
            seed = getattr(voice, "voice_seed", None)
            params["seed"] = int(seed) if seed is not None else 42
        return params

    instruct = instruct_override or seg.instruct
    if instruct:
        params["tts_emotion"] = instruct
    else:
        params["tts_emotion"] = emotion_override or seg.emotion or "neutral"

    if voice is not None:
        params["tts_voice"] = voice.voice_id
        params["tts_lang"] = normalize_tts_lang(getattr(voice, "language", None))
        if not instruct and getattr(voice, "default_instruct", ""):
            params["tts_emotion"] = voice.default_instruct

    if seg.speed is not None:
        params["tts_speed"] = seg.speed
    return params


def build_preview_params(voice: VoiceProfile, text: str) -> dict:
    """音色试听参数：与正式生成保持同一套模式语义。"""
    mode = normalize_voice_mode(getattr(voice, "mode", None))
    if mode == VOICE_MODE_CLONE:
        params: dict = {
            "tts_text": text,
            "tts_lang": normalize_tts_lang(getattr(voice, "language", None)),
        }
        # 参考文本必须显式写进参数（哪怕为空）：不写会保留工作流模板里的示例文本
        # （ref_text 默认「你好。」），与实际参考音频内容不符，克隆会退化成循环长音
        # （实测 7 字试听合成出 163.8s = 2048 token 打满）。与 build_params 保持同口径。
        params["tts_ref_text"] = getattr(voice, "voice_reference_text", None) or ""
        reference = voice.voice_reference_asset_id or getattr(voice, "voice_reference_audio_path", None)
        if reference:
            params["tts_voice_ref"] = reference
        if getattr(voice, "voice_seed", None) is not None:
            params["seed"] = int(voice.voice_seed)
        return params
    if mode == VOICE_MODE_DESIGN:
        seed = getattr(voice, "voice_seed", None)
        return {
            "tts_text": text,
            "tts_design_prompt": getattr(voice, "default_instruct", "") or "",
            "tts_lang": normalize_tts_lang(getattr(voice, "language", None)),
            "seed": int(seed) if seed is not None else 42,
        }
    return {
        "tts_text": text,
        "tts_voice": voice.voice_id,
        "tts_emotion": (
            getattr(voice, "default_instruct", "")
            or getattr(voice, "default_emotion", "")
            or "neutral"
        ),
        "tts_lang": normalize_tts_lang(getattr(voice, "language", None)),
    }


def preview_signature(voice: VoiceProfile, text: str) -> str:
    """试听缓存签名：预设保持旧口径，克隆/提示词生成纳入各自关键字段。"""
    mode = normalize_voice_mode(getattr(voice, "mode", None))
    if mode == VOICE_MODE_CLONE:
        parts = [
            mode,
            voice.voice_id or "",
            voice.language or "",
            voice.voice_reference_asset_id or "",
            voice.voice_reference_text or "",
            str(voice.voice_seed if voice.voice_seed is not None else ""),
            text,
        ]
    elif mode == VOICE_MODE_DESIGN:
        seed = voice.voice_seed if voice.voice_seed is not None else 42
        parts = [
            mode,
            voice.voice_id or "",
            voice.language or "",
            voice.default_instruct or "",
            str(seed),
            text,
        ]
    else:
        instruct = voice.default_instruct or voice.default_emotion or "neutral"
        parts = [voice.voice_id or "", voice.language or "", instruct, text]
    return hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()


def params_for_fingerprint(
    seg: AudioSegment,
    voice: VoiceProfile | None,
    *,
    instruct_override: str | None = None,
    emotion_override: str | None = None,
) -> dict:
    """复用判定用参数：与 `build_params` 完全同源，只去掉纯文本字段。

    `tts_text` 已由指纹的 `text` 单独覆盖，保留会让「台词相同但换行不同」也失配。
    """
    p = build_params(
        seg, voice, instruct_override=instruct_override, emotion_override=emotion_override
    )
    p.pop("tts_text", None)
    return p
