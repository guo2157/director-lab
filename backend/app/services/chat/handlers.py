"""对话处理器协议与注册表（媒体对话计划 MC1b）。

设计原则：
- 处理器只负责「能不能接这条消息」和「接了以后产出什么」，不写消息、不提交事务；
- 写消息与提交由 chat() 统一负责（保证取号、事件、返回结构一致）；
- 注册表按领域分组、按 priority 升序依次尝试，先命中先返回（与改造前的分支顺序等价）；
- 注册是显式的：只有显式 register 的处理器才会被调用，避免隐式副作用。
"""
from __future__ import annotations

from typing import Callable, Protocol, runtime_checkable

from app.services.chat.context import ChatContext, HandlerResult
from app.services.chat.domain_router import DOMAIN_DRAMA


@runtime_checkable
class ChatHandler(Protocol):
    """对话处理器协议。"""

    name: str
    domain: str
    priority: int

    def match(self, ctx: ChatContext) -> bool:
        """是否可以接管这条消息（只做判定，不产生副作用）。"""
        ...

    def handle(self, ctx: ChatContext) -> HandlerResult | None:
        """处理消息并返回结果；返回 None 表示放弃接管。"""
        ...


class HandlerRegistry:
    """按领域登记的处理器注册表。"""

    def __init__(self) -> None:
        self._handlers: dict[str, list[ChatHandler]] = {}

    def register(self, handler: ChatHandler) -> ChatHandler:
        """登记一个处理器（同领域内按 priority 升序执行）。"""
        bucket = self._handlers.setdefault(handler.domain, [])
        bucket.append(handler)
        bucket.sort(key=lambda h: h.priority)
        return handler

    def handlers_for(self, domain: str) -> list[ChatHandler]:
        """某领域已登记的处理器（按 priority 升序）。"""
        return list(self._handlers.get(domain, ()))

    def drop_domain(self, domain: str) -> None:
        """注销某领域的全部处理器（MC9 媒体对话总开关关闭时使用）。"""
        self._handlers.pop(domain, None)

    def domains(self) -> list[str]:
        return sorted(self._handlers)

    def clear(self) -> None:
        self._handlers.clear()

    def dispatch(
        self,
        ctx: ChatContext,
        domain: str | None = None,
        *,
        raise_on_error: bool = False,
        on_error: Callable[[ChatHandler, Exception], None] | None = None,
    ) -> HandlerResult | None:
        """按领域依次尝试处理器，返回第一个非空结果。

        默认使用 ctx 判定出的领域；没有登记处理器的领域直接返回 None，
        由调用方继续走原有兜底链路（保证基线行为不变）。

        raise_on_error：「单个处理器异常不影响链路」是媒体处理器的既定策略；
        但 L43 搬进 pre 领域的前置处理器（按钮直达 / 裁决 / 审核）在改造前是
        内联代码，异常会直接向上抛出。这两类语义不能混用，故提供开关：
        pre 领域传 True，保持「出错就暴露」，避免异常被吞后落进主链路。

        on_error（FX10a）：处理器抛异常时调用，arguments 为 (handler, exc)。
        chat() 用它做 db.rollback() —— 处理器可能已经 flush 了任务/阶段，
        异常被吞后这些写入会跟着后续 commit 一起落库（半截写入）。
        回调执行后本领域的调度立即结束（返回 None）：回滚已让 ctx 里的 ORM 对象过期，
        继续用下一个处理器只会读到脏状态。
        """
        target = domain or ctx.domain
        for handler in self.handlers_for(target):
            try:
                if not handler.match(ctx):
                    continue
                result = handler.handle(ctx)
            except Exception as exc:  # 单个处理器异常不影响后续链路
                if raise_on_error:
                    raise
                import logging

                logging.getLogger(__name__).exception(
                    "chat handler failed: %s", getattr(handler, "name", "unknown")
                )
                if on_error is not None:
                    on_error(handler, exc)
                    # 已回滚，ctx 内的 ORM 对象过期；本领域调度到此为止
                    return None
                continue
            if result is not None:
                # RS0：回填实际接管者，供 chat() 写 turn_trace（审计本轮由谁处理）
                if not getattr(result, "handler_name", ""):
                    result.handler_name = getattr(handler, "name", "")
                return result
        return None


# 进程级注册表：chat() 与测试共用
registry = HandlerRegistry()

# MC9：媒体对话总开关关闭时，命中音乐 / MV 领域的回复文案。
# 措辞要点：说清「功能还没开」而不是「不会做」，避免用户以为指令写错了反复试。
MEDIA_CHAT_DISABLED_MESSAGE = (
    "音乐和 MV 的对话功能还没开启（DLAB_AGENT_MEDIA_CHAT_ENABLED 关闭）。\n"
    "现阶段可以直接去「音乐创作」「MV 视频」页面单独使用；"
    "要在对话里用，需要管理员打开这个开关（环境变量或设置接口均可）。"
)

TALKING_CHAT_DISABLED_MESSAGE = (
    "数字人口播的对话功能还没开启（DLAB_AGENT_TALKING_CHAT_ENABLED 关闭）。\n"
    "现阶段可以直接去「数字人」页面单独使用；"
    "要在对话里用，需要管理员打开这个开关（环境变量或设置接口均可）。"
)

SINGING_CHAT_DISABLED_MESSAGE = (
    "数字人唱歌的对话功能还没开启（DLAB_AGENT_SINGING_CHAT_ENABLED 关闭）。\n"
    "现阶段可以直接去「唱歌视频」页面单独使用；"
    "要在对话里用，需要管理员打开这个开关（环境变量或设置接口均可）。"
)


def sync_media_handlers(enabled: bool | None = None) -> bool:
    """按媒体对话总开关同步 music / mv 处理器（幂等）。

    为什么不用模块级 register：开关默认关闭时，只要有任何地方 import 了
    music_handler / mv_handler，模块级的 register 就会把处理器塞进注册表，
    开关形同虚设。改成显式同步后，注册表里有没有媒体处理器完全由开关决定。

    返回本次同步后的开关取值。
    """
    if enabled is None:
        from app.core.config import get_settings

        enabled = bool(getattr(get_settings(), "agent_media_chat_enabled", False))
    from app.services.chat.domain_router import DOMAIN_MUSIC, DOMAIN_MV

    if not enabled:
        registry.drop_domain(DOMAIN_MUSIC)
        registry.drop_domain(DOMAIN_MV)
        return False

    import app.services.chat.music_handler as _music_mod
    import app.services.chat.mv_handler as _mv_mod

    for candidate in (_music_mod.MusicSongHandler(), _mv_mod.MvChatHandler()):
        existing = {type(h).__name__ for h in registry.handlers_for(candidate.domain)}
        if type(candidate).__name__ not in existing:
            registry.register(candidate)
    return True


def _sync_one_handler(domain: str, handler_factory, enabled: bool) -> None:
    """按开关注册/注销单个领域处理器（幂等）。"""
    if not enabled:
        registry.drop_domain(domain)
        return
    candidate = handler_factory()
    existing = {type(h).__name__ for h in registry.handlers_for(domain)}
    if type(candidate).__name__ not in existing:
        registry.register(candidate)


def sync_talking_handlers(enabled: bool | None = None) -> bool:
    """按 agent_talking_chat_enabled 注册/注销数字人口播处理器（幂等，独立开关）。"""
    from app.core.config import get_settings
    from app.services.chat.domain_router import DOMAIN_TALKING

    if enabled is None:
        enabled = bool(getattr(get_settings(), "agent_talking_chat_enabled", False))
    if enabled:
        import app.services.chat.talking_handler as _mod

        _sync_one_handler(DOMAIN_TALKING, _mod.TalkingChatHandler, True)
    else:
        registry.drop_domain(DOMAIN_TALKING)
    return enabled


def sync_singing_handlers(enabled: bool | None = None) -> bool:
    """按 agent_singing_chat_enabled 注册/注销数字人唱歌处理器（幂等，独立开关）。"""
    from app.core.config import get_settings
    from app.services.chat.domain_router import DOMAIN_SING

    if enabled is None:
        enabled = bool(getattr(get_settings(), "agent_singing_chat_enabled", False))
    if not enabled:
        registry.drop_domain(DOMAIN_SING)
        return False
    import app.services.chat.singing_handler as _mod

    _sync_one_handler(DOMAIN_SING, _mod.SingingChatHandler, True)
    return True


__all__ = [
    "ChatHandler",
    "HandlerRegistry",
    "HandlerResult",
    "DOMAIN_DRAMA",
    "MEDIA_CHAT_DISABLED_MESSAGE",
    "registry",
    "sync_media_handlers",
    "sync_talking_handlers",
    "sync_singing_handlers",
    "TALKING_CHAT_DISABLED_MESSAGE",
    "SINGING_CHAT_DISABLED_MESSAGE",
]
