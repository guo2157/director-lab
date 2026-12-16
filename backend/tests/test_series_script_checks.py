"""P4 代码检查测试：守恒、格式、实体表（别名/表外）、预算、造型行不产生角色「造型」。"""
from app.services import dialogue_audit, script_writing
from app.services.script_chunker import SECTION_LINE_RE
from app.services.series import script_checks as checks

VALID_SCRIPT = """第1集
场次1 夜·山门
造型：林动=受伤，苏婉=常服
山门前，林动捂着左臂，苏婉站在石阶上。
林动：你来了。
苏婉：我来了，你的伤怎么样？
场次2 日·屋内
苏婉为林动包扎伤口。
林动：多谢。
"""

ENTITIES = [
    {"canonical_name": "林动", "aliases": ["小动"], "asset_type": "character"},
    {"canonical_name": "苏婉", "aliases": [], "asset_type": "character"},
    {"canonical_name": "李明", "aliases": ["阿明"], "asset_type": "character"},
]


def test_parse_costume_lines():
    rows = checks.parse_costume_lines(VALID_SCRIPT)
    assert rows == [
        ("场次1 夜·山门", "林动", "受伤"),
        ("场次1 夜·山门", "苏婉", "常服"),
    ]


def test_costume_line_not_extracted_as_speaker_or_dialogue():
    assert script_writing._regex_characters(VALID_SCRIPT) == ["林动", "苏婉"]
    assert "林动=受伤，苏婉=常服" not in script_writing._regex_dialogues(VALID_SCRIPT)
    # dialogue_audit 抽取也不把造型当成说话人
    items = dialogue_audit.extract_dialogues(VALID_SCRIPT)
    assert all(i.speaker != "造型" for i in items)
    assert {i.speaker for i in items} == {"林动", "苏婉"}
    # verify_normalize_output 不要求保留角色「造型」
    res = script_writing.verify_normalize_output({"normalized_text": VALID_SCRIPT}, VALID_SCRIPT)
    assert res["checks"]["characters_preserved"] is True
    assert res["checks"]["blocked"] is False


def test_source_index_classifies_costume_line():
    from app.services.source_index import build_source_index

    idx = build_source_index(VALID_SCRIPT, script_version_id="sv1", version=1)
    costume_blocks = [b for b in idx.blocks if b.kind == "costume"]
    assert len(costume_blocks) == 1
    assert costume_blocks[0].text.strip().startswith("造型")


def test_format_check_valid_and_invalid():
    ok = checks.check_format(VALID_SCRIPT)
    assert ok["issues"] == []

    bad = "场次1 夜里\n林动：你好。\n"
    res = checks.check_format(bad)
    rules = [i["rule"] for i in res["issues"]]
    assert rules.count("format") >= 2  # 缺第X集 + 场次格式不对


def test_entities_alias_error_and_unknown_candidate():
    text = VALID_SCRIPT + "阿明：我来了。\n王五：还有我。\n"
    res = checks.check_entities(text, ENTITIES)
    issues = res["issues"]
    alias_issue = next(i for i in issues if i.get("used_alias") == "阿明")
    assert alias_issue["rule"] == "unknown_entity"
    assert alias_issue["expected"] == "使用标准名「李明」"
    assert "阿明" in alias_issue["evidence"]
    assert alias_issue["fix_hint"] == "替换为标准名"
    # 表外名字（路人/群演/本集局部角色）不阻断，只告警并列入新实体候选
    assert not any(i.get("unknown_name") == "王五" for i in issues)
    unknown = next(w for w in res["warnings"] if w.get("unknown_name") == "王五")
    assert unknown["rule"] == "unknown_entity"
    assert unknown["severity"] == "warning"
    assert any(c["name"] == "王五" for c in res["new_entity_candidates"])
    # 造型行里的名字是角色名，不报「造型」未知
    assert not any("造型" in i["evidence"] for i in issues + res["warnings"])


def test_budget_over_target_gives_split_suggestion():
    lines = ["第1集", "场次1 夜·房间", "造型：林动=常服"]
    for i in range(80):
        lines.append(f"林动：这是第{i}句非常长的对话内容，我们一直在讨论一件非常重要的事情。")
    text = "\n".join(lines) + "\n"
    res = checks.check_budget(text, {
        "target_episode_seconds": 120, "target_shots_min": 20, "target_shots_max": 30
    })
    # 超预算只告警不阻断：守恒检查要求保留全部对白，回灌无法靠压对白消除
    assert res["issues"] == []
    warning = next(w for w in res["warnings"] if w["rule"] == "budget_over_target")
    assert warning["suggested_segments"] >= 2
    assert res["stats"]["est_seconds"] > 120
    # 表外实体 + 超预算都不阻断
    report = checks.run_code_checks(
        VALID_SCRIPT + "王五：还有我。\n",
        baseline_text=VALID_SCRIPT + "王五：还有我。\n",
        entities=ENTITIES,
        targets={"target_episode_seconds": 1, "target_shots_min": 1, "target_shots_max": 1},
        round=1,
    )
    assert report["passed"] is True


def test_run_code_checks_passed_and_evaluate_does_not_block():
    report = checks.run_code_checks(
        VALID_SCRIPT,
        baseline_text=VALID_SCRIPT,
        entities=ENTITIES,
        targets={"target_episode_seconds": 120, "target_shots_min": 1, "target_shots_max": 30},
        round=1,
        evaluate_ref={"overall_score": 1},
    )
    assert report["passed"] is True
    assert report["issues"] == []
    assert report["evaluate_ref"] == {"overall_score": 1}
    assert report["stats"]["est_seconds"] > 0
    assert report["stats"]["est_shots"] > 0


def test_duplicate_dialogue_warning_and_short_ignored():
    text = VALID_SCRIPT + "林动：你来了。\n林动：嗯。\n林动：嗯。\n"
    res = checks.check_format(text)
    dup = [w for w in res["warnings"] if w["rule"] == "duplicate_dialogue"]
    assert len(dup) == 1
    assert "你来了" in dup[0]["evidence"]
