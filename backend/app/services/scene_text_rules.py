"""场景文本清洗规则加载器。

规则存放在 ``backend/data/scene_text_rules.json``，便于持续补充动词与角色指称
而不用改代码；文件缺失或损坏时退回内置默认值，保证清洗链路可用。
"""
from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path

_RULES_PATH = Path(__file__).resolve().parents[2] / "data" / "scene_text_rules.json"

_DEFAULT = {
    "story_verbs": [
        "呼救|喊|叫|哭|笑|跑|奔|赶|扑|追|道歉|承认|拒绝|警告|劝|说|喊道|回答|"
        "发呆|无聊|戏弄|恶作剧|惊|四散|旁白|总结|点明|"
        "坐|站|走|卧|躺|跪|俯|仰|抱|握|挥|推|拉|递|拿|放|打开|关上|"
        "吃|喝|读|看|望|听|启|服毒|自尽|杀|打|踢|唤|引|带"
    ],
    "character_references": [
        "放羊娃", "牧童", "男孩", "少年", "村民", "农夫", "大灰狼", "灰狼",
        "Shepherd", "Boy", "Villager", "Wolf", "角色", "人物", "男孩们", "孩子们",
    ],
    "trace_map": [
        [r"羊群[^，。；]*吃草", "被啃短的草皮"],
        [r"(羊|羊群)[^，。；]*", "草地上零星的牲畜痕迹"],
        [r"(狼|灰狼)[^，。；]*走出", "被压倒的高草与向林中延伸的窄径"],
        [r"(狼|灰狼)[^，。；]*", "林缘被压倒的草痕"],
    ],
}


@lru_cache(maxsize=1)
def scene_text_rules() -> dict:
    """读取并缓存规则；JSON 不可用时使用内置默认值。"""
    rules = {k: list(v) for k, v in _DEFAULT.items()}
    try:
        data = json.loads(_RULES_PATH.read_text("utf-8"))
    except (OSError, ValueError):
        return rules
    verbs = data.get("story_verbs")
    if isinstance(verbs, list) and verbs:
        rules["story_verbs"] = [str(v) for v in verbs if str(v or "").strip()]
    chars = data.get("character_references")
    if isinstance(chars, list) and chars:
        rules["character_references"] = [str(v) for v in chars if str(v or "").strip()]
    traces = data.get("trace_map")
    if isinstance(traces, list) and traces:
        parsed = [
            (str(item[0]), str(item[1]))
            for item in traces
            if isinstance(item, (list, tuple)) and len(item) == 2
        ]
        if parsed:
            rules["trace_map"] = parsed
    return rules


def story_verbs_pattern() -> str:
    """剧情动词正则（把列表拼成 a|b|c）。"""
    return "|".join(scene_text_rules()["story_verbs"])


def character_reference_pattern() -> str:
    """通用角色指称正则。"""
    return "|".join(scene_text_rules()["character_references"])
