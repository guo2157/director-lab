"""资产计划提示词编译（从 asset_plan.py 拆出）。

只负责把镜头结构化事实渲染成分镜图/分镜视频提示词，不碰数据库写入；
命名与路径见 plan_naming.py，依赖绑定见 plan_dependency.py。
"""
import logging
import re

from sqlalchemy.orm import Session

from app.models.narrative import Shot

logger = logging.getLogger(__name__)

_BODY_TITLE_RE = re.compile(
    r"^\s*(任务|参考图职责|美术风格|目标画面|必须保持|允许变化|禁止|输出|单帧硬约束)\s*[:：]"
)
_BODY_STOP_RE = re.compile(r"单帧硬约束|禁止：|必须保持：|【目标状态】|目标状态|【允许变化】|输出：")
_BODY_TAG_RE = re.compile(r"【[^】]*】")


def _picture_body(shot: Shot) -> str:
    """把镜头压成「一个瞬间」的一句话画面描述。

    拼贴/分格的直接诱因就在这里：上游 shot.image_prompt 是给人读的多段模板正文
    （【本镜剧情】/【本镜动作】/【目标状态】/单帧硬约束/禁止：… 长负面清单），
    整段拼进生图提示词会让图像模型把并列的多段信息理解成多个画面。

    因此这里只用结构化事实渲染单一瞬间：首拍的**起始**动作 + 开场站位；
    不再下发 beats.end_pose、第N拍、目标状态，也不下发任何负面清单。
    """
    beats = getattr(shot, "beats", None) or []
    first = next((b for b in beats if isinstance(b, dict)), None)
    parts: list[str] = []
    if isinstance(first, dict):
        action = str(first.get("action") or "").strip()
        pose = str(first.get("start_pose") or "").strip()
        if action:
            seg = f"{action}刚开始的那一瞬间，画面定格在此刻"
            if pose:
                seg += f"，姿态为{pose}"
            parts.append(seg)
    _raw_state = getattr(shot, "start_state", None)
    state = _raw_state if isinstance(_raw_state, dict) else None
    if isinstance(state, dict):
        pos = str(state.get("position") or "").strip()
        if pos:
            parts.append(f"站位：{pos}")
    if parts:
        return "；".join(parts)
    # 兜底：优先用一句话镜头目的，其次从上游正文里只截取最靠前的画面描述
    purpose = str(getattr(shot, "shot_purpose", None) or "").strip()
    if purpose and "\n" not in purpose and len(purpose) <= 120:
        return purpose
    kept: list[str] = []
    for line in str(getattr(shot, "image_prompt", None) or "").split("\n"):
        s = _BODY_TAG_RE.sub("", line).strip()
        if not s:
            continue
        if _BODY_STOP_RE.search(s) or _BODY_TITLE_RE.match(s):
            break
        kept.append(s)
        if len("；".join(kept)) >= 120:
            break
    text = "；".join(kept)[:200]
    return text or "按本镜剧情呈现单一瞬间的画面"


def _shot_prop_names_for(shot: Shot) -> list[str]:
    """本镜涉及的道具名（结构化 ``shot.props`` 优先，提示词 @引用 兜底）。

    与 prompt_compiler._shot_props 同口径：解析阶段落库的 ``Shot.props`` 是权威来源，
    两段式改造后 LLM 不再产出 image_prompt，靠正则提取会静默丢光全部道具参考图。
    """
    from app.services.ref_inject import extract_refs

    names: list[str] = []
    raw = getattr(shot, "props", None)
    if isinstance(raw, list):
        names = [str(x).strip() for x in raw if str(x or "").strip()]
    elif isinstance(raw, str) and raw.strip():
        import json as _json
        try:
            parsed = _json.loads(raw)
        except (ValueError, TypeError):
            parsed = None
        if isinstance(parsed, list):
            names = [str(x).strip() for x in parsed if str(x or "").strip()]
        else:
            names = [x.strip() for x in raw.replace("，", ",").split(",") if x.strip()]
    if not names:
        names = extract_refs(getattr(shot, "image_prompt", None) or "")
    # 去重保序
    seen: set[str] = set()
    out: list[str] = []
    for n in names:
        if n and n not in seen:
            seen.add(n)
            out.append(n)
    return out


def _keyframe_prompt(shot: Shot, char_key: str | None, char_name: str | None,
                     scene_key: str, scene_title: str,
                     char_names: list[str] | None = None,
                     prop_names: list[str] | None = None) -> str:
    """生成分镜图提示词：包含任务/参考图职责/目标画面/必须保持/输出五个 _SECTION_RE 标准段。
    「参考图职责」段使用 <imageN> 占位，由 relabel_reference_block 按真实槽位重建；
    任务段正向定性为单帧完整画面，输出段用肯定句排除拼贴分格。

    ``char_names`` 是本镜**全部**主体角色（权威口径 shot_subject_characters）。
    2026-11-24 修复：此前只传 ``char_name``（= shot.character_id 单值），于是双人镜
    提示词写「画面中只有 X 一个人物」，而参考图槽位按权威口径注入了两个角色 ——
    提示词与槽位互相矛盾，实测 E2E prj_7717c671b15c 第 4 镜权威判定程野+林夏，
    出图只有程野、林夏根本没画；11 个镜头里 6 个双人镜全部踩中。
    """
    episode = shot.episode or 1
    seq = shot.seq or 1
    body = _picture_body(shot)
    # 主体角色：优先用权威口径传入的全量列表，未传时退回单值（兼容旧调用）
    names = [n for n in (char_names or []) if n] or ([char_name] if char_name else [])
    props = [p for p in (prop_names or []) if p]
    # 任务段：正向定性为一张完整单帧电影画面
    lines = [
        f"任务：生成第 {episode} 集第 {seq} 镜的一张完整单帧电影画面。"
        f"一个镜头、一个瞬间、一个连续空间，画面铺满整个画布。",
    ]
    # 参考图职责段（<imageN> 占位，由 relabel_reference_block 按真实槽位重建）
    ref_lines = ["参考图职责："]
    if scene_title:
        ref_lines.append(
            f"- <image1>（场景基准图）：@{scene_title} —— "
            f"仅用作背景的空间结构、地形、植被、光线方向与色调；"
            f"不要把它缩小、平铺或原样放进画面。"
        )
    # 角色槽位编号按声明顺序顺延：场景占 1，角色从 2 起
    for i, name in enumerate(names, start=2):
        ref_lines.append(
            f"- <image{i}>（角色定妆图）：@{name} —— "
            f"仅用作该角色的面部、发型、体型与服装。"
        )
    prop_base = 2 + len(names)
    for i, name in enumerate(props, start=prop_base):
        ref_lines.append(
            f"- <image{i}>（道具锚定图）：@{name} —— "
            f"仅用作该道具的形状、颜色与材质。"
        )
    lines.extend(ref_lines)
    # 目标画面段
    if body:
        lines.append(f"目标画面：在 @{scene_title} 的场景中，{body}")
    # 必须保持段
    keep_items: list[str] = []
    if names:
        if len(names) == 1:
            keep_items.append(
                f"画面中只有 {names[0]} 一个人物；面部、发型、体型、服装"
                f"与 @{names[0]} 的定妆图严格一致"
            )
        else:
            joined = "、".join(names)
            keep_items.append(
                f"画面中的人物总数必须严格等于 {len(names)} 人（{joined}），"
                f"不多不少；每个角色的面部、发型、体型、服装分别与其定妆图严格一致"
            )
    if scene_title:
        keep_items.append(
            f"场景的空间结构、光线方向与色调与 @{scene_title} 的基准图一致。"
            f"若各参考图光线不同，以场景基准图的光线为准"
        )
    if keep_items:
        lines.append("必须保持：" + "；".join(keep_items) + "。")
    # 输出段：正向肯定句优先，短排除项只做兜底（负向词不指望生效）
    lines.append(
        "输出：一张完整画面，所有内容自然连成一个整体，画面只铺满一次画布；"
        "同一个人物在画面中只出现一次，不出现分格线、边框与文字。"
    )
    return "\n".join(lines)


def compiled_asset_prompt(db: Session, asset_type: str, entity_id: str) -> str:
    """统一使用硬化模板（compile_asset_image）生成资产提示词。

    历史问题：批量出图曾用 asset_plan 内的极简拼接，而重新生成走 prompt_compiler
    的硬化模板，两条链路提示词不一致；旧实现还在编译失败时静默回退极简版，
    产出不合规提示词却无感知。现在只保留一条链路：编译失败/被阻断时显式
    抛出业务错误，由解析流程把问题报给用户，不再悄悄降级。
    """
    from app.services import errors
    from app.services.prompt_compiler import compile_asset_image

    try:
        compiled = compile_asset_image(db, asset_type, entity_id)
    except Exception as exc:  # noqa: BLE001 - 统一翻译成业务错误
        logger.error("资产提示词编译失败 asset_type=%s entity=%s: %s", asset_type, entity_id, exc)
        raise errors.AppError(
            "asset_prompt_compile_failed",
            f"{asset_type} 资产提示词编译失败（{entity_id}）：{exc}",
            422,
        ) from exc
    if compiled.blocking_issues:
        first = compiled.blocking_issues[0]
        code = first.get("code") if isinstance(first, dict) else None
        message = first.get("message") if isinstance(first, dict) else str(first)
        raise errors.AppError(
            code or "asset_prompt_blocked",
            f"{asset_type} 资产提示词无法生成：{message}",
            422,
        )
    prompt = (compiled.positive_prompt or "").strip()
    if not prompt:
        raise errors.AppError(
            "asset_prompt_empty",
            f"{asset_type} 资产提示词为空（{entity_id}），请检查实体定义",
            422,
        )
    return prompt


def _clip_prompt(shot: Shot, kf_key: str, char_key: str | None, char_name: str | None,
                 scene_key: str, scene_title: str, prev_key: str | None) -> str:
    # 仅角色/场景用 @名称 书写（解析后注入 ref_identity / ref_scene）。
    # ref_image（本镜分镜图）与 ref_prev_frame（上一镜末帧）属系统保留槽位，
    # 由执行器按镜头实际产物回填；提示词中不写 @ 引用，避免占用保留槽位。
    refs = [f"参考场景 @{scene_title}"] if scene_title else []
    if char_name:
        refs.append(f"参考角色 @{char_name}")
    head = "；".join(refs)
    body = shot.video_prompt or shot.image_prompt or ""
    return f"{head}。动作与运镜：{body}" if body else head
