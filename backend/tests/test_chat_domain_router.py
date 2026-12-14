"""MC1a 领域路由回归测试（媒体对话计划 §6.2）。

固定以下误判（这些用例修正前必须失败）：
| 帮我查一下第3镜为什么失败 | 联网搜索 → 短剧 |
| 查询一下当前项目进度 | 联网搜索 → 短剧 |
| 帮我生成一个夏日海边的MV视频 | 新建短剧 → mv |
| 把刚才那首歌做成视频 | 主 LLM → mv |
| 联网搜一下 MiniMax Music 3 是什么 | 联网搜索（不变） |
| 帮我生成一个小马过河的视频 | 短剧视频工作流（不变） |
| 已绑定项目的会话里聊音乐时说『剩下的都生成』 | 短剧批量 → music/澄清 |
"""
from __future__ import annotations

import pytest

from app.services.chat.domain_router import (
    DOMAIN_DRAMA,
    DOMAIN_GENERAL,
    DOMAIN_MUSIC,
    DOMAIN_MV,
    decide_domain,
    domain_of_target_type,
    is_web_search_request,
)


class TestWebSearchGate:
    """P2：只有明确联网词才触发联网搜索。"""

    @pytest.mark.parametrize(
        "text",
        [
            "联网搜一下 MiniMax Music 3 是什么",
            "上网查查最新的视频生成模型",
            "帮我搜索一下 H3 Ref2VA 的参数",
            "网上搜索下 MiniMax 的授权价格",
            "百度一下 ComfyUI 是什么",
            "谷歌一下这个模型的论文",
            "在线搜索最新的音乐生成榜单",
            "网页搜索 MiniMax Music 3 文档",
            "搜一下这个关键词",
            "搜下 ComfyUI 最新版本",
        ],
    )
    def test_明确联网词触发联网(self, text: str):
        assert is_web_search_request(text) is True
        assert decide_domain(text).wants_web_search is True
        assert decide_domain(text).domain == DOMAIN_GENERAL

    @pytest.mark.parametrize(
        "text",
        [
            "帮我查一下第3镜为什么失败",
            "查询一下当前项目进度",
            "查查这个角色的定妆图在哪",
            "查一下剧本第 2 版和现在的差异",
            "查询第 5 镜的分镜图状态",
            "查下现在的制作进度",
            "帮我看看还有哪些角色没有定妆图",
        ],
    )
    def test_查询类动词不再触发联网(self, text: str):
        """§6.2 前两条：『查一下/查询/查查』不是联网词。"""
        assert is_web_search_request(text) is False
        assert decide_domain(text).wants_web_search is False

    def test_查第3镜失败归短剧(self):
        d = decide_domain("帮我查一下第3镜为什么失败")
        assert d.domain == DOMAIN_DRAMA
        assert d.wants_web_search is False

    def test_查询项目进度归短剧(self):
        d = decide_domain("查询一下当前项目进度")
        assert d.domain == DOMAIN_DRAMA
        assert d.wants_web_search is False


class TestMvStrongRules:
    """MV 强规则。"""

    @pytest.mark.parametrize(
        "text",
        [
            "帮我生成一个夏日海边的MV视频",
            "做个 MV，海边日落",
            "来一个音乐短片",
            "帮我做一个音乐视频",
            "把刚才那首歌做成视频",
            "用这首歌剪成短片",
            "把这首音乐生成视频",
            "用那首歌做个 mv",
            "把这首歌拍成短片",
            "帮我做MV，清新风格",
        ],
    )
    def test_mv强规则命中(self, text: str):
        assert decide_domain(text).domain == DOMAIN_MV

    def test_上传音频并提视频归mv(self):
        d = decide_domain(
            "用这个做画面", has_audio_attachment=True, mentions_video_or_picture=True
        )
        assert d.domain == DOMAIN_MV
        assert d.matched == "mv_audio"

    def test_上传音频未提视频不归mv(self):
        d = decide_domain("听听这个", has_audio_attachment=True, mentions_video_or_picture=False)
        assert d.domain != DOMAIN_MV


class TestMusicStrongRules:
    @pytest.mark.parametrize(
        "text",
        [
            "帮我写一首夏天的歌",
            "写首歌吧，轻快的",
            "帮我作曲一首轻音乐",
            "编曲做成爵士风格",
            "帮我作词",
            "给我一段歌词",
            "生成一首夏日歌曲",
            "做一首歌，30 秒左右",
            "写一首歌当片尾曲",
            "来首曲子",
            "生成一首音乐",
            "帮我写歌曲，主题是海边",
        ],
    )
    def test_音乐强规则命中(self, text: str):
        assert decide_domain(text).domain == DOMAIN_MUSIC

    def test_写片尾曲不被短剧截走(self):
        """§6.1：『写一首歌当片尾曲』按 music 处理。"""
        d = decide_domain("写一首歌当片尾曲", focus_domain="drama")
        assert d.domain == DOMAIN_MUSIC


class TestDramaStrongRules:
    @pytest.mark.parametrize(
        "text",
        [
            "这是剧本第一版，帮我看看",
            "第 3 镜的分镜图不行",
            "生成第2镜的镜头视频",
            "角色设定需要改一下",
            "场景 2 的基准图重做",
            "道具列表有问题",
            "做一部短剧",
            "成片导出好了吗",
            "合成阶段出错",
            "导出 9:16 竖版",
            "sht_abc123 这张图重做",
            "chr_xyz 的定妆图重生成",
            "scn_001 基准图有问题",
            "prp_002 道具图重做",
            "保存剧本：这是新的剧本内容",
            "分析剧本",
            "确认解析结果",
        ],
    )
    def test_短剧强规则命中(self, text: str):
        assert decide_domain(text).domain == DOMAIN_DRAMA

    def test_小马过河视频仍归短剧(self):
        """§6.2：『帮我生成一个小马过河的视频』保持不变，仍走短剧视频工作流。"""
        d = decide_domain("帮我生成一个小马过河的视频")
        assert d.domain == DOMAIN_DRAMA
        assert d.domain != DOMAIN_MV


class TestContextFallback:
    """弱信号与上下文消歧。"""

    @pytest.mark.parametrize("text", ["可以", "行", "好的", "再来一版", "重来", "再看看", "继续"])
    def test_单卡时短答复归该卡领域(self, text: str):
        d = decide_domain(text, pending_domains=("music",))
        assert d.domain == DOMAIN_MUSIC
        assert d.matched == "single_pending"

    def test_多卡时短答复要问用户(self):
        d = decide_domain("可以", pending_domains=("music", "mv"))
        assert d.ambiguous is True
        assert set(d.candidates) == {"music", "mv"}

    def test_短答复优先本领域卡而不是焦点(self):
        d = decide_domain("可以", pending_domains=("music",), focus_domain="drama")
        assert d.domain == DOMAIN_MUSIC

    def test_无卡时沿用焦点领域(self):
        d = decide_domain("继续", focus_domain="music")
        assert d.domain == DOMAIN_MUSIC
        assert d.matched == "focus"

    def test_无卡无焦点时沿用最近对话领域(self):
        d = decide_domain("再来一个", recent_domains=("mv", "music"))
        assert d.domain == DOMAIN_MV
        assert d.matched == "recent"

    def test_已绑定项目聊音乐剩下都生成不触发短剧(self):
        """§6.2 最后一条：已绑定项目、聊音乐时说『剩下的都生成』不能被短剧批量生成接走。"""
        d = decide_domain(
            "剩下的都生成", focus_domain="music", pending_domains=()
        )
        assert d.domain == DOMAIN_MUSIC
        assert d.domain != DOMAIN_DRAMA

    def test_配乐和bgm是弱信号(self):
        assert decide_domain("配乐").matched == "default_drama"
        assert decide_domain("配乐", focus_domain="music").domain == DOMAIN_MUSIC
        assert decide_domain("BGM").domain == DOMAIN_DRAMA
        assert decide_domain("BGM", focus_domain="drama").domain == DOMAIN_DRAMA


class TestDomainOfTargetType:
    @pytest.mark.parametrize(
        "target_type,expected",
        [
            ("music_lyrics", DOMAIN_MUSIC),
            ("music_params", DOMAIN_MUSIC),
            ("music_overwrite", DOMAIN_MUSIC),
            ("mv_chain_offer", DOMAIN_MV),
            ("mv_params", DOMAIN_MV),
            ("mv_overwrite", DOMAIN_MV),
            ("mv_keyframes", DOMAIN_MV),
            ("script_review", DOMAIN_DRAMA),
            ("asset_review", DOMAIN_DRAMA),
            ("keyframe_review", DOMAIN_DRAMA),
            ("", DOMAIN_DRAMA),
            (None, DOMAIN_DRAMA),
        ],
    )
    def test_从前缀推断领域(self, target_type, expected):
        assert domain_of_target_type(target_type) == expected


class TestMixedSession:
    """混合会话：明确命中的领域优先于焦点。"""

    def test_焦点音乐时说生成MV归mv(self):
        assert decide_domain("帮我做个MV", focus_domain="music").domain == DOMAIN_MV

    def test_焦点MV时说写歌归music(self):
        assert decide_domain("帮我写一首歌", focus_domain="mv").domain == DOMAIN_MUSIC

    def test_焦点MV时说第3镜归短剧(self):
        assert decide_domain("第3镜为什么失败", focus_domain="mv").domain == DOMAIN_DRAMA

    def test_明确联网词优先于媒体规则(self):
        d = decide_domain("联网搜一下 MV 制作教程")
        assert d.domain == DOMAIN_GENERAL
        assert d.wants_web_search is True


class TestRegressionCorpus:
    """60+ 条中文说法的整体回归（§6.1 判定顺序）。"""

    CASES: list[tuple[str, str]] = [
        # 短剧（基线不变）
        ("这个项目现在什么进度？", DOMAIN_DRAMA),
        ("去分镜页", DOMAIN_DRAMA),
        ("为第 1 镜生成关键帧", DOMAIN_DRAMA),
        ("帮我生成这个项目所有角色资产", DOMAIN_DRAMA),
        ("剧本第 2 版可以了", DOMAIN_DRAMA),
        ("全部生成", DOMAIN_DRAMA),
        ("第一集剧本重写", DOMAIN_DRAMA),
        ("场景基准图还没出", DOMAIN_DRAMA),
        ("第1镜和第2镜的衔接不对", DOMAIN_DRAMA),
        ("确认解析结果，我核对过了", DOMAIN_DRAMA),
        ("导出成片", DOMAIN_DRAMA),
        ("镜头顺序调整一下", DOMAIN_DRAMA),
        ("角色定妆图换成短发", DOMAIN_DRAMA),
        ("小马过河的视频生成好了吗", DOMAIN_DRAMA),
        ("生成第二个分镜图视频", DOMAIN_DRAMA),
        ("我今天想先休息一下", DOMAIN_DRAMA),
        ("这个项目叫什么名字", DOMAIN_DRAMA),
        ("帮我看看现在的资产清单", DOMAIN_DRAMA),
        ("第 3 镜为什么失败", DOMAIN_DRAMA),
        ("当前项目进度多少", DOMAIN_DRAMA),
        # 音乐
        ("帮我写一首夏天的歌", DOMAIN_MUSIC),
        ("写首歌再做成 MV", DOMAIN_MUSIC),
        ("歌词第二句改一下", DOMAIN_MUSIC),
        ("作曲风格偏民谣", DOMAIN_MUSIC),
        ("编曲加一点鼓", DOMAIN_MUSIC),
        ("来一首轻快的曲子", DOMAIN_MUSIC),
        ("做一首 30 秒的歌", DOMAIN_MUSIC),
        ("生成歌曲，主题是毕业", DOMAIN_MUSIC),
        ("写歌曲，海边的", DOMAIN_MUSIC),
        ("再来一版音乐", DOMAIN_MUSIC),
        ("音乐工具没启用吗", DOMAIN_MUSIC),
        ("这首歌的标题改一下", DOMAIN_MUSIC),
        ("音乐生成好了吗", DOMAIN_MUSIC),
        ("歌曲时长改成 45 秒", DOMAIN_MUSIC),
        # MV
        ("帮我生成一个夏日海边的MV视频", DOMAIN_MV),
        ("把刚才那首歌做成视频", DOMAIN_MV),
        ("用这首歌剪成短片", DOMAIN_MV),
        ("音乐短片，长度 30 秒", DOMAIN_MV),
        ("MV 的关键帧重生成", DOMAIN_MV),
        ("做个 mv 海边风格", DOMAIN_MV),
        ("MV 参考图用这张", DOMAIN_MV),
        ("把音乐做成视频", DOMAIN_MV),
        ("用那首做成短片", DOMAIN_MV),
        ("音乐视频拼接失败了吗", DOMAIN_MV),
        # 联网（明确）
        ("联网搜索 MiniMax Music 3", DOMAIN_GENERAL),
        ("上网查查 ComfyUI 最新版本", DOMAIN_GENERAL),
        ("百度一下这个报错", DOMAIN_GENERAL),
        ("在线搜索 H3 Ref2VA 参数", DOMAIN_GENERAL),
        ("搜索一下网页版文档", DOMAIN_GENERAL),
        # 上下文兜底
        ("可以", DOMAIN_DRAMA),
        ("行吧", DOMAIN_DRAMA),
        ("好的", DOMAIN_DRAMA),
        ("嗯", DOMAIN_DRAMA),
        ("继续", DOMAIN_DRAMA),
        ("再来一版", DOMAIN_DRAMA),
        ("配乐要好听的", DOMAIN_DRAMA),
        ("BGM 换一个", DOMAIN_DRAMA),
        ("这样不行", DOMAIN_DRAMA),
        ("取消吧", DOMAIN_DRAMA),
        ("帮我看看", DOMAIN_DRAMA),
        ("随便聊聊", DOMAIN_DRAMA),
    ]

    @pytest.mark.parametrize("text,expected", CASES)
    def test_语料整体路由(self, text: str, expected: str):
        assert decide_domain(text).domain == expected

    def test_语料数量不少于60条(self):
        assert len(self.CASES) >= 60


class TestFx5DomainMisroutes:
    """FX5：带显式短剧锚点的句子不再落到音乐 / 联网领域（已实跑验证的 6 条误判）。"""

    @pytest.mark.parametrize(
        "text,expected",
        [
            ("接下来第3镜里女主唱歌，帮我重新生成分镜图", DOMAIN_DRAMA),
            ("给第5镜做个背景音乐", DOMAIN_DRAMA),
            ("把第2场的台词改成歌词的形式", DOMAIN_DRAMA),
            ("这个短剧的主题曲歌词帮我写进剧本", DOMAIN_DRAMA),
            ("在资产库里搜索苏晚的角色图", DOMAIN_DRAMA),
            ("帮我搜索一下项目里失败的任务", DOMAIN_DRAMA),
        ],
    )
    def test_短剧锚点不再误判为音乐或联网(self, text: str, expected: str):
        assert decide_domain(text).domain == expected
        assert decide_domain(text).wants_web_search is False

    @pytest.mark.parametrize(
        "text,expected",
        [
            # 正向对照：真正的写歌 / MV 串联 / 联网检索不能被这次改动带偏
            ("写一首关于夏天的歌", DOMAIN_MUSIC),
            ("把这首歌做成MV", DOMAIN_MV),
            ("写首歌再做成MV", DOMAIN_MUSIC),
            ("联网搜一下 MiniMax Music 3 是什么", DOMAIN_GENERAL),
            ("帮我搜索一下最近的 AI 短剧新闻", DOMAIN_GENERAL),
            ("导出成片", DOMAIN_DRAMA),
        ],
    )
    def test_正向对照不回归(self, text: str, expected: str):
        assert decide_domain(text).domain == expected

    def test_可以加音乐焦点仍走音乐(self):
        assert decide_domain("可以", focus_domain=DOMAIN_MUSIC).domain == DOMAIN_MUSIC

    @pytest.mark.parametrize(
        "text",
        [
            "在资产库里搜索苏晚的角色图",
            "帮我搜索一下项目里失败的任务",
            "搜索第3镜的分镜图状态",
            "搜一下角色图在哪",
        ],
    )
    def test_搜索项目内对象不算联网(self, text: str):
        assert is_web_search_request(text) is False
        assert decide_domain(text).wants_web_search is False
