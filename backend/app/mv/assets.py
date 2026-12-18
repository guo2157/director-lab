"""MV 形象资产规划：从画面风格与歌词 LLM 提取角色 / 场景 / 道具，并编译资产图提示词。

MV 无剧本、无 Character/Scene/Prop 实体，只能从画面风格与歌词演化出主体形象定义，再用
这些定义生成「角色定妆图 / 场景基准图 / 道具锚定图」，作为关键帧的参考图注入，
解决「直接文生图导致角色不一致」的问题。

- 提取在创建任务后、生成关键帧前执行；LLM 失败时兜底一个主角色 + 一个场景，
  保证关键帧至少有形象参考，不回到纯文生图。
- 网络调用在短数据库事务之外执行，本模块不访问数据库。
"""
from __future__ import annotations

import json
import logging
import re

from app.integrations.llm import LLMClient
from app.music.service import check_sensitive

logger = logging.getLogger(__name__)

MAX_CHARACTERS = 2
MAX_SCENES = 1
MAX_PROPS = 1
DEFAULT_MAX_TOKENS = 4096

_ASSET_NEGATIVE = {
    "character": (
        "多个角色，多个人物，群像，角色分身，额外人物，复杂场景背景，家具堆叠，"
        "角色被裁切，缺失头部，缺失脚部，只显示半身，身体结构错误，额外手臂，"
        "手指畸形，面部错位，肢体融合，第二个人物，背景人物，多视图，风格混杂"
    ),
    "scene": (
        "角色，人物，群众，动物，人物剪影，人物倒影，手，身体局部，剧情表演，"
        "额外场景，多个地点拼接，分屏，空间结构混乱，重复建筑，文字标牌"
    ),
    "prop": (
        "多个相同道具，多件道具合集，道具堆叠，其他道具，人物，角色，手，手臂，"
        "身体，场景背景，桌面杂物，包装盒，标签，说明文字，尺寸标尺，主体被裁切"
    ),
}

_SYSTEM_PROMPT = (
    "你是 MV 视觉设定师。根据用户给出的画面风格与歌词，提炼出这支 MV 需要锁定的视觉资产定义，"
    "用于先生成参考图、保证整支 MV 形象一致。"
    "只提取画面风格与歌词里确实存在的要素，不要凭空捏造；歌词中的 [Verse]/[Chorus] 等结构标签仅作参考，不要提取："
    "- 角色：MV 中出现的具体人物 / 歌手 / 主体形象（通常 1 个，最多 2 个）；"
    "  描述写清年龄观感、脸型、发型发色、体型、服装、配色与辨识特征。"
    # 定妆图是关键帧的参考图，服装一旦被改写，后续所有分镜都会跟着错色，
    # 因此必须把「服装以歌词/画面风格为准」写成硬约束，不允许模型自由发挥。
    "  服装硬约束：歌词或画面风格里已写明的服装款式与颜色（如“浅蓝长裙”“白色亚麻衬衫”）"
    "必须原样沿用，不得替换成其它颜色或款式；歌词与画面风格都未写明服装时，只写不抢眼的中性纯色基础款，"
    "禁止自行编造碎花、印花、亮色等强特征服装。"
    "- 场景：MV 主要发生的地点 / 空间（最多 1 个）；描述写清空间结构、时间天气、光线氛围。"
    "- 道具：MV 中反复出现的关键物品（最多 1 个，没有则省略）；描述写清形状、颜色、材质。"
    "严格输出 JSON 对象：{\"characters\":[{\"name\":\"...\",\"description\":\"...\"}],"
    "\"scenes\":[{\"name\":\"...\",\"description\":\"...\"}],"
    "\"props\":[{\"name\":\"...\",\"description\":\"...\"}]}。"
    "名称用简洁中文，不要编号，不要解释。"
)


def _clean_text(value: str) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip()


def _parse_specs(raw: str) -> dict:
    text = (raw or "").strip()
    if not text:
        return {}
    fenced = re.search(r"```(?:json)?\s*(.*?)```", text, flags=re.S)
    if fenced:
        text = fenced.group(1).strip()
    try:
        payload = json.loads(text)
    except ValueError:
        return {}
    if not isinstance(payload, dict):
        return {}

    def _items(key: str) -> list[dict]:
        raw_list = payload.get(key)
        if not isinstance(raw_list, list):
            return []
        out: list[dict] = []
        for item in raw_list:
            if not isinstance(item, dict):
                continue
            name = _clean_text(item.get("name") or item.get("title") or "")
            description = _clean_text(item.get("description") or item.get("desc") or "")
            if name and description:
                out.append({"name": name[:40], "description": description[:400]})
        return out

    return {
        "characters": _items("characters")[:MAX_CHARACTERS],
        "scenes": _items("scenes")[:MAX_SCENES],
        "props": _items("props")[:MAX_PROPS],
    }


def _fallback_specs(theme: str, lyrics: str = "") -> dict:
    """LLM 不可用时的兜底：至少锁一个主角色 + 一个场景，避免回到纯文生图。"""
    description = (theme or "").strip() or "依据歌词意境与情绪呈现的主体形象"
    return {
        "characters": [{"name": "主角", "description": description}],
        "scenes": [{"name": "主场景", "description": description}],
        "props": [],
    }


def generate_asset_specs(theme: str, lyrics: str = "") -> dict:
    """从画面风格与歌词提取角色 / 场景 / 道具定义；任何异常回落兜底，保证有至少一个角色。"""
    theme_text = (theme or "").strip()
    lyrics_text = (lyrics or "").strip()
    lines = [f"画面风格：{theme_text}"]
    if lyrics_text:
        lines.extend(
            [
                "歌词（仅作画面内容参考，不要照抄，[Verse]/[Chorus] 等为结构标签）：",
                lyrics_text,
            ]
        )
    lines.append("请提炼出角色、场景、道具定义。")
    user_prompt = "\n".join(lines)
    for attempt in range(1, 3):
        try:
            raw = LLMClient().chat(
                _SYSTEM_PROMPT,
                user_prompt,
                json_mode=True,
                max_tokens=DEFAULT_MAX_TOKENS,
            )
        except Exception:  # noqa: BLE001  LLM 未配置 / 超时 / 截断等，一律回落兜底
            break
        specs = _parse_specs(raw)
        if specs.get("characters"):
            return specs
        logger.warning("MV 资产提取无有效角色（第 %d 次），回落兜底", attempt)
    return _fallback_specs(theme, lyrics)


def build_asset_prompt(asset_type: str, name: str, description: str) -> str:
    """按资产类型编译一张独立参考图的提示词（角色定妆 / 场景基准 / 道具锚定）。"""
    description = _clean_text(description) or _clean_text(name)
    if asset_type == "character":
        return (
            f"生成一张独立的角色设定参考图，画面中只能有一个主体：{name}。\n"
            f"角色外观依据：{description}。\n"
            "构图要求：单角色、全身完整入画、自然稳定站姿、正面或轻微四分之三角度、"
            "头部到脚部均清晰可见、主体居中、轮廓清楚，可直接作为后续分镜的角色参考图。\n"
            "背景要求：干净统一的纯色或低干扰背景，不展示故事发生的场景。\n"
            "一致性要求：不自行改变外观，不增加额外服装、配件、图案或身体特征；"
            "除明确描述的固定配件外，角色不手持道具；画面中只出现这一个角色、只有一个视角。"
        )
    if asset_type == "scene":
        return (
            f"生成一张空镜场景基准图，画面中不得出现任何人物、动物或角色：{name}。\n"
            f"场景空间与氛围依据：{description}。\n"
            "构图要求：16:9 横向电影构图，展示完整的空间结构、地形、植被、光线方向与色调；"
            "光线方向清晰、地平线稳定，可直接作为后续分镜的场景参考图。\n"
            "一致性要求：不出现剧情道具、可移动手持物品、车辆与杂物；"
            "空间结构、光线方向与色调统一，不混入多个地点。"
        )
    # prop
    return (
        f"生成一张道具锚定图，画面中只能出现这一个道具：{name}。\n"
        f"道具外观依据：{description}。\n"
        "构图要求：道具完整入画、居中、轮廓清楚，展示其形状、颜色与材质，"
        "可直接作为后续分镜的道具参考图。\n"
        "背景要求：干净统一的纯色或低干扰背景。\n"
        "一致性要求：不出现人物、手部或其他道具，不改变形状、颜色与材质，不增加额外部件。"
    )


def asset_negative(asset_type: str) -> str:
    return _ASSET_NEGATIVE.get(asset_type, "")


def sanitize_asset_specs(specs: dict) -> dict:
    """对提取出的名称与描述做敏感词过滤，命中项剔除，避免污染生成输入。"""
    out: dict = {"characters": [], "scenes": [], "props": []}
    for key in ("characters", "scenes", "props"):
        for item in specs.get(key) or []:
            name = _clean_text(item.get("name") or "")
            description = _clean_text(item.get("description") or "")
            if not name or not description:
                continue
            if check_sensitive(name) or check_sensitive(description):
                continue
            out[key].append({"name": name[:40], "description": description[:400]})
    return out
