"""对话领域「能力接入契约」声明表（P1-2，Talking/Sing 试点先行）。

目的：把散落在各 handler / sync_* 注册函数 / config 开关里的「这个域能干什么、
需要什么输入、由哪个 handler 接、受哪个开关控制」收敛成**一张自描述的表**，
让路由、执行器、前端、测试都能以同一事实源判断能力边界——而不是各自去猜。

设计边界（重要）：
- **纯声明，零运行时行为变更**：本模块不被 dispatch 链路调用，不注册 handler、
  不改 match/handle，只提供只读的描述数据与自检。改造面最小、可回滚。
- 不替代 `agent_tool_catalog`（那是「工具」目录）；本表描述的是「领域 handler
  能力」，一个域可对应多个工具。
- 新增一个域时：先在此登记 CAPABILITIES，再跑
  `tests/test_chat_capability_contract.py` 的完整性自检——缺 handler / 缺开关 /
  未登记都会被门禁挡下，避免「handler 写了但没人接 / 开关改了没落盘」的静默失效。

字段：
- domain       领域常量（须 ⊆ domain_router.DOMAINS）
- display_name 中文名（与 review_confirmation._DOMAIN_LABELS 保持一致）
- task_type    落到统一 Task 的 task_type（general/clarify 等无任务的填 None）
- handler_name 注册表里的 handler.name（无 handler 的域填 None，如 series 走独立链路）
- feature_flag 控制该域对话能力启用的配置字段名（None 表示无独立开关）
- requires_audio      典型输入是否依赖音频附件（口播/唱歌/音色克隆）
- requires_reference  典型输入是否依赖参考图/参考素材
- side_effect_level   写操作风险档：query / low / high（high 需二次确认）
"""
from __future__ import annotations

from dataclasses import dataclass

from app.services.chat.domain_router import (
    DOMAIN_CLARIFY,
    DOMAIN_DRAMA,
    DOMAIN_GENERAL,
    DOMAIN_MUSIC,
    DOMAIN_MV,
    DOMAIN_SERIES,
    DOMAIN_SING,
    DOMAIN_TALKING,
    DOMAIN_VOICE,
)


@dataclass(frozen=True)
class DomainCapability:
    domain: str
    display_name: str
    task_type: str | None
    handler_name: str | None
    feature_flag: str | None
    requires_audio: bool = False
    requires_reference: bool = False
    side_effect_level: str = "query"


# ── 能力契约声明表 ────────────────────────────────────────────────────────────
CAPABILITIES: tuple[DomainCapability, ...] = (
    DomainCapability(
        domain=DOMAIN_DRAMA,
        display_name="短剧",
        task_type="drama",
        handler_name="drama.video_workflow",  # 由 sync 逻辑/内置注册提供
        feature_flag=None,                    # 短剧基线，无媒体开关（始终可路由）
        side_effect_level="low",
    ),
    DomainCapability(
        domain=DOMAIN_MUSIC,
        display_name="音乐",
        task_type="music",
        handler_name="music.song",
        feature_flag="agent_media_chat_enabled",
        side_effect_level="low",
    ),
    DomainCapability(
        domain=DOMAIN_MV,
        display_name="MV",
        task_type="mv",
        handler_name="mv.video",
        feature_flag="agent_media_chat_enabled",
        requires_reference=True,
        side_effect_level="low",
    ),
    DomainCapability(
        domain=DOMAIN_GENERAL,
        display_name="对话",
        task_type=None,
        handler_name="general.web_search",
        feature_flag=None,
        side_effect_level="query",
    ),
    DomainCapability(
        domain=DOMAIN_CLARIFY,
        display_name="澄清",
        task_type=None,
        handler_name=None,  # 澄清由 v2 层直接返回，无独立 handler
        feature_flag=None,
        side_effect_level="query",
    ),
    DomainCapability(
        domain=DOMAIN_VOICE,
        display_name="音色",
        task_type=None,
        handler_name="voice.chat",
        feature_flag=None,  # 音色域随 voice_handler 模块级注册，无独立开关
        requires_audio=True,
        side_effect_level="high",  # 克隆/绑定是写操作，需二次确认
    ),
    DomainCapability(
        domain=DOMAIN_SERIES,
        display_name="剧集",
        task_type=None,
        handler_name="series.chat",
        feature_flag=None,
        side_effect_level="low",
    ),
    # ── P1-2 试点：Talking / Sing ──────────────────────────────────────────
    DomainCapability(
        domain=DOMAIN_TALKING,
        display_name="口播",
        task_type="digital",
        handler_name="talking.chat",
        feature_flag="agent_talking_chat_enabled",
        requires_audio=True,
        requires_reference=True,  # 口播要么档案、要么参考图
        side_effect_level="low",
    ),
    DomainCapability(
        domain=DOMAIN_SING,
        display_name="唱歌",
        task_type="sing",
        handler_name="sing.chat",
        feature_flag="agent_singing_chat_enabled",
        requires_audio=True,
        requires_reference=True,  # 1–2 张参考图
        side_effect_level="low",
    ),
)


def capability_for(domain: str) -> DomainCapability | None:
    """按领域取能力声明；未知领域返回 None（调用方自行兜底，不抛错）。"""
    for cap in CAPABILITIES:
        if cap.domain == domain:
            return cap
    return None


def capability_domains() -> tuple[str, ...]:
    return tuple(cap.domain for cap in CAPABILITIES)


def to_card_dict(cap: DomainCapability) -> dict:
    """给前端/调试用的只读快照。"""
    return {
        "domain": cap.domain,
        "display_name": cap.display_name,
        "task_type": cap.task_type,
        "handler_name": cap.handler_name,
        "feature_flag": cap.feature_flag,
        "requires_audio": cap.requires_audio,
        "requires_reference": cap.requires_reference,
        "side_effect_level": cap.side_effect_level,
    }


__all__ = [
    "CAPABILITIES",
    "DomainCapability",
    "capability_domains",
    "capability_for",
    "to_card_dict",
]
