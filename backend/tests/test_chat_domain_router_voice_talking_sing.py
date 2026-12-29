"""音色/口播/唱歌整合 Phase 1：新增 talking / sing 领域 + 音色/演唱锚点回归。

对应 `Director-Lab_导演台Agent_音色口播唱歌整合最终实施方案.md` §4.8/§9.1 的意图语料。
本文件只锁定 Domain Router（确定性规则）这一层：
- 数字人口播 → talking；数字人演唱 → sing；音色资产操作 → voice；
- 关键反例：镜头内旁白/配音/女主唱歌、普通 MV、写歌串联 都不被新规则抢走；
- 领域四件套（DOMAINS / domain_of_target_type）同步。

为什么把反例和正例放在同一文件：这两组规则是「短的 sing/talking 关键词 vs 长尾短剧
锚点」的优先级博弈，单看正例通过不代表没把短剧链路带偏，必须成组回归。
"""
from __future__ import annotations

import pytest

from app.services.chat.domain_router import (
    DOMAIN_DRAMA,
    DOMAIN_MUSIC,
    DOMAIN_MV,
    DOMAIN_SING,
    DOMAIN_TALKING,
    DOMAIN_VOICE,
    DOMAINS,
    decide_domain,
    domain_of_target_type,
)


class TestNewDomainsEnumerated:
    def test_talking_and_sing_in_domains(self):
        assert DOMAIN_TALKING in DOMAINS
        assert DOMAIN_SING in DOMAINS

    @pytest.mark.parametrize(
        "target_type,expected",
        [
            ("talking_video", DOMAIN_TALKING),
            ("digital_video", DOMAIN_TALKING),
            ("sing_video", DOMAIN_SING),
            ("sing_keyframes", DOMAIN_SING),
            # 既有前缀不受影响（回归）
            ("music_lyrics", DOMAIN_MUSIC),
            ("mv_keyframes", DOMAIN_MV),
            ("voice_clone", DOMAIN_VOICE),
            ("script_review", DOMAIN_DRAMA),
            ("", DOMAIN_DRAMA),
        ],
    )
    def test_domain_of_target_type(self, target_type, expected):
        assert domain_of_target_type(target_type) == expected


class TestTalkingAnchors:
    """数字人口播显式动作 → talking。"""

    @pytest.mark.parametrize(
        "text",
        [
            "给小雪写一段 20 秒文案并生成口播视频",
            "上传这段录音，让数字人按原声口播",
            "用档案小雪默认音色生成口播",
            "让数字人读这段文案",
            "让小雪口播这段稿子",
            "生成一个数字人口播",
        ],
    )
    def test_口播锚点归talking(self, text):
        assert decide_domain(text).domain == DOMAIN_TALKING

    def test_上传音频做口播归talking不是mv(self):
        d = decide_domain(
            "让数字人按这段录音做口播",
            has_audio_attachment=True,
            mentions_video_or_picture=True,
        )
        assert d.domain == DOMAIN_TALKING


class TestSingAnchors:
    """数字人演唱显式动作 → sing。"""

    @pytest.mark.parametrize(
        "text",
        [
            "让数字人小雪唱这首歌",
            "让数字人唱这首歌",
            "生成一个数字人唱歌视频，动作幅度大一些",
            "用这张人物图做唱歌视频",
            "帮我做一个数字人演唱视频",
            "写一首歌，再让数字人小雪唱出来",
        ],
    )
    def test_演唱锚点归sing(self, text):
        assert decide_domain(text).domain == DOMAIN_SING

    def test_上传图片做唱歌视频归sing(self, text_placeholder=None):
        assert decide_domain("用这张人物图做唱歌视频").domain == DOMAIN_SING


class TestVoiceAnchors:
    """音色资产操作 → voice（保留既有能力）。"""

    @pytest.mark.parametrize(
        "text",
        [
            "列出当前项目可用的音色",
            "给角色小雪绑定第 3 个系统音色",
            "用这段录音克隆小雪的声音，我已授权",
            "帮角色甲换一个克隆的声音，参考这段录音",
            "试听第 2 个音色",
        ],
    )
    def test_音色锚点归voice(self, text):
        assert decide_domain(text).domain == DOMAIN_VOICE


class TestCounterExamplesNotHijacked:
    """反例：镜头叙事 / 普通 MV / 写歌串联 不能被新规则带走。"""

    @pytest.mark.parametrize(
        "text,expected",
        [
            # 镜头内旁白/配音/演唱叙事 → 短剧
            ("给第 4 镜加一段旁白", DOMAIN_DRAMA),
            ("给第 4 镜配音", DOMAIN_DRAMA),
            ("第3镜里女主唱歌", DOMAIN_DRAMA),
            ("接下来第3镜里女主唱歌，帮我重新生成分镜图", DOMAIN_DRAMA),
            ("给第 3 镜做个背景音乐", DOMAIN_DRAMA),
            # 普通 MV（无数字人演唱锚点）→ mv
            ("把刚才那首歌做成视频", DOMAIN_MV),
            ("把这首歌做成 MV", DOMAIN_MV),
            # 写歌 → music；写歌再串 MV → music
            ("帮我写一首夏天的歌", DOMAIN_MUSIC),
            ("写首歌再做成 MV", DOMAIN_MUSIC),
            # 默认短剧（无新领域线索）
            ("这个项目现在什么进度？", DOMAIN_DRAMA),
        ],
    )
    def test_反例不误入新领域(self, text, expected):
        assert decide_domain(text).domain == expected

    def test_演唱句不是music(self):
        """『让数字人唱这首歌』必须 sing，不能被音乐强规则（『这首歌』）截走。"""
        assert decide_domain("让数字人唱这首歌").domain == DOMAIN_SING

    def test_克隆句不是mv(self):
        d = decide_domain(
            "用这段录音克隆小雪的声音",
            has_audio_attachment=True,
            mentions_video_or_picture=False,
        )
        assert d.domain == DOMAIN_VOICE


class TestShortAnswerFollowsNewDomain:
    """短答消歧：唯一 talking / sing 待确认卡时，短答复回到该领域。"""

    @pytest.mark.parametrize("text", ["可以", "确认", "就这样", "继续"])
    def test_单talking卡短答归talking(self, text):
        d = decide_domain(text, pending_domains=(DOMAIN_TALKING,))
        assert d.domain == DOMAIN_TALKING
        assert d.matched == "single_pending"

    def test_单sing卡短答归sing(self):
        d = decide_domain("好", pending_domains=(DOMAIN_SING,))
        assert d.domain == DOMAIN_SING

    def test_talking与sing两张卡短答要澄清(self):
        d = decide_domain("确认", pending_domains=(DOMAIN_TALKING, DOMAIN_SING))
        assert d.domain == "clarify"
        assert set(d.candidates) == {DOMAIN_TALKING, DOMAIN_SING}


class TestPendingSurfacesWired:
    """Phase 1 剩余：待确认裁决域 / 标签 已对 talking/sing 放行。"""

    def test_resolvable_domains包含talking_sing(self):
        from app.services.chat.pre_handlers import RESOLVABLE_DOMAINS

        assert DOMAIN_TALKING in RESOLVABLE_DOMAINS
        assert DOMAIN_SING in RESOLVABLE_DOMAINS

    def test_domain_labels有talking_sing(self):
        from app.services.review_confirmation import _DOMAIN_LABELS

        assert "talking" in _DOMAIN_LABELS
        assert "sing" in _DOMAIN_LABELS

    def test_pending注册表放行talking_sing(self):
        """ConfirmationProvider.list 的领域过滤不能把 talking/sing 卡丢掉。"""
        import inspect

        from app.services.chat import pending as pending_mod

        src = inspect.getsource(pending_mod.ConfirmationProvider.list)
        assert "DOMAIN_TALKING" in src and "DOMAIN_SING" in src
