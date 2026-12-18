"""MV 分段画面描述：调用现有 LLMClient 从画面风格与歌词演化出恰好 N 段描述。

依据 docs/music/MV模块开发确认文档.md §2 第 4 条 / §6：
- N 在调用前算定并写入 prompt，输出必须恰好 N 段；
- 歌词是画面叙事的首要依据，按顺序大致均分到各段；画面风格是统一视觉基调；
- 解析失败、段数不符或单段超长时重试一次；仍失败则用「画面风格 + 段序号」模板兜底；
- 用户画面风格、歌词与 LLM 输出都做本地敏感词过滤，命中时替换为安全模板，不能只记日志；
- 网络调用在短数据库事务之外执行，本模块不访问数据库。
"""
from __future__ import annotations

import json
import logging
import re

from app.integrations.llm import LLMClient, LLMError
from app.music.service import check_sensitive

logger = logging.getLogger(__name__)

MAX_DESCRIPTION_CHARS = 500
MAX_LLM_ATTEMPTS = 2
DEFAULT_MAX_TOKENS = 4096

_SYSTEM_PROMPT = (
    "你是 MV 分镜导演。根据用户给出的画面风格、歌词与音频分段计划，演化出恰好 N 段画面描述。"
    "要求：画面风格是整支 MV 的统一视觉基调（色调、光线、质感、镜头语言），所有段落必须严格遵守；"
    "各段围绕歌词内容渐进式推进情绪与场景，段落之间有关联，不是互相独立的随机场景；"
    "第 1 段建立氛围，中间段落推进动作与情绪，最后一段收束；保持人物、服装、画面风格一致。"
    # 歌词是画面叙事的首要依据：按歌词顺序分配段落，避免 LLM 忽略歌词自编故事。
    "歌词约束：歌词是画面叙事的首要依据，必须按歌词顺序把内容大致均分到各段"
    "（不得打乱顺序，不得遗漏关键意象），每段描述要体现该段歌词对应的"
    "画面内容、人物动作与情绪；不要照抄歌词原文，画面描述中不要出现歌词文字或结构标签。"
    # 服装是关键帧的形象锚点：分镜里写错颜色/款式，画面就会跟定妆图打架，
    # 因此把歌词或画面风格里的服装表述列为不可改写的硬约束。
    "服装硬约束：歌词或画面风格里已写明的服装颜色与款式（如“淡黄色碎花吊带连衣裙”“白色亚麻衬衫”）"
    "必须在每一段里原样沿用，不得改写成其它颜色或款式；未写明服装时不要自行指定。"
    "每段描述 60-160 个中文字符，写清主体、场景、动作、镜头运动、光线与氛围；"
    "不要出现文字、字幕、水印、logo、UI 元素；不要编号，不要解释。"
    "严格输出 JSON 对象：{\"descriptions\": [\"第1段描述\", \"第2段描述\", ...]}，"
    "数组长度必须恰好为 N。"
)


def _fallback_descriptions(theme: str, plan: list[dict], lyrics: str = "") -> list[str]:
    total = max(1, len(plan))
    theme_text = (theme or "").strip()
    if theme_text:
        prefix = f"{theme_text}。依据歌词意境与情绪。"
    else:
        prefix = "依据歌词意境与情绪。"
    result: list[str] = []
    for index in range(total):
        stage = "开场建立氛围" if index == 0 else ("情绪推进" if index < total - 1 else "收束与余韵")
        result.append(
            f"{prefix}第 {index + 1} 段（共 {total} 段）：{stage}，"
            "保持人物与整体风格一致，镜头运动自然，光线与氛围随段落推进；无字幕、无水印、无文字。"
        )
    return result


def _clean_text(value: str) -> str:
    text = re.sub(r"\s+", " ", str(value or "")).strip()
    return text.strip("\"'“”‘’ ")


def _parse_descriptions(raw: str) -> list[str]:
    """从 LLM 输出解析描述数组；兼容 JSON 对象、裸数组与 markdown 代码块。"""
    text = (raw or "").strip()
    if not text:
        return []
    fenced = re.search(r"```(?:json)?\s*(.*?)```", text, flags=re.S)
    if fenced:
        text = fenced.group(1).strip()
    try:
        payload = json.loads(text)
    except ValueError:
        return []
    if isinstance(payload, dict):
        for key in ("descriptions", "segments", "items", "list", "data"):
            if isinstance(payload.get(key), list):
                payload = payload[key]
                break
        else:
            payload = []
    if not isinstance(payload, list):
        return []
    results: list[str] = []
    for item in payload:
        if isinstance(item, str):
            results.append(_clean_text(item))
        elif isinstance(item, dict):
            for key in ("description", "prompt", "text", "content"):
                if item.get(key):
                    results.append(_clean_text(item[key]))
                    break
    return [item for item in results if item]


def _is_valid(descriptions: list[str], expected: int) -> bool:
    if expected <= 0 or len(descriptions) != expected:
        return False
    return all(0 < len(item) <= MAX_DESCRIPTION_CHARS for item in descriptions)


def _sanitize(descriptions: list[str], theme: str, lyrics: str = "") -> list[str]:
    """逐段敏感词过滤：命中段落替换为同序号的模板安全描述。"""
    safe = _fallback_descriptions(theme, descriptions, lyrics)
    result: list[str] = []
    for index, description in enumerate(descriptions):
        if check_sensitive(description):
            result.append(safe[index])
        else:
            result.append(description)
    return result


def _build_user_prompt(theme: str, plan: list[dict], lyrics: str = "") -> str:
    total = len(plan)
    theme_text = (theme or "").strip()
    lyrics_text = (lyrics or "").strip()
    lines = [
        f"画面风格：{theme_text}",
    ]
    if lyrics_text:
        lines.extend(
            [
                "歌词（仅作画面内容依据，不要照抄进画面描述；[Verse]/[Chorus] 等为结构标签）：",
                lyrics_text,
            ]
        )
    lines.extend([f"总段数 N：{total}", "分段计划："])
    for index, item in enumerate(plan):
        start_ms = int(item.get("start_ms") or 0)
        end_ms = int(item.get("end_ms") or 0)
        lines.append(
            f"- 第 {index + 1} 段：{start_ms / 1000:.1f}s - {end_ms / 1000:.1f}s "
            f"（约 {(end_ms - start_ms) / 1000:.1f} 秒）"
        )
    if lyrics_text:
        lines.append(
            f"请按歌词顺序对应到各段，输出恰好 {total} 段描述，按顺序放在 descriptions 数组中。"
        )
    else:
        lines.append(f"请输出恰好 {total} 段描述，按顺序放在 descriptions 数组中。")
    return "\n".join(lines)


def generate_segment_descriptions(theme: str, plan: list[dict], lyrics: str = "") -> list[str]:
    """按画面风格与歌词生成恰好 N 段画面描述；任何异常都回落到模板，保证数量一致。"""
    expected = len(plan)
    if expected <= 0:
        return []
    user_prompt = _build_user_prompt(theme, plan, lyrics)
    last_reason = ""
    for attempt in range(1, MAX_LLM_ATTEMPTS + 1):
        try:
            raw = LLMClient().chat(
                _SYSTEM_PROMPT.replace("N", str(expected)),
                user_prompt,
                json_mode=True,
                max_tokens=DEFAULT_MAX_TOKENS,
            )
        except LLMError as exc:
            last_reason = f"{exc.code}: {exc.message}"
            break
        except Exception as exc:  # noqa: BLE001  LLM 未配置等构造期异常
            last_reason = str(exc)
            break
        parsed = _parse_descriptions(raw)
        if _is_valid(parsed, expected):
            return _sanitize(parsed, theme, lyrics)
        last_reason = f"第 {attempt} 次输出段数/长度不合格（期望 {expected} 段，实际 {len(parsed)} 段）"
        logger.warning("MV 分段描述不合格，%s", last_reason)

    logger.warning("MV 分段描述生成失败，使用模板兜底：%s", last_reason or "未知原因")
    return _fallback_descriptions(theme, plan, lyrics)
