"""TTS 工作流能力解析：以工作流实际声明的参数为唯一事实来源。

背景：数字人口播页面曾统一展示「情绪 / 语速」两个控件，但三个 Qwen3 模板声明的
能力并不一致（custom_voice 有 `$tts_emotion`、没有 `$tts_speed`；clone/design 两者都没有）。
`inject_params` 只会写入工作流声明过的参数，未声明的键会被静默丢弃——于是 UI 上
「选过的语速」其实从未生效。

本模块把「工作流到底支持哪些参数」算出来，供：
- `/api/mv/digital/capabilities` 下发给前端（控件按能力显示/禁用）；
- 生成音频时过滤参数并回报 `ignored_params`（可追踪，不静默假装支持）。
"""
from __future__ import annotations

from app.services.workflow_inject import parse_workflow

PARAM_BY_CAPABILITY = {
    "emotion": "tts_emotion",
    "speed": "tts_speed",
    "design_prompt": "tts_design_prompt",
    "voice_ref": "tts_voice_ref",
    "ref_text": "tts_ref_text",
    "language": "tts_lang",
    "voice": "tts_voice",
}

# 执行期内部键：不参与工作流声明校验（上传参考音频后由调用方替换成 tts_voice_ref）
_INTERNAL_KEYS = {"__reference_audio_path__"}


def declared_params(workflow) -> set[str] | None:
    """工作流声明的参数集合；无法判定（空定义/测试替身）时返回 None。"""
    if workflow is None:
        return None
    schema = getattr(workflow, "parsed_schema", None)
    if isinstance(schema, dict):
        params = schema.get("params")
        if isinstance(params, dict) and params:
            return set(params)
    definition = getattr(workflow, "definition", None)
    if isinstance(definition, dict) and definition:
        parsed = parse_workflow(definition)
        if parsed.params:
            return set(parsed.params)
    return None


def workflow_capabilities(workflow) -> dict:
    """单个 TTS 工作流的能力快照。"""
    params = declared_params(workflow)
    declared = params is not None
    keys = params or set()
    return {
        "workflow_id": getattr(workflow, "id", None),
        "declared": declared,
        "params": sorted(keys),
        "supports_emotion": "tts_emotion" in keys,
        "supports_speed": "tts_speed" in keys,
        "supports_design_prompt": "tts_design_prompt" in keys,
        "supports_voice_ref": "tts_voice_ref" in keys,
        "supports_ref_text": "tts_ref_text" in keys,
        "supports_language": "tts_lang" in keys,
        "supports_voice": "tts_voice" in keys,
    }


def filter_declared_params(workflow, params: dict) -> tuple[dict, list[str]]:
    """剔除工作流未声明的参数，返回 (生效参数, 被忽略的键)。

    无法判定声明（`declared_params` 为 None）时原样透传，避免把未知工作流的参数
    静默丢空。
    """
    declared = declared_params(workflow)
    if declared is None:
        return dict(params), []
    effective: dict = {}
    ignored: list[str] = []
    for key, value in params.items():
        if key in _INTERNAL_KEYS or key in declared:
            effective[key] = value
        else:
            ignored.append(key)
    return effective, sorted(ignored)


def voice_mode_capabilities(db) -> dict:
    """三种音色来源（preset / clone / design）的能力合并结果。"""
    from app.services import tts_workflow

    resolvers = {
        "preset": tts_workflow.resolve_preset_workflow,
        "clone": tts_workflow.resolve_clone_workflow,
        "design": tts_workflow.resolve_design_workflow,
    }
    result: dict = {}
    for mode, resolver in resolvers.items():
        workflow = resolver(db)
        caps = workflow_capabilities(workflow) if workflow is not None else None
        result[mode] = {
            "available": workflow is not None,
            "workflow_id": getattr(workflow, "id", None),
            "supports_emotion": bool(caps and caps["supports_emotion"]),
            "supports_speed": bool(caps and caps["supports_speed"]),
            "supports_design_prompt": bool(caps and caps["supports_design_prompt"]),
            "supports_voice_ref": bool(caps and caps["supports_voice_ref"]),
            "supports_ref_text": bool(caps and caps["supports_ref_text"]),
            "params": caps["params"] if caps else [],
        }
    return result
