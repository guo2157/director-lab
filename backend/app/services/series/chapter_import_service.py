"""小说导入、切章与手写章节（小说前置层 P2，纯逻辑 + 轻量 DB 落库）。

设计约束（docs/series-novel/implementation-plan.md §6.1）：
- 解码顺序：BOM（utf-8-sig / utf-16）→ 严格 utf-8 → gb18030 → big5；
  未安装 charset-normalizer / python-docx，不引入新依赖（见 DECISIONS AG-125）。
- 清洗：统一换行、去 \u3000 / \xa0 缩进、合并多余空行；清洗日志可审计。
- 切章只认行首标题（≤ 30 字），防误判：句末标点剔除、目录页整体丢弃、
  章号单调/重复/跳变检查、相邻标题过近提示合并。
- 兜底：无标题先试顶格短行，仍没有按预算用 split_text_by_blocks 切分。
- 单章超预算只给拆集建议，不静默截断。
- 新章节只能追加到系列末尾（episode_number 从当前最大值往后排）。
"""
from __future__ import annotations

import hashlib
import re
import unicodedata
from datetime import datetime
from pathlib import Path
from typing import Any

from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.models import Series, SeriesEpisode, SeriesImportBatch, ids
from app.services import errors
from app.services.script_chunker import SECTION_LINE_RE, cn_to_int

# 章节识别阈值（工程推断，作为常量可调，测试覆盖）
MAX_HEADING_LEN = 30
SHORT_GAP_CHARS = 300
TOC_MIN_CONSECUTIVE = 5
FALLBACK_MIN_HEADINGS = 3
MAX_SUPPORTED_TITLE = 200

# 内容类型识别的工程阈值
SCENE_MARKERS_MIN = 3
DIALOGUE_RATIO_SCRIPT = 0.30
DIALOGUE_RATIO_OUTLINE_MAX = 0.05
OUTLINE_RATIO_MIN = 0.40
GRAY_DIALOGUE_MIN = 0.05
GRAY_DIALOGUE_MAX = 0.30

NUM = r"[0-9０-９零〇一二两三四五六七八九十百千万]+"

_VOLUME_AND_CHAPTER_RE = re.compile(
    rf"^\s*第(?P<vol>{NUM})[卷部]\s*[、,:：.．\- ]*\s*第(?P<num>{NUM})[章回节集话幕]\s*(?P<rest>.{{0,30}})$"
)
_CHAPTER_RE = re.compile(
    rf"^\s*第(?P<num>{NUM})[章回节集话幕]\s*(?P<rest>.{{0,30}})$"
)
_BRACKET_CHAPTER_RE = re.compile(
    rf"^\s*【\s*第(?P<num>{NUM})[卷章]\s*】\s*(?P<rest>.{{0,30}})$"
)
_SPECIAL_CHAPTER_RE = re.compile(
    r"^\s*(?P<title>序章|序言|楔子|引子|前言|尾声|终章|后记|番外[^\n]{0,20})\s*$"
)
_EN_CHAPTER_RE = re.compile(
    r"^\s*(?P<word>chapter)\s+(?P<num>\d+)\b(?P<rest>.{0,40})$", re.IGNORECASE
)
_LOW_CHAPTER_RE = re.compile(rf"^\s*第(?P<num>{NUM})\s*$")
_VOLUME_ONLY_RE = re.compile(rf"^\s*第{NUM}[卷部]\s*.{{0,30}}$")

_END_PUNCT_RE = re.compile(r"[。.；;，,]$")
# 结尾标记行（如「第一集 完」）不是新章节
_END_MARKER_RE = re.compile(rf"^第{NUM}\s*[章回节集话幕]\s*[（(]?\s*(?:完|终|结束|完结|END|end)\s*[）)]?\s*$")
_LIST_PREFIX_RE = re.compile(r"^\s*(?:[-*•·]|\d+[.、)]|[①-⑳]|[（(]\s*\d+\s*[）)])\s*")
# 说话类动词：非台词行出现只作 warning（manjuyitiaolong 规则，P4 使用）
_SPEAK_VERB_RE = re.compile(r"(说道|说|问|答|喊|叫|道|嘀咕|低语|笑道|怒道|回答|问道)$")


def _now() -> datetime:
    return datetime.now().replace(microsecond=0)


def content_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------- 解码与清洗


def clean_text(raw: str) -> tuple[str, dict[str, Any]]:
    """统一换行、清理全角/不换行空格缩进、合并多余空行，返回 (文本, 审计日志)。"""
    source = raw or ""
    newline_before = source.count("\r\n") + source.count("\r")
    text = source.replace("\r\n", "\n").replace("\r", "\n")
    indent_chars = text.count("\u3000") + text.count("\xa0")
    text = text.replace("\u3000", " ").replace("\xa0", " ")
    lines = [line.strip() for line in text.split("\n")]
    joined = "\n".join(lines)
    # 合并 3 个及以上连续空行为 1 个空行
    collapsed = 0
    while "\n\n\n\n" in joined:
        collapsed += joined.count("\n\n\n\n")
        joined = joined.replace("\n\n\n\n", "\n\n")
    joined = joined.strip("\n")
    log = {
        "newlines_normalized": newline_before,
        "removed_indent_chars": indent_chars,
        "collapsed_blank_runs": collapsed,
        "chars_after_clean": len(joined),
    }
    return joined, log


def _decode_bytes(data: bytes) -> tuple[str, str]:
    if not data:
        raise errors.invalid_request("上传文件为空")
    if data.startswith(b"\xef\xbb\xbf"):
        return data.decode("utf-8-sig"), "utf-8-sig"
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        return data.decode("utf-16"), "utf-16"
    for encoding in ("utf-8", "gb18030", "big5"):
        try:
            return data.decode(encoding), encoding
        except UnicodeDecodeError:
            continue
    # 不引入 charset-normalizer 新依赖：big5 仍失败即报错（AG-125）
    raise errors.invalid_request("无法识别文件编码（已尝试 utf-8 / gb18030 / big5）")


def _decode_docx(data: bytes) -> tuple[str, str]:
    try:
        import docx  # type: ignore
    except ImportError:
        raise errors.invalid_request(
            "当前环境未安装 python-docx，暂不支持 docx 导入，请转为 txt / md 后上传"
        )
    import io

    document = docx.Document(io.BytesIO(data))
    parts: list[str] = []
    for para in document.paragraphs:
        style_name = (getattr(para.style, "name", "") or "")
        text = (para.text or "").strip()
        if not text:
            continue
        if style_name.startswith(("Heading", "标题")):
            parts.append(text)
        else:
            parts.append(text)
    return "\n".join(parts), "docx"


def decode_upload(data: bytes, filename: str | None) -> dict[str, Any]:
    """解码上传文件（txt / md / docx），返回文本、编码与清洗日志。"""
    suffix = Path(filename or "").suffix.lower()
    if suffix == ".docx":
        raw_text, encoding = _decode_docx(data)
    elif suffix in (".md", ".txt", ""):
        raw_text, encoding = _decode_bytes(data)
    else:
        raise errors.invalid_request("仅支持 txt / md / docx 文件")
    cleaned, log = clean_text(raw_text)
    return {
        "text": cleaned,
        "encoding": encoding,
        "filename": filename,
        "cleaning_log": log,
    }


# ---------------------------------------------------------------- 标题识别


def _strip_markdown_decor(line: str) -> str:
    """去掉 Markdown 标题/加粗装饰，便于识别 .md 里的章节标题。"""
    cand = (line or "").strip()
    cand = re.sub(r"^#{1,6}\s*", "", cand)
    cand = re.sub(r"^>\s*", "", cand)
    changed = True
    while changed and cand:
        changed = False
        for mark in ("**", "__", "*", "_", "`"):
            if cand.startswith(mark) and cand.endswith(mark) and len(cand) > len(mark) * 2:
                cand = cand[len(mark):-len(mark)].strip()
                changed = True
                break
    return cand.strip()


def _match_heading(stripped: str) -> dict[str, Any] | None:
    """判断一行（已 strip）是否为章节标题；返回 {number, confidence, kind, title} 或 None。"""
    cand = _strip_markdown_decor(stripped)
    if not cand or len(cand) > MAX_HEADING_LEN:
        return None
    if _END_MARKER_RE.match(cand):
        return None
    if _END_PUNCT_RE.search(cand):
        return None
    m = _VOLUME_AND_CHAPTER_RE.match(cand)
    if m:
        return {
            "number": cn_to_int(m.group("num")) or None,
            "confidence": "high",
            "kind": "volume_chapter",
            "title": cand,
        }
    if _VOLUME_ONLY_RE.match(cand):
        return {"number": None, "confidence": "high", "kind": "volume", "title": cand}
    m = _CHAPTER_RE.match(cand)
    if m:
        return {
            "number": cn_to_int(m.group("num")) or None,
            "confidence": "high",
            "kind": "chapter",
            "title": cand,
        }
    m = _BRACKET_CHAPTER_RE.match(cand)
    if m:
        return {
            "number": cn_to_int(m.group("num")) or None,
            "confidence": "high",
            "kind": "bracket_chapter",
            "title": cand,
        }
    m = _SPECIAL_CHAPTER_RE.match(cand)
    if m:
        return {"number": None, "confidence": "high", "kind": "special", "title": cand}
    m = _EN_CHAPTER_RE.match(cand)
    if m:
        return {
            "number": int(m.group("num")),
            "confidence": "high",
            "kind": "english",
            "title": cand,
        }
    m = _LOW_CHAPTER_RE.match(cand)
    if m:
        return {
            "number": cn_to_int(m.group("num")) or None,
            "confidence": "low",
            "kind": "low_confidence",
            "title": cand,
        }
    return None


def _dn(n: int) -> str:
    return "一二三四五六七八九十"[n - 1] if 1 <= n <= 10 else str(n)


def _collect_headings(source: str) -> tuple[list[dict[str, Any]], list[str]]:
    """扫描行首标题，返回 (headings, volume_lines)。"""
    headings: list[dict[str, Any]] = []
    volumes: list[str] = []
    offset = 0
    for line in source.splitlines(keepends=True):
        stripped = line.strip()
        info = _match_heading(stripped) if stripped else None
        if info is not None:
            if info["kind"] == "volume":
                volumes.append(str(info.get("title") or stripped))
            else:
                headings.append(
                    {
                        "title": str(info.get("title") or stripped)[:MAX_SUPPORTED_TITLE],
                        "number": info["number"],
                        "confidence": info["confidence"],
                        "kind": info["kind"],
                        "start": offset,
                        "line_end": offset + len(line),
                        "end": offset + len(line),
                    }
                )
        offset += len(line)
    return headings, volumes


def _discard_toc_headings(source: str, headings: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], int]:
    """丢弃开头连续标题行的目录页：连续 >= 5 个标题之间只有空白。"""
    if len(headings) < TOC_MIN_CONSECUTIVE:
        return headings, 0
    run = 1
    for i in range(1, len(headings)):
        gap = source[headings[i - 1]["line_end"] : headings[i]["start"]]
        if gap.strip():
            break
        run += 1
    if run >= TOC_MIN_CONSECUTIVE and run == len(headings):
        return [], run
    if run >= TOC_MIN_CONSECUTIVE:
        return headings[run:], run
    return headings, 0


def _downgrade(confidence: str) -> str:
    return {"high": "medium", "medium": "low", "low": "low"}.get(confidence, "low")


def _budget_for(settings: Any) -> int:
    from app.services.series.script_submission_service import chars_budget

    return chars_budget(settings)


def _over_budget_suggestion(text: str, settings: Any) -> dict[str, Any]:
    from app.services.series.script_submission_service import plan_split

    try:
        plan = plan_split(text, settings=settings)
    except Exception:  # noqa: BLE001 - 估算失败不影响切章
        return {"over_budget": False, "suggested_segments": 0}
    if plan.get("ok") is False and plan.get("code") == "llm_input_too_long":
        count = int(plan.get("segment_count") or 2)
        return {"over_budget": True, "suggested_segments": max(2, count)}
    if plan.get("segment_count") and int(plan["segment_count"]) > 1:
        return {"over_budget": True, "suggested_segments": int(plan["segment_count"])}
    return {"over_budget": False, "suggested_segments": 0}


def _build_chapters_from_headings(
    source: str,
    headings: list[dict[str, Any]],
    settings: Any,
    *,
    prepend_preamble: bool,
) -> list[dict[str, Any]]:
    chapters: list[dict[str, Any]] = []
    first_start = 0 if prepend_preamble else headings[0]["start"]
    for i, h in enumerate(headings):
        start = first_start if i == 0 else h["start"]
        end = headings[i + 1]["start"] if i + 1 < len(headings) else len(source)
        chunk = source[start:end]
        body = source[h["line_end"] : end]
        chapters.append(
            {
                "title": h["title"],
                "number": h["number"],
                "heading": h["title"],
                "text": chunk,
                "body": body,
                "char_count": len(body),
                "start_offset": start,
                "end_offset": end,
                "confidence": h["confidence"],
                "kind": h["kind"],
                "suggest_merge": False,
                "over_budget": False,
                "suggested_segments": 0,
                "warnings": [],
            }
        )
    return chapters


def _fallback_top_lines(source: str) -> list[dict[str, Any]]:
    """无标准标题时试顶格短行（非缩进、1-20 字、非句末标点）。

    Markdown 标题行（# 开头）不参与兜底；剧本类内容（场景标记 >= 3）不按顶格
    短行切分，避免把「场景/镜头/对白」短行切出几十个假章节。
    """
    script_scene_markers = sum(
        1
        for line in source.splitlines()
        if re.match(r"^\s*(?:场景|场次|第\s*[0-9一二三四五六七八九十]+\s*场)", line)
    )
    if script_scene_markers >= SCENE_MARKERS_MIN:
        return []
    headings: list[dict[str, Any]] = []
    offset = 0
    for line in source.splitlines(keepends=True):
        stripped = line.strip()
        if stripped.startswith("#"):
            offset += len(line)
            continue
        if (
            stripped
            and line[:1] not in (" ", "\t")
            and 1 <= len(stripped) <= 20
            and not _END_PUNCT_RE.search(stripped)
            and not re.search(r"[。！？!?，,；;：:]", stripped)
        ):
            headings.append(
                {
                    "title": stripped[:MAX_SUPPORTED_TITLE],
                    "number": None,
                    "confidence": "low",
                    "kind": "top_line",
                    "start": offset,
                    "line_end": offset + len(line),
                    "end": offset + len(line),
                }
            )
        offset += len(line)
    if len(headings) < FALLBACK_MIN_HEADINGS:
        return []
    return headings


def _budget_split_chapters(source: str, settings: Any) -> list[dict[str, Any]]:
    budget = _budget_for(settings)
    if budget <= 0:
        budget = 6000
    from app.services.script_chunker import split_text_by_blocks

    blocks = split_text_by_blocks(source, budget)
    chapters: list[dict[str, Any]] = []
    offset = 0
    for i, block in enumerate(blocks):
        start = source.find(block, offset) if block else offset
        if start < 0:
            start = offset
        end = start + len(block)
        offset = end
        chapters.append(
            {
                "title": f"第{_dn(i + 1)}章",
                "number": i + 1,
                "heading": "",
                "text": block,
                "body": block,
                "char_count": len(block),
                "start_offset": start,
                "end_offset": end,
                "confidence": "low",
                "kind": "budget",
                "suggest_merge": False,
                "over_budget": False,
                "suggested_segments": 0,
                "warnings": [],
            }
        )
    return chapters


def split_chapters(
    text: str, rule: str = "auto", *, settings: Any = None
) -> dict[str, Any]:
    """切章预览（只读）：返回章节列表、置信度、警告与清洗日志。"""
    source, clean_log = clean_text(text or "")
    settings = settings or get_settings()
    if not source.strip():
        return {
            "split_rule": rule,
            "total_chars": 0,
            "chapter_count": 0,
            "chapters": [],
            "warnings": [{"code": "empty_text", "message": "正文为空，无法切章"}],
            "cleaning_log": clean_log,
        }

    global_warnings: list[dict[str, Any]] = []
    headings: list[dict[str, Any]] = []
    preamble_kept = True
    toc_dropped = 0

    if rule != "budget":
        headings, volumes = _collect_headings(source)
        if volumes:
            global_warnings.append(
                {
                    "code": "volume_hierarchy",
                    "message": f"识别到 {len(volumes)} 个卷标题，卷作为层级不单独成集",
                    "volumes": volumes[:20],
                }
            )
        headings, toc_dropped = _discard_toc_headings(source, headings)
        if toc_dropped:
            global_warnings.append(
                {
                    "code": "toc_discarded",
                    "message": f"开头连续 {toc_dropped} 行标题视为目录页，已整体丢弃",
                    "count": toc_dropped,
                }
            )
            preamble_kept = False
        if not headings and rule == "auto" and not toc_dropped:
            fallback = _fallback_top_lines(source)
            if fallback:
                headings = fallback
                preamble_kept = False
                global_warnings.append(
                    {
                        "code": "fallback_top_lines",
                        "message": f"未识别到标准章节标题，按顶格短行切出 {len(fallback)} 章（低置信度）",
                    }
                )

    if headings:
        chapters = _build_chapters_from_headings(
            source, headings, settings, prepend_preamble=preamble_kept
        )
    else:
        chapters = _budget_split_chapters(source, settings)
        global_warnings.append(
            {
                "code": "budget_split",
                "message": f"未识别到章节标题，已按模型预算切分为 {len(chapters)} 章（低置信度）",
            }
        )

    # ---- 章号单调 / 重复 / 跳变 + 相邻标题间距 ----
    prev_number: int | None = None
    for i, ch in enumerate(chapters):
        warnings: list[dict[str, Any]] = []
        if i > 0:
            prev = chapters[i - 1]
            gap_text = source[prev["end_offset"] : ch["start_offset"]]
            gap_len = len(re.sub(r"\s+", "", gap_text))
            if gap_len < SHORT_GAP_CHARS and ch["kind"] not in ("budget", "top_line"):
                warnings.append(
                    {
                        "code": "short_gap",
                        "message": f"与上一章间距仅 {gap_len} 字（< {SHORT_GAP_CHARS}），建议合并",
                    }
                )
                ch["suggest_merge"] = True
                ch["confidence"] = _downgrade(ch["confidence"])
        number = ch.get("number")
        if number is not None and prev_number is not None:
            if number == prev_number:
                warnings.append(
                    {
                        "code": "duplicate_number",
                        "message": f"章号重复：{number}",
                    }
                )
                ch["confidence"] = _downgrade(ch["confidence"])
            elif number < prev_number:
                warnings.append(
                    {
                        "code": "non_monotonic",
                        "message": f"章号非单调：{prev_number} → {number}",
                    }
                )
                ch["confidence"] = _downgrade(ch["confidence"])
            elif number - prev_number > 1:
                warnings.append(
                    {
                        "code": "number_jump",
                        "message": f"章号跳变：{prev_number} → {number}",
                    }
                )
                ch["confidence"] = _downgrade(ch["confidence"])
        if ch.get("kind") == "low_confidence":
            warnings.append(
                {
                    "code": "low_confidence_heading",
                    "message": "标题缺少「章」字，已按低置信度识别",
                }
            )
        if number is not None:
            prev_number = number
        ch["index"] = i
        ch["warnings"] = warnings

        # 单章超预算：给拆集建议，不静默截断
        over = _over_budget_suggestion(ch["text"], settings)
        if over["over_budget"]:
            ch["over_budget"] = True
            ch["suggested_segments"] = over["suggested_segments"]
            ch["warnings"].append(
                {
                    "code": "over_budget",
                    "message": (
                        f"本章超过生成预算，建议拆成 {over['suggested_segments']} 集"
                    ),
                    "suggested_segments": over["suggested_segments"],
                }
            )

    return {
        "split_rule": rule,
        "total_chars": len(source),
        "chapter_count": len(chapters),
        "chapters": chapters,
        "warnings": global_warnings,
        "cleaning_log": clean_log,
    }


# ---------------------------------------------------------------- 内容类型识别


def _classify_by_rules(text: str) -> dict[str, Any]:
    source = text or ""
    lines = [ln.strip() for ln in source.splitlines() if ln.strip()]
    if not lines:
        return {"kind": "novel", "gray": False, "stats": {}}
    scene_markers = 0
    for ln in lines:
        if SECTION_LINE_RE.match(ln) or re.match(r"^\s*(场景|场次|第\s*[0-9一二三四五六七八九十]+\s*场)", ln):
            scene_markers += 1
    # 复用 script_writing 的对白正则口径（排除保留前缀见 P4；这里先排除「造型」）
    dialogue_lines = 0
    for ln in lines:
        m = re.match(
            r"^\s*([\u4e00-\u9fa5A-Za-z][\u4e00-\u9fa5A-Za-z0-9_·]{0,9})\s*[:：]\s*(.+?)\s*$",
            ln,
        )
        if m and m.group(1) not in ("造型", "场次", "场景", "旁白"):
            dialogue_lines += 1
    dialogue_ratio = dialogue_lines / len(lines)
    outline_lines = 0
    for ln in lines:
        if _LIST_PREFIX_RE.match(ln):
            outline_lines += 1
            continue
        # 短句大纲：短且不是以句末标点结尾的叙述句，也排除章节标题行
        if (
            len(ln) <= 20
            and not _END_PUNCT_RE.search(ln)
            and _match_heading(ln) is None
        ):
            outline_lines += 1
    outline_ratio = outline_lines / len(lines)
    stats = {
        "line_count": len(lines),
        "scene_markers": scene_markers,
        "dialogue_ratio": round(dialogue_ratio, 3),
        "outline_ratio": round(outline_ratio, 3),
    }
    if scene_markers >= SCENE_MARKERS_MIN or dialogue_ratio > DIALOGUE_RATIO_SCRIPT:
        return {"kind": "script", "gray": False, "stats": stats}
    if outline_ratio > OUTLINE_RATIO_MIN and dialogue_ratio < DIALOGUE_RATIO_OUTLINE_MAX:
        return {"kind": "outline", "gray": False, "stats": stats}
    if GRAY_DIALOGUE_MIN <= dialogue_ratio <= GRAY_DIALOGUE_MAX:
        return {"kind": "novel", "gray": True, "stats": stats}
    return {"kind": "novel", "gray": False, "stats": stats}


def classify_content(text: str, *, allow_llm: bool = True) -> str:
    """识别章节内容类型：script / outline / novel（灰区可交 LLM 判别）。"""
    ruled = _classify_by_rules(text)
    if not ruled["gray"] or not allow_llm:
        return ruled["kind"]
    from app.integrations.llm import LLMClient, LLMError

    try:
        client = LLMClient()
        raw = client.chat_json(
            "你负责判断文本类型。只输出 JSON：{\"kind\":\"novel|outline|script\"}。"
            "script=带场次与人物台词的标准剧本；outline=分点/短句大纲；否则 novel。",
            (text or "")[:3000],
        )
        kind = str(raw.get("kind") or "").strip().lower()
        if kind in ("novel", "outline", "script"):
            return kind
    except (LLMError, Exception):  # noqa: BLE001 - 判别失败保守回退小说正文
        pass
    return ruled["kind"]


# ---------------------------------------------------------------- 落库


def _write_raw_text(series_id: str, batch_id: str, raw_text: str) -> str:
    """原文落文件（不入库大字段），返回可存储的相对路径。"""
    media_dir = Path(get_settings().media_dir)
    target = media_dir / "series_novel_imports" / series_id / f"{batch_id}.txt"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(raw_text, encoding="utf-8")
    try:
        return str(target.relative_to(Path.cwd())).replace("\\", "/")
    except ValueError:
        return str(target).replace("\\", "/")


def _append_episode_number(db: Session, series_id: str) -> int:
    from app.services.series.episode_service import next_episode_number

    return next_episode_number(db, series_id)


def _new_chapter_episode(
    *,
    series_id: str,
    number: int,
    title: str,
    text: str,
    source_kind: str,
    content_kind: str | None,
    import_batch_id: str | None,
) -> SeriesEpisode:
    now = _now()
    return SeriesEpisode(
        id=ids.series_episode_id(),
        series_id=series_id,
        episode_number=number,
        title=title[:200] if title else None,
        chapter_title=title[:200] if title else None,
        chapter_text=text,
        chapter_hash=content_hash(text),
        source_kind=source_kind,
        content_kind=content_kind,
        generation_status="not_started",
        generation_round=0,
        generation_report=None,
        is_stale=False,
        stale_reason=None,
        import_batch_id=import_batch_id,
        script_status="draft",
        production_status="not_started",
        continuity_status="not_checked",
        narrative_status="not_submitted",
        knowledge_status="knowledge_not_started",
        mainline_id="main",
        created_at=now,
        updated_at=now,
    )


def import_chapters(
    db: Session,
    series: Series,
    preview_edits: list[dict[str, Any]],
    batch: dict[str, Any] | SeriesImportBatch | None = None,
) -> dict[str, Any]:
    """按用户确认后的切章结果建集：只追加到系列末尾，绝不插入中间。"""
    if series.status != "active":
        raise errors.series_archived()
    chapters = [c for c in (preview_edits or []) if str(c.get("text") or "").strip()]
    if not chapters:
        raise errors.invalid_request("没有可导入的章节")

    batch_id = ids.series_import_batch_id()
    batch_info = batch if isinstance(batch, dict) else {}
    raw_text = batch_info.get("raw_text")
    raw_text_path = batch_info.get("raw_text_path")
    if raw_text:
        raw_text_path = _write_raw_text(series.id, batch_id, str(raw_text))
    batch_row = SeriesImportBatch(
        id=batch_id,
        series_id=series.id,
        filename=(batch_info.get("filename") or None),
        raw_text_path=raw_text_path,
        encoding=batch_info.get("encoding"),
        split_rule=batch_info.get("split_rule"),
        chapter_count=len(chapters),
        status="imported",
        created_at=_now(),
    )
    db.add(batch_row)
    db.flush()

    start_number = _append_episode_number(db, series.id)
    created: list[SeriesEpisode] = []
    for i, chapter in enumerate(chapters):
        title = str(chapter.get("title") or f"第{_dn(i + 1)}章").strip()
        text = str(chapter.get("text") or "")
        kind = chapter.get("content_kind") or classify_content(text)
        episode = _new_chapter_episode(
            series_id=series.id,
            number=start_number + i,
            title=title,
            text=text,
            source_kind=str(chapter.get("source_kind") or "import"),
            content_kind=kind if kind in ("novel", "outline", "script") else "novel",
            import_batch_id=batch_id,
        )
        db.add(episode)
        created.append(episode)
    series.updated_at = _now()
    db.commit()
    for ep in created:
        db.refresh(ep)
    _auto_enqueue_extraction(db, series, created)
    return {"batch_id": batch_id, "episodes": created}


def create_manual_chapter(
    db: Session,
    series: Series,
    title: str,
    text: str,
    *,
    content_kind: str | None = None,
) -> SeriesEpisode:
    """手写一集（正文或大纲，自动识别内容类型），只能追加到末尾。"""
    if series.status != "active":
        raise errors.series_archived()
    cleaned, _ = clean_text(text or "")
    if not cleaned.strip():
        raise errors.invalid_request("章节正文不能为空")
    display_title = (title or "").strip()[:200] or f"第{_dn(_append_episode_number(db, series.id))}章"
    kind = content_kind or classify_content(cleaned)
    if kind not in ("novel", "outline", "script"):
        kind = "novel"
    number = _append_episode_number(db, series.id)
    episode = _new_chapter_episode(
        series_id=series.id,
        number=number,
        title=display_title,
        text=cleaned,
        source_kind="manual",
        content_kind=kind,
        import_batch_id=None,
    )
    db.add(episode)
    series.updated_at = _now()
    db.commit()
    db.refresh(episode)
    _auto_enqueue_extraction(db, series, [episode])
    return episode


def update_chapter(
    db: Session,
    episode: SeriesEpisode,
    *,
    title: str | None = None,
    text: str | None = None,
) -> tuple[SeriesEpisode, list[str]]:
    """修改章节标题或原文：返回 (episode, stale_affected episode ids)。

    章节路径才让后续集过期；具体传播在 P5 stale 服务，这里先返回受影响范围。
    """
    now = _now()
    hash_changed = False
    if title is not None:
        episode.chapter_title = title.strip()[:200] or None
        episode.title = episode.chapter_title
    if text is not None:
        cleaned, _ = clean_text(text)
        if not cleaned.strip():
            raise errors.invalid_request("章节正文不能为空")
        new_hash = content_hash(cleaned)
        if new_hash != (episode.chapter_hash or content_hash(episode.chapter_text or "")):
            hash_changed = True
        episode.chapter_text = cleaned
        episode.chapter_hash = new_hash
        episode.content_kind = episode.content_kind or "novel"
    episode.updated_at = now
    db.flush()
    affected: list[str] = []
    if text is not None and hash_changed:
        # 原文已改，旧实体提取快照不再有效（历史快照无哈希时靠该标记触发重提取）
        if isinstance(episode.entity_extraction, dict) and episode.entity_extraction:
            episode.entity_extraction = {
                **episode.entity_extraction,
                "chapter_changed": True,
            }
            db.flush()
        from app.services.series import stale_service

        result = stale_service.mark_downstream_stale(
            db,
            episode.series_id,
            "章节原文已修改",
            from_episode=episode,
            commit=False,
        )
        affected = result["affected"]
    db.commit()
    db.refresh(episode)
    if text is not None and hash_changed:
        series = db.get(Series, episode.series_id)
        if series is not None:
            _auto_enqueue_extraction(db, series, [episode])
    return episode, affected


def _auto_enqueue_extraction(
    db: Session, series: Series, episodes: list[SeriesEpisode]
) -> None:
    """章节写入后自动入队实体提取（失败不阻断章节写入）。"""
    try:
        from app.services.series import entity_extraction_service

        entity_extraction_service.enqueue_entity_extraction(db, series, episodes)
    except Exception:  # noqa: BLE001 - 自动提取失败可由前端重试/后续章节触发
        db.rollback()
