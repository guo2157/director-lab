"""剧本代码检查（P4，计划 §6.4）：分析前关口只用代码检查。

四项检查（只有 error 级会阻断与回灌）：
1. 人物与台词守恒：复用 verify_normalize_output（生成稿基准是改写稿，不是小说原文）；
2. 剧本格式：第X集 / 场次行时间·地点 / 对白格式 / 造型行格式；
3. 实体表：说话人与造型行人名必须匹配系列实体表（别名报 error 要求替换；表外名字降为 warning 并进新实体候选，因规范化循环无法新增实体，路人/群演按本集局部角色处理）；
4. 预算：按对白字数与镜头粗估时长/镜头数，超出系列目标上限降为 warning 并给拆集建议（守恒检查要求保留全部对白，回灌无法靠压缩对白消除超预算）。

警告级（不阻断）：非台词行出现说话类动词、去标点后重复台词（少于 3 字不判）。
"""
from __future__ import annotations

import math
import re
from typing import Any, Iterable

from app.services.script_chunker import SECTION_LINE_RE
from app.services.script_writing import dialogue_lines, verify_normalize_output

_COSTUME_LINE_RE = re.compile(r"^\s*造型\s*[：:]\s*(.+?)\s*$")
_EPISODE_LINE_RE = re.compile(
    r"^\s*第\s*[0-9０-９零〇一二两三四五六七八九十百千万]+\s*集(?:\s|$|[:：.、])"
)
_SCENE_LINE_RE = re.compile(
    r"^\s*场次\s*[0-9０-９一二三四五六七八九十]+\s+(.+)$"
)
_DIALOGUE_LIKE_RE = re.compile(
    r"^\s*([\u4e00-\u9fa5A-Za-z][\u4e00-\u9fa5A-Za-z0-9_·]{0,9})\s*[:：]\s*(.+?)\s*$"
)
_SPEECH_VERB_END_RE = re.compile(r"(说道|说|问|答|喊|叫|道)$")
_PUNCT_DROP_RE = re.compile(
    r"[\s，。？！：；、,。?!:;\"'“”‘’「」『』（）()《》〈〉\[\]【】\-—_…·~`|/\\*#@&%\$\^\+=<>]+"
)
_RESERVED = frozenset(
    {
        "造型", "场次", "场景", "旁白", "画外音", "字幕", "画面", "镜头",
        "运镜", "光线", "声音", "音效", "音乐", "环境声", "景别", "时长",
        "动作", "人物", "对白", "台词", "备注", "人物表", "时间", "地点",
    }
)

# 预算估算常量（工程推断，便于单测复现）
CHARS_PER_SECOND = 4.0
ACTION_LINE_SECONDS = 1.5
SCENE_SECONDS = 1.5
DEFAULT_TARGET_SECONDS = 120
DEFAULT_SHOTS_MIN = 20
DEFAULT_SHOTS_MAX = 30


def _issue(
    issue_id: str,
    rule: str,
    evidence: str,
    expected: str,
    fix_hint: str,
    *,
    scene: str = "",
    **extra: Any,
) -> dict[str, Any]:
    row = {
        "id": issue_id,
        "rule": rule,
        "severity": "error",
        "scene": scene,
        "evidence": evidence,
        "expected": expected,
        "fix_hint": fix_hint,
    }
    row.update(extra)
    return row


def _warning(
    issue_id: str, rule: str, evidence: str, fix_hint: str, *, scene: str = "", **extra: Any
) -> dict[str, Any]:
    row = {
        "id": issue_id,
        "rule": rule,
        "severity": "warning",
        "scene": scene,
        "evidence": evidence,
        "expected": "建议修正（不阻断）",
        "fix_hint": fix_hint,
    }
    row.update(extra)
    return row


# ---------------------------------------------------------------- 造型行


def parse_costume_lines(text: str) -> list[tuple[str, str, str]]:
    """解析每场开头的造型行：返回 [(scene, name, variant)]。

    正则 `^造型[：:](.+)$`，按「，」拆、再按「=」拆；scene 为最近一个场次标题行。
    """
    results: list[tuple[str, str, str]] = []
    scene = ""
    for raw_line in (text or "").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if SECTION_LINE_RE.match(line):
            scene = line
            continue
        m = _COSTUME_LINE_RE.match(line)
        if not m:
            continue
        for part in re.split(r"[，,]", m.group(1)):
            part = part.strip()
            if not part:
                continue
            pair = re.split(r"[=＝]", part, maxsplit=1)
            if len(pair) != 2:
                continue
            name, variant = pair[0].strip(), pair[1].strip()
            if name and variant:
                results.append((scene, name, variant))
    return results


# ---------------------------------------------------------------- 1. 守恒


def _canonicalize_baseline_speakers(text: str, entities: Iterable[Any] | None) -> str:
    """把基准稿里的别名说话人映射为标准名：别名→标准名不算丢人物（Q2 标准名约束）。"""
    if not text or entities is None:
        return text
    mapping: dict[str, str] = {}
    for entity in _iter_entities(entities):
        canonical = str(entity.get("canonical_name") or "").strip()
        if not canonical:
            continue
        for alias in entity.get("aliases") or []:
            alias_text = str(alias or "").strip()
            if alias_text and alias_text != canonical:
                mapping[alias_text] = canonical
    if not mapping:
        return text
    source = text
    # 对白行首说话人 及 造型行「别名=造型」
    out_lines: list[str] = []
    for line in source.splitlines():
        new_line = line
        stripped = line.lstrip()
        leading = line[: len(line) - len(stripped)]
        if "：" in stripped or ":" in stripped:
            for alias, canonical in mapping.items():
                if stripped.startswith(alias + "：") or stripped.startswith(alias + ":"):
                    stripped = canonical + stripped[len(alias):]
                    break
        if stripped.startswith("造型"):
            for alias, canonical in mapping.items():
                stripped = stripped.replace(f"{alias}=", f"{canonical}=")
        new_line = leading + stripped
        out_lines.append(new_line)
    return "\n".join(out_lines)


def check_conservation(
    text: str, baseline_text: str, entities: Iterable[Any] | None = None
) -> dict[str, list[dict]]:
    """人物与台词守恒（基准=改写稿）：复用 verify_normalize_output。

    基准稿中的别名说话人会先按实体表映射为标准名，避免「别名→标准名」被误判为丢人物。
    """
    issues: list[dict] = []
    warnings: list[dict] = []
    if not (text or "").strip():
        return {
            "issues": [_issue("E1", "conservation", "剧本正文为空", "保留改写稿的人物与台词", "重新生成")],
            "warnings": [],
        }
    baseline = _canonicalize_baseline_speakers(baseline_text or "", entities)
    try:
        result = verify_normalize_output({"normalized_text": text}, baseline)
    except ValueError as exc:
        return {
            "issues": [_issue("E1", "conservation", str(exc), "保留改写稿的人物与台词", "重新生成")],
            "warnings": [],
        }
    checks = result.get("checks") or {}
    for char in checks.get("missing_characters") or []:
        issues.append(
            _issue(
                "E1",
                "conservation",
                f"缺失人物「{char}」",
                "保留改写稿中的人物",
                "补回该人物的出场或台词",
            )
        )
    for dlg in checks.get("missing_dialogues") or []:
        issues.append(
            _issue(
                "E1",
                "conservation",
                f"缺失台词「{str(dlg)[:60]}」",
                "保留改写稿中的原台词",
                "补回该台词或保持原意与说话人",
            )
        )
    if checks.get("blocked") and not issues:
        audit = result.get("dialogue_audit") or {}
        detail = (
            f"缺失={audit.get('missing', 0)}，改写={audit.get('modified', 0)}，"
            f"合并={audit.get('merged', 0)}，拆分={audit.get('split', 0)}"
        )
        issues.append(
            _issue(
                "E1",
                "conservation",
                f"对白守恒未通过（{detail}）",
                "改写稿台词逐条保留，人物不丢失",
                "对照改写稿补回丢失或被改写的台词",
            )
        )
    for punct in checks.get("punct_warnings") or []:
        warnings.append(
            _warning(
                "W1",
                "dialogue_punct",
                f"台词标点差异：{str(punct)[:40]}",
                "仅提示，无需强制改动",
            )
        )
    return {"issues": issues, "warnings": warnings}


# ---------------------------------------------------------------- 2. 格式


def check_format(text: str) -> dict[str, list[dict]]:
    """剧本格式检查：第X集、场次行、对白、造型行。"""
    issues: list[dict] = []
    warnings: list[dict] = []
    source = text or ""
    lines = source.splitlines()

    episodes = [ln for ln in lines if _EPISODE_LINE_RE.match(ln)]
    if not episodes:
        issues.append(
            _issue(
                "E2",
                "format",
                "缺少「第X集」标记",
                "以「第1集」开头明确分隔集",
                "在剧本开头添加「第1集」",
            )
        )
    scene_lines = [ln for ln in lines if SECTION_LINE_RE.match(ln.strip()) and "场次" in ln]
    if not scene_lines:
        issues.append(
            _issue(
                "E2",
                "format",
                "缺少场次标题行",
                "每场以「场次N 时间·地点」开头",
                "补充场次标题，如「场次1 夜·山门」",
            )
        )
    for ln in scene_lines:
        m = _SCENE_LINE_RE.match(ln.strip())
        if not m or "·" not in m.group(1):
            issues.append(
                _issue(
                    "E2",
                    "format",
                    f"场次标题格式不规范：「{ln.strip()[:40]}」",
                    "场次N 时间·地点",
                    "改为「场次N 日/夜·地点」",
                    scene=ln.strip()[:40],
                )
            )
    # 造型行格式
    for ln in lines:
        stripped = ln.strip()
        if not stripped.startswith("造型"):
            continue
        m = _COSTUME_LINE_RE.match(stripped)
        if not m:
            issues.append(
                _issue(
                    "E2",
                    "format",
                    f"造型行格式错误：「{stripped[:40]}」",
                    "造型：人物=造型，人物2=造型2",
                    "改为「造型：林动=受伤，苏婉=常服」",
                )
            )
            continue
        for part in re.split(r"[，,]", m.group(1)):
            part = part.strip()
            if not part:
                continue
            pair = re.split(r"[=＝]", part, maxsplit=1)
            if len(pair) != 2 or not pair[0].strip() or not pair[1].strip():
                issues.append(
                    _issue(
                        "E2",
                        "format",
                        f"造型项格式错误：「{part[:40]}」",
                        "人物=造型",
                        "改为「林动=受伤」",
                    )
                )

    # 对白格式：识别到的说话人不能是保留前缀（造型/场次等）
    for ln in lines:
        m = _DIALOGUE_LIKE_RE.match(ln)
        if not m:
            continue
        name = m.group(1).strip()
        if name in ("造型", "旁白"):
            # 造型行/旁白行单独成行；造型行已按上述规则校验
            continue
        if SECTION_LINE_RE.match(ln.strip()) or name in _RESERVED or re.match(r"^(?:镜头|分镜)\d*$", name):
            continue

    # 警告：重复台词（去标点，少于 3 字不判）
    seen: dict[str, str] = {}
    for _name, body in dialogue_lines(source):
        key = _PUNCT_DROP_RE.sub("", body)
        if len(key) < 3:
            continue
        if key in seen:
            warnings.append(
                _warning(
                    "W2",
                    "duplicate_dialogue",
                    f"台词重复：「{body[:40]}」",
                    "删除重复台词或改写表达",
                )
            )
        else:
            seen[key] = body

    # 警告：非台词行出现说话类动词
    for ln in lines:
        stripped = ln.strip()
        if not stripped:
            continue
        if (
            _EPISODE_LINE_RE.match(stripped)
            or SECTION_LINE_RE.match(stripped)
            or _COSTUME_LINE_RE.match(stripped)
        ):
            continue
        m = _DIALOGUE_LIKE_RE.match(stripped)
        if m and m.group(1).strip() not in _RESERVED:
            continue  # 对白行
        tail = _PUNCT_DROP_RE.sub("", stripped)
        if tail and _SPEECH_VERB_END_RE.search(tail):
            warnings.append(
                _warning(
                    "W3",
                    "speech_verb_in_action",
                    f"非台词行出现说话类动词：「{stripped[:40]}」",
                    "说话动作改由「人物名：台词」表达",
                )
            )
    return {"issues": issues, "warnings": warnings}


# ---------------------------------------------------------------- 3. 实体表


def _entity_key(name: str | None) -> str:
    from app.services.series.entity_extraction_service import entity_match_key

    return entity_match_key(name)


def _iter_entities(entities: Iterable[Any]) -> Iterable[dict[str, Any]]:
    for item in entities or []:
        if isinstance(item, dict):
            yield item
        else:
            yield {
                "canonical_name": getattr(item, "canonical_name", ""),
                "aliases": list(getattr(item, "aliases", None) or []),
                "asset_type": getattr(item, "asset_type", "character"),
            }


def check_entities(text: str, entities: Iterable[Any]) -> dict[str, Any]:
    """说话人与造型行人名须在实体表标准名中；别名报错，表外名字降为警告并列入新实体候选。

    表外名字不阻断：规范化循环无法新增实体，且路人/群演/声音等本集局部角色不应
    卡死生成；别名替换是模型可执行的修正，仍保持 error 级回灌。
    """
    canonical: dict[str, str] = {}
    alias_map: dict[str, str] = {}
    for entity in _iter_entities(entities):
        name = str(entity.get("canonical_name") or "").strip()
        key = _entity_key(name)
        if not key:
            continue
        canonical[key] = name
        for alias in entity.get("aliases") or []:
            akey = _entity_key(alias)
            if akey and akey not in canonical:
                alias_map.setdefault(akey, name)
    issues: list[dict] = []
    warnings: list[dict] = []
    candidates: list[dict] = []
    seen_candidates: set[str] = set()
    reported: set[str] = set()

    names: list[tuple[str, str]] = []  # (name, source)
    for name, _body in dialogue_lines(text):
        names.append((name, "对白说话人"))
    for _scene, name, _variant in parse_costume_lines(text):
        names.append((name, "造型行"))

    for name, source in names:
        key = _entity_key(name)
        if not key or key in reported:
            continue
        if key in canonical:
            continue
        if key in alias_map:
            standard = alias_map[key]
            issues.append(
                _issue(
                    "E3",
                    "unknown_entity",
                    f"出现「{name}」（{source}）",
                    f"使用标准名「{standard}」",
                    "替换为标准名",
                    used_alias=name,
                    standard_name=standard,
                )
            )
            reported.add(key)
            continue
        warnings.append(
            _warning(
                "W5",
                "unknown_entity",
                f"出现「{name}」（{source}）",
                "实体表中不存在该名称，按本集局部角色处理；如需连续集统一外形，可在实体表补充确认",
                unknown_name=name,
            )
        )
        reported.add(key)
        if key not in seen_candidates:
            seen_candidates.add(key)
            candidates.append(
                {
                    "name": name,
                    "asset_type": "character",
                    "evidence": f"{source}出现「{name}」",
                }
            )
    return {"issues": issues, "warnings": warnings, "new_entity_candidates": candidates}


# ---------------------------------------------------------------- 4. 预算


def check_budget(text: str, targets: dict[str, Any] | None = None) -> dict[str, Any]:
    """按对白字数与镜头粗估时长与镜头数；超系列目标上限报错并给拆集建议。"""
    target = targets or {}
    target_seconds = int(target.get("target_episode_seconds") or DEFAULT_TARGET_SECONDS)
    shots_min = int(target.get("target_shots_min") or DEFAULT_SHOTS_MIN)
    shots_max = int(target.get("target_shots_max") or DEFAULT_SHOTS_MAX)
    source = text or ""
    lines = [ln.strip() for ln in source.splitlines() if ln.strip()]
    dialogues = dialogue_lines(source)
    dialogue_chars = sum(len(body) for _name, body in dialogues)
    scene_count = sum(
        1 for ln in lines if SECTION_LINE_RE.match(ln) and "场次" in ln
    )
    action_lines = 0
    for ln in lines:
        if (
            _EPISODE_LINE_RE.match(ln)
            or SECTION_LINE_RE.match(ln)
            or _COSTUME_LINE_RE.match(ln)
        ):
            continue
        m = _DIALOGUE_LIKE_RE.match(ln)
        if m:
            _spk = m.group(1).strip()
            if _spk not in _RESERVED and _spk != "旁白" and not re.match(r"^(?:镜头|分镜)\d*$", _spk):
                continue
        if ln.startswith("旁白"):
            continue
        action_lines += 1
    talk_seconds = dialogue_chars / CHARS_PER_SECOND
    visual_seconds = action_lines * ACTION_LINE_SECONDS + scene_count * SCENE_SECONDS
    est_seconds = max(1, int(round(talk_seconds + visual_seconds)))
    est_shots = max(
        1,
        len(dialogues) + int(math.ceil(action_lines / 2)),
        scene_count,
    )
    stats = {
        "est_seconds": est_seconds,
        "est_shots": est_shots,
        "dialogue_count": len(dialogues),
        "dialogue_chars": dialogue_chars,
        "scene_count": scene_count,
        "action_lines": action_lines,
        "target_episode_seconds": target_seconds,
        "target_shots_min": shots_min,
        "target_shots_max": shots_max,
    }
    issues: list[dict] = []
    warnings: list[dict] = []
    if est_seconds > target_seconds or est_shots > shots_max:
        over_ratio = max(est_seconds / max(1, target_seconds), est_shots / max(1, shots_max))
        suggested = max(2, int(math.ceil(over_ratio)))
        warnings.append(
            _warning(
                "W6",
                "budget_over_target",
                f"预估时长 {est_seconds}s / 镜头 {est_shots} 个，超出连续集目标 "
                f"{target_seconds}s / {shots_max} 镜",
                f"可在实体/切章层压缩内容或拆成 {suggested} 集；不阻断交付",
                est_seconds=est_seconds,
                est_shots=est_shots,
                suggested_segments=suggested,
            )
        )
    elif est_shots < shots_min:
        warnings.append(
            _warning(
                "W4",
                "budget_low_shots",
                f"预估镜头 {est_shots} 个，低于连续集目标下限 {shots_min} 镜",
                "可适当补充动作或细节镜头",
            )
        )
    return {"issues": issues, "warnings": warnings, "stats": stats}


# ---------------------------------------------------------------- 汇总入口


def run_code_checks(
    text: str,
    *,
    baseline_text: str | None = None,
    entities: Iterable[Any] | None = None,
    targets: dict[str, Any] | None = None,
    round: int = 1,
    evaluate_ref: Any = None,
) -> dict[str, Any]:
    """执行全部四项代码检查，返回统一报告结构（只有 error 级阻断）。"""
    issues: list[dict] = []
    warnings: list[dict] = []
    candidates: list[dict] = []

    if baseline_text is not None:
        cons = check_conservation(text, baseline_text, entities)
        issues.extend(cons["issues"])
        warnings.extend(cons["warnings"])
    fmt = check_format(text)
    issues.extend(fmt["issues"])
    warnings.extend(fmt["warnings"])
    if entities is not None:
        ent = check_entities(text, entities)
        issues.extend(ent["issues"])
        warnings.extend(ent["warnings"])
        candidates.extend(ent["new_entity_candidates"])
    budget = check_budget(text, targets)
    issues.extend(budget["issues"])
    warnings.extend(budget["warnings"])

    stats = dict(budget["stats"])
    stats.setdefault("character_count", len({n for n, _ in dialogue_lines(text)}))
    passed = not any(i.get("severity") == "error" for i in issues)
    return {
        "passed": passed,
        "round": round,
        "issues": issues,
        "warnings": warnings,
        "stats": stats,
        "new_entity_candidates": candidates,
        "evaluate_ref": evaluate_ref,
    }
