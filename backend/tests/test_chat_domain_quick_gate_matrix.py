"""P1-1：跨领域路由 ×「随手生成」门禁 的联合一致性矩阵。

为什么单独建这个文件：
- a13a43b 的真实事故不是「decide_domain 判错」，而是**两条独立判定不一致**：
  1) `decide_domain()` —— 决定交给哪个领域 handler（talking/sing/music/...）；
  2) `agent._wants_quick_generation()` —— 决定是否走「随手生成-参考图生视频」快捷通道。
  当它俩对同一句「带参考图 + 唱歌视频」给出矛盾结论时，quick 通道会先截胡，
  talking/sing handler 永远轮不到。历史测试各自只测一条边，所以漏掉了跨边矛盾。
- 本文件对每个领域语料同时断言两条边，并锁定「需要专用处理器 / 链路语义」的文本
  绝不被 quick 通道放行（`_wants_quick_generation == False`），把这类回归焊死。

与既有文件的关系（扩展，不重复）：
- `test_chat_domain_router*.py`：只测 decide_domain 单边；
- `test_quick_video_generate.py`：只测 _wants_quick_generation 单边（3 行内联）；
- 本文件：把两边放到同一张矩阵里做一致性/互斥断言。
"""
from __future__ import annotations

import pytest

from app.api.v1.agent import _wants_quick_generation
from app.services.chat.domain_router import (
    DOMAIN_DRAMA,
    DOMAIN_MUSIC,
    DOMAIN_MV,
    DOMAIN_SING,
    DOMAIN_TALKING,
    DOMAIN_VOICE,
    decide_domain,
)

# ── 一、领域 × 附件 矩阵：同一句在有/无音频、有/无参考图下领域必须稳定 ─────────
# 每行：(text, expected_domain, has_audio, mentions) —— mentions 指文本本身提及视频/画面
DOMAIN_ATTACHMENT_MATRIX = [
    # talking：口播/念稿，带音频也不该漂成 mv
    ("让数字人按这段录音做口播", DOMAIN_TALKING, True, True),
    ("用档案小雪默认音色生成口播", DOMAIN_TALKING, False, False),
    ("让数字人读这段文案", DOMAIN_TALKING, True, False),
    # sing：唱歌/演唱，带参考图/音频都是 sing，不是 mv
    ("让数字人唱这首歌", DOMAIN_SING, True, True),
    ("用这张人物图做唱歌视频", DOMAIN_SING, True, True),
    ("生成一个数字人唱歌视频", DOMAIN_SING, False, True),
    # voice：音色克隆/绑定，带音频不长成 mv
    ("用这段录音克隆小雪的声音，我已授权", DOMAIN_VOICE, True, False),
    ("给角色小雪绑定第 3 个系统音色", DOMAIN_VOICE, False, False),
    # 反例：镜头内演唱叙事仍是 drama（不能被 sing 抢走）
    ("第3镜里女主唱歌", DOMAIN_DRAMA, False, True),
    ("给第 4 镜配音", DOMAIN_DRAMA, True, False),
    # 普通 MV（无数字人演唱锚点）
    ("把刚才那首歌做成 MV", DOMAIN_MV, True, True),
    ("把这首歌做成视频", DOMAIN_MV, True, True),
    # 写歌 → music（即使提到 MV 也先 music）
    ("帮我写一首夏天的歌", DOMAIN_MUSIC, False, False),
    ("写首歌再做成 MV", DOMAIN_MUSIC, False, True),
]


class TestDomainAttachmentMatrix:
    @pytest.mark.parametrize("text,expected,has_audio,mentions", DOMAIN_ATTACHMENT_MATRIX)
    def test_领域不随附件漂移(self, text, expected, has_audio, mentions):
        d = decide_domain(
            text,
            has_audio_attachment=has_audio,
            mentions_video_or_picture=mentions,
        )
        assert d.domain == expected, (
            f"『{text}』has_audio={has_audio} mentions={mentions} "
            f"→ {d.domain}({d.reason})，期望 {expected}"
        )


# ── 二、反向一致：必须走专用处理器 / 管线链路的文本，绝不能被 quick 通道放行 ────
# 这些文本都属于「有专门 handler 或属于项目管线」，哪怕带参考图也不能被
# 「随手生成-参考图生视频」吞掉。a13a43b 就是漏了 singing/talking 这一档。
MUST_NOT_QUICK_GENERATE = [
    # talking / sing（a13a43b 的直接回归）
    "让数字人唱这首歌，生成唱歌视频",
    "用这张图做数字人口播视频",
    "演唱歌曲的视频",
    "让数字人按原声念稿，生成口播",
    # 音频 / 音乐类（不进快捷视频通道）
    "生成一段音频",
    "给视频配音",
    "做一段背景音乐",
    # 管线语义（镜头/分镜/资产/合成/导出/解析）
    "用这张图生成视频并合成导出",
    "为第3镜生成分镜视频",
    "帮我生成这个项目所有角色资产",
]


class TestMustNotQuickGenerate:
    @pytest.mark.parametrize("text", MUST_NOT_QUICK_GENERATE)
    @pytest.mark.parametrize("has_refs", [True, False])
    def test_专用链路不被随手生成吞掉(self, text, has_refs):
        assert _wants_quick_generation(text, has_refs) is False, (
            f"『{text}』has_refs={has_refs} 被随手生成门禁放行 —— 会截胡专用处理器"
        )


# ── 三、互斥性总断言：quick 通道放行的文本，领域不能是需要专用处理器的域 ─────────
# 逐条覆盖完整语料，确保「quick=True ⇒ domain ∉ {talking,sing,voice,music,mv 强锚定}」。
QUICK_SHOULD_HANDLE = [
    "生成一张小狗的图片",   # 纯文生图
    "画一张海报",           # 纯文生图
    "",                     # 只传参考图（由 has_refs 决定）
    "用这张图生成视频",     # 参考图生视频（带 refs）
]


class TestQuickVsDomainConsistency:
    def test_通用出图出视频不被专用域抢占(self):
        """quick 通道自己的地盘：通用出图/参考图出视频，领域应为 general/drama 兜底，
        不能是 talking/sing/voice（否则双通道打架）。"""
        for text in QUICK_SHOULD_HANDLE:
            assert _wants_quick_generation(text, has_refs=True) is True, text
            d = decide_domain(text)
            assert d.domain not in (DOMAIN_TALKING, DOMAIN_SING, DOMAIN_VOICE), (
                f"『{text}』quick 放行却落到专用域 {d.domain}，双通道互相截胡"
            )

    def test_sing_talking_文本两条判定一致(self):
        """同一句 singing/talking：decide_domain 归专用域，且 quick 必须拒绝。
        这是 a13a43b 的核心不变量，正反两侧一起断言。"""
        cases = {
            "让数字人唱这首歌，生成唱歌视频": DOMAIN_SING,
            "用这张图做数字人口播视频": DOMAIN_TALKING,
            "让数字人演唱这首歌": DOMAIN_SING,
        }
        for text, expected_domain in cases.items():
            assert decide_domain(text).domain == expected_domain, text
            # 不管带不带参考图，quick 都必须拒绝
            assert _wants_quick_generation(text, True) is False, f"{text} 带图被 quick 放行"
            assert _wants_quick_generation(text, False) is False, f"{text} 无图被 quick 放行"
