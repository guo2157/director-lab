"""MC1b：ChatHandler 协议与 HandlerRegistry 行为测试。

只测注册表本身的调度语义与短剧处理器的注册结果：
- 同领域按 priority 升序执行，先命中先返回；
- match 返回 False 时跳过；
- handle 返回 None 时继续下一个；
- 单个处理器抛异常不影响后续处理器（链路自愈）；
- 领域隔离：未注册的领域返回 None（MV 在 MC5 之前无处理器）；
- 短剧处理器已登记且优先级顺序与改造前的分支顺序一致。
"""
from __future__ import annotations

import pytest

from app.services.chat.context import ChatContext, HandlerResult
from app.services.chat.handlers import HandlerRegistry


class _FakeCtx:
    """最小上下文替身：注册表只读取 domain 属性。"""

    domain = "drama"


class _Handler:
    def __init__(self, name: str, priority: int, *, matched=True, result=None, raises=False):
        self.name = name
        self.domain = "drama"
        self.priority = priority
        self._matched = matched
        self._result = result
        self._raises = raises
        self.called = 0

    def match(self, ctx) -> bool:
        return self._matched

    def handle(self, ctx):
        self.called += 1
        if self._raises:
            raise RuntimeError("boom")
        return self._result


def test_同领域按优先级升序执行():
    reg = HandlerRegistry()
    order: list[str] = []

    class _Recorder(_Handler):
        def handle(self, ctx):
            order.append(self.name)
            return None

    reg.register(_Recorder("c", 30))
    reg.register(_Recorder("a", 10))
    reg.register(_Recorder("b", 20))
    assert reg.dispatch(_FakeCtx()) is None
    assert order == ["a", "b", "c"]


def test_match为False时跳过():
    reg = HandlerRegistry()
    skip = _Handler("skip", 10, matched=False, result=HandlerResult("skip"))
    hit = _Handler("hit", 20, result=HandlerResult("hit"))
    reg.register(skip)
    reg.register(hit)
    out = reg.dispatch(_FakeCtx())
    assert out is not None and out.reply == "hit"
    assert skip.called == 0
    assert hit.called == 1


def test_返回None时继续下一个():
    reg = HandlerRegistry()
    first = _Handler("first", 10, result=None)
    second = _Handler("second", 20, result=HandlerResult("ok"))
    reg.register(first)
    reg.register(second)
    out = reg.dispatch(_FakeCtx())
    assert out is not None and out.reply == "ok"
    assert first.called == 1 and second.called == 1


def test_单个处理器异常不影响后续():
    reg = HandlerRegistry()
    bad = _Handler("bad", 10, raises=True)
    good = _Handler("good", 20, result=HandlerResult("ok"))
    reg.register(bad)
    reg.register(good)
    out = reg.dispatch(_FakeCtx())
    assert out is not None and out.reply == "ok"
    assert good.called == 1


def test_未注册领域返回None():
    reg = HandlerRegistry()
    reg.register(_Handler("d", 10, result=HandlerResult("d")))
    assert reg.dispatch(_FakeCtx(), domain="music") is None
    assert reg.dispatch(_FakeCtx(), domain="mv") is None


def test_handlers_for返回副本且排序稳定():
    reg = HandlerRegistry()
    reg.register(_Handler("b", 20))
    reg.register(_Handler("a", 10))
    names = [h.name for h in reg.handlers_for("drama")]
    assert names == ["a", "b"]
    reg.handlers_for("drama").clear()
    assert len(reg.handlers_for("drama")) == 2


def test_短剧处理器已注册且顺序与既有分支一致():
    import app.services.chat.drama_handler  # noqa: F401  触发注册
    from app.services.chat.handlers import registry

    names = [h.name for h in registry.handlers_for("drama")]
    assert names[:3] == [
        "drama.video_workflow",
        "drama.quick_image",
        "drama.direct_generate",
    ]


def test_媒体领域处理器注册范围():
    '''MC4/MC5 + MC9：音乐与 MV 处理器由媒体对话总开关显式注册。

    MC9 之前是模块级 registry.register()（import 即注册）；改成开关控制后，
    必须显式调 sync_media_handlers(True) 才注册，否则开关关不住。
    '''
    import app.services.chat.drama_handler  # noqa: F401
    from app.services.chat.handlers import registry, sync_media_handlers

    assert sync_media_handlers(False) is False
    assert registry.handlers_for('music') == []
    assert registry.handlers_for('mv') == []

    assert sync_media_handlers(True) is True
    assert [h.name for h in registry.handlers_for('music')] == ['music.song']
    assert [h.name for h in registry.handlers_for('mv')] == ['mv.video']


def test_重复注册同实例会重复执行():
    """注册表不做去重：同一处理器重复登记会被执行两次，由调用方保证只注册一次。

    这里固定该语义，避免后续误以为注册表会去重而在模块级重复 import 时丢处理器。
    """
    reg = HandlerRegistry()
    h = _Handler("dup", 10, result=None)
    reg.register(h)
    reg.register(h)
    reg.dispatch(_FakeCtx())
    assert h.called == 2
