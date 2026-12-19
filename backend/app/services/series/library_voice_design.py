"""公共库角色音色方案：由 LLM 根据角色设定生成提示词音色描述、名称与试听台词。

语言由系列 language 映射（zh-CN → Chinese，en → English），不由 LLM 决定；
生成失败/未配置时整次请求报 422，不保留半成品。
"""
from __future__ import annotations

import json
from typing import Any

from app.integrations.llm import LLMClient, LLMError
from app.services import errors
from app.services.prompt_store import _register_default, get_prompt

PROMPT_NAME = "library_voice_design_system"
DEFAULT_VOICE_SEED = 42

_register_default(
    PROMPT_NAME,
    """你是影视剧角色音色设计师。请根据系列题材风格与每个角色的设定，为每个角色设计一套「提示词生成音色」方案。

对每个角色输出：
- design_prompt：中文音色描述，不超过 500 字，必须覆盖性别、年龄感、音色特质、语速、情绪表达与整体风格；只描述声音，不写剧情或外貌以外的内容。
- voice_name：音色名称，格式为「角色名·特质音色」，如「林晓·清澈少女音」，不超过 30 字。
- audition_text：一句贴合该角色口吻与性格的试听台词，15~40 个汉字，自然口语，适合展示该音色特点。

要求：
1. 每个角色都必须给出上述三项，内容具体且彼此有区分度。
2. 不要输出语言字段，不要输出解释、Markdown 或代码块。
3. 严格只输出一个 JSON 对象，结构为：
{"characters":[{"item_id":"角色条目ID","design_prompt":"...","voice_name":"...","audition_text":"..."}]}""",
)


def _fail(message: str) -> Exception:
    return errors.biz_error(
        code="voice_design_llm_failed",
        http=422,
        message=message,
    )


def generate_library_voice_designs(
    *,
    series_name: str = "",
    genre: str | None = None,
    style: str | None = None,
    language: str,
    characters: list[dict[str, Any]],
) -> dict[str, dict[str, str]]:
    """调用 LLM 生成每个角色的 design_prompt / voice_name / audition_text。

    参数 characters 每项需含 item_id、name、description、traits。
    返回 {item_id: {"design_prompt", "voice_name", "audition_text"}}；
    任一角色缺失或输出不完整时抛 422，不返回半成品。
    """
    if not characters:
        return {}
    user = json.dumps(
        {
            "series": {
                "name": series_name,
                "genre": genre or "",
                "visual_style": style or "",
                "language": language,
            },
            "characters": characters,
        },
        ensure_ascii=False,
    )
    try:
        raw = LLMClient().chat_json(get_prompt(PROMPT_NAME), user)
    except LLMError as exc:
        if exc.code == "llm_unconfigured":
            raise _fail("未配置语言模型，无法自动生成角色音色") from exc
        raise _fail(f"自动生成角色音色失败：{exc.message}") from exc
    except Exception as exc:  # noqa: BLE001 - 外部调用异常统一归为生成失败
        raise _fail(f"自动生成角色音色失败：{str(exc)[:200]}") from exc

    rows = raw.get("characters") if isinstance(raw, dict) else None
    if not isinstance(rows, list):
        raise _fail("自动生成角色音色失败：模型输出缺少角色列表")

    by_id: dict[str, dict[str, str]] = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        item_id = str(row.get("item_id") or "").strip()
        if not item_id:
            continue
        design_prompt = str(row.get("design_prompt") or "").strip()
        voice_name = str(row.get("voice_name") or "").strip()
        audition_text = str(row.get("audition_text") or "").strip()
        by_id[item_id] = {
            "design_prompt": design_prompt[:500].rstrip(),
            "voice_name": voice_name[:40] or "提示词音色",
            "audition_text": audition_text[:80],
        }

    result: dict[str, dict[str, str]] = {}
    for char in characters:
        item_id = str(char.get("item_id") or "")
        entry = by_id.get(item_id)
        if entry is None or not entry["design_prompt"] or not entry["audition_text"]:
            name = char.get("name") or item_id
            raise _fail(f"自动生成角色音色失败：角色「{name}」的音色方案不完整，请重试")
        result[item_id] = entry
    return result
