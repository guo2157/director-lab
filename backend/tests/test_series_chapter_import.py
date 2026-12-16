"""P2 小说导入 / 切章 / 手写章节验收测试。

覆盖计划 §10 的切章边界用例、内容类型识别、只追加到末尾、目标值写入项目 settings。
"""
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import sessionmaker

from app.core.database import make_engine
from app.main import app
from app.models import Base, SeriesEpisode, SeriesImportBatch, ids
from app.services.script_chunker import cn_to_int
from app.services.series import chapter_import_service as svc
from app.services.series.script_submission_service import chars_budget


# ---------------------------------------------------------------- fixtures / helpers


@pytest.fixture()
def env(tmp_path, monkeypatch):
    engine = make_engine(f"sqlite:///{tmp_path / 'chapter.db'}")
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)

    import app.core.database as db_mod

    monkeypatch.setattr(db_mod, "engine", engine)
    monkeypatch.setattr(db_mod, "SessionLocal", factory)

    client = TestClient(app)
    yield client, factory, tmp_path
    engine.dispose()


def _small_settings(window: int = 6000):
    return SimpleNamespace(
        llm_context_window_tokens=window,
        llm_input_budget_ratio=0.6,
        llm_cjk_token_factor=1.2,
        llm_other_token_factor=0.3,
    )


def _create_series(client: TestClient, name: str = "小说测试") -> str:
    r = client.post("/api/series", json={"name": name})
    assert r.status_code == 201, r.text
    return r.json()["id"]


# ---------------------------------------------------------------- 中文数字与解码


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("一百零二", 102),
        ("四八二", 482),
        ("１２", 12),
        ("一万零二百", 10200),
        ("十", 10),
        ("二十三", 23),
        ("3", 3),
    ],
)
def test_cn_to_int_extended(raw, expected):
    assert cn_to_int(raw) == expected


def test_decode_gbk_utf16_bom_utf8_sig_equal():
    sample = "第一章 开端\n林动走进房间。\n第二章 转折\n苏婉抬起头。\n"
    expected, _ = svc.clean_text(sample)
    for data, enc, filename in [
        (sample.encode("gbk"), "gb18030", "a.txt"),
        (b"\xff\xfe" + sample.encode("utf-16-le"), "utf-16", "a.txt"),
        (sample.encode("utf-8-sig"), "utf-8-sig", "a.md"),
    ]:
        decoded = svc.decode_upload(data, filename)
        assert decoded["text"] == expected
        assert decoded["encoding"] == enc


def test_clean_text_handles_fullwidth_indent_and_crlf():
    raw = "第一行\r\n\u3000\u3000第二行\xa0\xa0\r\n\r\n\r\n\r\n第三行\r\n"
    cleaned, log = svc.clean_text(raw)
    assert "\r" not in cleaned
    assert "\u3000" not in cleaned and "\xa0" not in cleaned
    assert cleaned == "第一行\n第二行\n\n第三行"
    assert log["newlines_normalized"] >= 1
    assert log["removed_indent_chars"] > 0
    assert log["collapsed_blank_runs"] > 0


def test_decode_rejects_unknown_extension():
    from app.services.errors import invalid_request
    from fastapi import HTTPException

    with pytest.raises(HTTPException):
        svc.decode_upload(b"abc", "a.pdf")
    assert invalid_request is not None


# ---------------------------------------------------------------- 切章边界用例


def test_body_mentioning_chapter_does_not_split():
    text = (
        "第一章 开端\n"
        "林动坐在灯下看书。\n"
        "他翻到第三章，看到夹在其中的纸条。\n"
        "窗外下起了雨。\n"
    )
    preview = svc.split_chapters(text)
    assert preview["chapter_count"] == 1
    assert preview["chapters"][0]["number"] == 1


@pytest.mark.parametrize(
    "heading,number",
    [
        ("第一百零二章 少年出山", 102),
        ("第四八二章 夜雨", 482),
        ("第１２章 归来", 12),
    ],
)
def test_chinese_and_fullwidth_chapter_numbers(heading, number):
    text = f"{heading}\n这是一段正文。\n"
    preview = svc.split_chapters(text)
    assert preview["chapter_count"] == 1
    assert preview["chapters"][0]["number"] == number
    assert preview["chapters"][0]["title"] == heading


def test_toc_page_of_50_headings_does_not_create_50_empty_chapters():
    text = "\n".join(f"第{i}章" for i in range(1, 51)) + "\n"
    preview = svc.split_chapters(text)
    assert preview["chapter_count"] < 50
    assert any(w["code"] == "toc_discarded" for w in preview["warnings"])


def test_special_chapters_each_become_episode():
    text = (
        "楔子\n雪夜里传来一声钟响。\n"
        "番外一 归来\n多年以后的春天。\n"
        "尾声\n故事到这里结束。\n"
    )
    preview = svc.split_chapters(text)
    assert preview["chapter_count"] == 3
    titles = [c["title"] for c in preview["chapters"]]
    assert titles == ["楔子", "番外一 归来", "尾声"]


def test_volume_and_chapter_same_line():
    text = (
        "第一卷 少年行\n"
        "第一卷 第一章 开端\n少年走出山村。\n"
        "第一卷 第二章 出山\n他第一次看见大海。\n"
    )
    preview = svc.split_chapters(text)
    assert preview["chapter_count"] == 2
    assert [c["number"] for c in preview["chapters"]] == [1, 2]
    assert any(w["code"] == "volume_hierarchy" for w in preview["warnings"])


def test_low_confidence_when_missing_chapter_word():
    text = "第286\n他推开门。\n"
    preview = svc.split_chapters(text)
    assert preview["chapter_count"] == 1
    ch = preview["chapters"][0]
    assert ch["confidence"] == "low"
    assert any(w["code"] == "low_confidence_heading" for w in ch["warnings"])


def test_heading_over_30_chars_treated_as_body():
    long_line = "第一章 " + "这是一个非常非常非常非常非常非常非常非常长的标题行内容啊"
    assert len(long_line) > 30
    text = f"第一章 开端\n开头正文。\n{long_line}\n后续正文。\n"
    preview = svc.split_chapters(text)
    assert preview["chapter_count"] == 1
    assert long_line in preview["chapters"][0]["text"]


def test_short_gap_suggests_merge():
    text = "第一章 一\n很短。\n第二章 二\n也很短。\n"
    preview = svc.split_chapters(text)
    assert preview["chapter_count"] == 2
    assert preview["chapters"][1]["suggest_merge"] is True
    assert any(w["code"] == "short_gap" for w in preview["chapters"][1]["warnings"])
    assert preview["chapters"][1]["confidence"] == "medium"


def test_english_chapter_headings():
    text = "Chapter 12\nSomething happens.\nChapter 13\nThen more.\n"
    preview = svc.split_chapters(text)
    assert preview["chapter_count"] == 2
    assert [c["number"] for c in preview["chapters"]] == [12, 13]
    assert preview["chapters"][0]["title"] == "Chapter 12"


def test_no_heading_500k_text_splits_by_budget():
    settings = _small_settings(window=6000)
    budget = chars_budget(settings)
    assert budget > 0
    paragraph = "他在山路上走了很久，风声穿过树林，远处传来隐约的钟声。" * 4 + "\n"
    text = paragraph * ((500_000 // len(paragraph)) + 1)
    assert len(text) >= 500_000
    preview = svc.split_chapters(text, "auto", settings=settings)
    assert preview["chapter_count"] > 1
    assert any(w["code"] == "budget_split" for w in preview["warnings"])
    for ch in preview["chapters"]:
        assert len(ch["text"]) <= budget


def test_over_budget_single_chapter_gives_split_suggestion():
    settings = _small_settings(window=6000)
    heading = "第一章 长夜\n"
    body = "这是很长的一段正文。" * 1200
    text = heading + body
    preview = svc.split_chapters(text, "auto", settings=settings)
    assert preview["chapter_count"] == 1
    ch = preview["chapters"][0]
    assert ch["over_budget"] is True
    assert ch["suggested_segments"] >= 2
    assert any(w["code"] == "over_budget" for w in ch["warnings"])
    # 不静默截断：原文完整保留在预览结果里
    assert ch["text"] == text


# ---------------------------------------------------------------- 内容类型识别


def test_classify_content_script_outline_novel():
    script = "第1集\n场次1 夜 房间\n林动：你来了。\n苏婉：我来了。\n场次2 日 街道\n林动：走吧。\n"
    assert svc.classify_content(script, allow_llm=False) == "script"

    outline = "\n".join(
        ["- 第一章：少年出山", "- 第二章：初入宗门", "1. 结识好友", "2. 遭遇挫折", "3. 拜师学艺"]
    )
    assert svc.classify_content(outline, allow_llm=False) == "outline"

    novel = (
        "第一章 开端\n"
        "山村的清晨总是来得很早，雾气缠绕在树梢之间，院子里传来劈柴的声音。"
        "少年放下手里的木桶，抬头望向远方的山峦，心里想着外面的世界究竟是什么模样。"
        "他沿着熟悉的小路一直走，脚下的石子硌得生疼，却一步也没有停下。\n"
        "村口的老槐树下坐着几位老人，他们低声谈论着今年的收成和山外的见闻。"
        "阳光透过枝叶洒下来，在地上投出斑驳的影子，风一吹便轻轻晃动，像水面的波纹。\n"
        "少年站了片刻，把肩上的包袱紧了紧，转过身朝那条通向山外的大路走去。"
        "他的脚步越来越快，背影渐渐消失在晨雾深处，只留下身后一串浅浅的脚印。"
    )
    assert svc.classify_content(novel, allow_llm=False) == "novel"


def test_classify_gray_zone_uses_llm(monkeypatch):
    # 中等对白比例 → 灰区；mock LLM 返回 outline
    gray = "\n".join(["林动：你好。", "他点了点头。", "苏婉：再见。"] + ["山风吹过原野。"] * 12)
    assert svc._classify_by_rules(gray)["gray"] is True

    class FakeClient:
        def chat_json(self, system, user, **kwargs):
            return {"kind": "outline"}

    monkeypatch.setattr("app.integrations.llm.LLMClient", FakeClient)
    assert svc.classify_content(gray, allow_llm=True) == "outline"


# ---------------------------------------------------------------- 接口与落库


def test_preview_import_30_chapters_preserves_text(env):
    client, factory, _ = env
    series_id = _create_series(client, "三十章")
    chapters_src = []
    for i in range(1, 31):
        chapters_src.append(f"第{i}章 标题{i}\n这是第{i}章的正文，内容完全不改。\n")
    raw = "".join(chapters_src)
    cleaned, _ = svc.clean_text(raw)

    # 上传预览（multipart）
    r = client.post(
        f"/api/series/{series_id}/chapters/preview",
        files={"file": ("novel.txt", raw.encode("utf-8"), "text/plain")},
        data={"split_rule": "auto"},
    )
    assert r.status_code == 200, r.text
    preview = r.json()
    assert preview["chapter_count"] == 30
    assert preview["encoding"] == "utf-8"
    assert len(preview["chapters"]) == 30

    # 按预览导入
    payload = {
        "chapters": [{"title": c["title"], "text": c["text"]} for c in preview["chapters"]],
        "filename": "novel.txt",
        "encoding": preview["encoding"],
        "split_rule": "auto",
        "raw_text": raw,
    }
    r = client.post(f"/api/series/{series_id}/chapters/import", json=payload)
    assert r.status_code == 201, r.text
    body = r.json()
    assert len(body["episodes"]) == 30
    assert [e["episode_number"] for e in body["episodes"]] == list(range(1, 31))
    assert "".join(e["chapter_text"] for e in body["episodes"]) == cleaned
    for e in body["episodes"]:
        assert e["source_kind"] == "import"
        assert e["content_kind"] == "novel"
        assert e["generation_status"] == "not_started"
        assert e["chapter_hash"]
        assert e["import_batch_id"] == body["batch_id"]

    db = factory()
    try:
        batch = db.get(SeriesImportBatch, body["batch_id"])
        assert batch is not None and batch.chapter_count == 30
        assert batch.raw_text_path and batch.raw_text_path.endswith(".txt")
        assert db.query(SeriesEpisode).filter(SeriesEpisode.series_id == series_id).count() == 30
    finally:
        db.close()


def test_import_only_appends_after_existing_episodes(env):
    client, _, _ = env
    series_id = _create_series(client, "追加测试")
    for i in range(1, 11):
        r = client.post(
            f"/api/series/{series_id}/episodes",
            json={"episode_number": i, "title": f"已有第{i}集"},
        )
        assert r.status_code == 201, r.text

    r = client.post(
        f"/api/series/{series_id}/chapters/import",
        json={"chapters": [{"title": "新章一", "text": "内容一"}, {"title": "新章二", "text": "内容二"}]},
    )
    assert r.status_code == 201, r.text
    numbers = [e["episode_number"] for e in r.json()["episodes"]]
    assert numbers == [11, 12]

    r = client.post(
        f"/api/series/{series_id}/chapters",
        json={"title": "手写第三章", "text": "这是手写大纲。\n- 事件一\n- 事件二"},
    )
    assert r.status_code == 201, r.text
    ep = r.json()
    assert ep["episode_number"] == 13
    assert ep["source_kind"] == "manual"
    assert ep["content_kind"] == "outline"


def test_patch_episode_chapter_returns_stale_affected(env):
    client, _, _ = env
    series_id = _create_series(client, "修改章节")
    r = client.post(
        f"/api/series/{series_id}/chapters/import",
        json={
            "chapters": [
                {"title": "第一章", "text": "第一章\n原文一"},
                {"title": "第二章", "text": "第二章\n原文二"},
            ]
        },
    )
    assert r.status_code == 201, r.text
    eps = r.json()["episodes"]
    r = client.patch(
        f"/api/episodes/{eps[0]['id']}/chapter",
        json={"title": "第一章 新标题", "text": "第一章\n修改后的原文"},
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["chapter_title"] == "第一章 新标题"
    assert body["stale_affected"] == [eps[0]["id"], eps[1]["id"]]
    assert body["is_stale"] is True


def test_ensure_project_carries_series_targets(env):
    client, factory, _ = env
    series_id = _create_series(client, "目标值")
    r = client.post(f"/api/series/{series_id}/episodes", json={"episode_number": 1, "title": "一"})
    assert r.status_code == 201, r.text
    episode_id = r.json()["id"]

    db = factory()
    try:
        from app.models import Series, SeriesEpisode
        from app.services.series.continue_service import ensure_project

        series = db.get(Series, series_id)
        episode = db.get(SeriesEpisode, episode_id)
        project = ensure_project(db, series, episode)
        assert project.settings["episode_duration_target"] == series.target_episode_seconds == 120
        assert project.settings["target_shots_min"] == 20
        assert project.settings["target_shots_max"] == 30
        db.commit()
    finally:
        db.close()


def test_preview_requires_file_or_text(env):
    client, _, _ = env
    series_id = _create_series(client, "空请求")
    r = client.post(f"/api/series/{series_id}/chapters/preview", data={"split_rule": "auto"})
    assert r.status_code == 400, r.text


def test_script_episode_heading_with_exclamation_and_end_marker():
    """单集剧本「第一集：标题！」应作为一章标题；结尾「第一集 完」不能另起空章。"""
    text = (
        "《深渊猎人：唯一进化者》\n"
        "第一集：F级废物，死亡副本！\n"
        "类型： 日式热血奇幻 / 都市异界 / 系统升级\n"
        "一、世界观背景\n"
        "十年前，世界各地突然出现大量神秘空间裂缝。\n"
        "场景1：城市废墟 · 夜 · 外\n"
        "林夜：\"等一下。你们有没有听到什么声音？\"\n"
        "赵坤：\"按照计划行动。\"\n"
        "第一集 完\n"
    )
    preview = svc.split_chapters(text, "auto")
    assert preview["chapter_count"] == 1
    ch = preview["chapters"][0]
    assert ch["title"] == "第一集：F级废物，死亡副本！"
    assert ch["number"] == 1
    assert ch["text"] == text.strip()
    assert svc.classify_content(text, allow_llm=False) == "script"


def test_markdown_heading_and_script_content_not_split_into_many_lines():
    """md 标题（# / ** 包裹）能识别；剧本类场景内容不按顶格短行切出几十个假章节。"""
    md = (
        "# 《深渊猎人：唯一进化者》\n"
        "## 第一集：F级废物，死亡副本！\n"
        "**类型：** 日式热血奇幻\n"
        "场景1：城市废墟 · 夜 · 外\n"
        "林夜：等一下。\n"
        "第一集 完\n"
    )
    preview = svc.split_chapters(md, "auto")
    assert preview["chapter_count"] == 1
    assert preview["chapters"][0]["title"] == "第一集：F级废物，死亡副本！"
    assert not any(w["code"] == "fallback_top_lines" for w in preview["warnings"])

    # 无章节标题但含多个场景标记的剧本正文：走预算整段，不按顶格短行切成几十章
    script_like = "\n".join(
        [f"场景{i}：地下遗迹 · 内" for i in range(1, 10)]
        + ["镜头设计：缓慢推进", "林夜", "赵坤", "苏沐雪", "警报声响起"]
    )
    p2 = svc.split_chapters(script_like, "auto")
    assert p2["chapter_count"] == 1
    assert not any(w["code"] == "fallback_top_lines" for w in p2["warnings"])
