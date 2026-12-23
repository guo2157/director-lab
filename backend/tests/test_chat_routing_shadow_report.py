"""RS6 影子期 routing-diff 报告脚本的测试。

脚本本身只读线上库，这里用临时 SQLite 库验证：
- v1 / v2 两类 diff 的分类口径（不把「规则无候选靠 LLM 兜底」误报成不一致）；
- 脏 payload、缺字段不中断报告；
- 只读模式确实不写库；
- 用户原文按会话、seq 正确配对。
"""
from __future__ import annotations

import importlib.util
import json
import sqlite3
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]


@pytest.fixture(scope="module")
def report_mod():
    path = REPO / "backend" / "scripts" / "chat_routing_shadow_report.py"
    spec = importlib.util.spec_from_file_location("dlab_shadow_report", path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def _make_db(path: Path, rows: list[tuple]) -> Path:
    """建一张最小 agent_message 表并写入 (session_id, seq, role, content, payload)。"""
    conn = sqlite3.connect(path)
    conn.execute(
        """
        CREATE TABLE agent_message (
            session_id TEXT NOT NULL,
            seq INTEGER NOT NULL,
            role TEXT NOT NULL,
            content TEXT,
            payload TEXT,
            created_at TEXT
        )
        """
    )
    conn.executemany(
        "INSERT INTO agent_message VALUES (?, ?, ?, ?, ?, ?)",
        [(s, q, r, c, p, "2026-12-22T10:00:00") for (s, q, r, c, p) in rows],
    )
    conn.commit()
    conn.close()
    return path


def _assistant(pipeline: str, *, intent=None, intent_key=None, rules=None, llm_calls=0):
    trace = {"pipeline": pipeline, "llm_calls": llm_calls, "v2_rules": rules}
    if intent is not None:
        trace["intent"] = intent
    if intent_key is not None:
        trace["intent_key"] = intent_key
    return json.dumps({"turn_trace": trace})


def _rules(intent_key: str, source: str = "rules"):
    return {"intent_key": intent_key, "source": source}


def test_v1_rule_differs_from_actual_is_flagged(report_mod, tmp_path):
    """v1 轮次：规则候选归一后与 v1 实际路由不同 → 记为阻塞项 v1_diff。"""
    db = _make_db(
        tmp_path / "a.db",
        [
            ("s1", 1, "user", "把台词改成歌词", None),
            ("s1", 2, "assistant", "", _assistant("v1", intent="query", rules=_rules("drama.pipeline"))),
        ],
    )
    report = report_mod.build_report(report_mod._load_turns(report_mod._open_readonly(db)))
    assert report["by_pipeline"] == {"v1": 1}
    assert report["kinds"] == {"v1_diff": 1}
    detail = report["details"][0]
    assert detail["rule"] == "drama.pipeline"
    assert detail["actual"] == "query"
    assert detail["user_text"] == "把台词改成歌词"


def test_v1_rule_is_normalized_before_comparison(report_mod, tmp_path):
    """v1 的 intent 是旧意图名，v2_rules 是 v2 键名：必须先归一再比。

    chat.answer 归一成 query，与 v1 实际 query 一致 → 不算阻塞项 v1_diff；
    但因 v2 键与 v1 意图字面不同，归为参考项 v1_fine。
    """
    db = _make_db(
        tmp_path / "b.db",
        [("s1", 1, "assistant", "", _assistant("v1", intent="query", rules=_rules("chat.answer")))],
    )
    report = report_mod.build_report(report_mod._load_turns(report_mod._open_readonly(db)))
    assert report["kinds"] == {"v1_fine": 1}
    assert "v1_diff" not in report["kinds"]


def test_v1_identical_names_are_fully_ok(report_mod, tmp_path):
    """映射表外的键与 v1 意图同名（字面完全一致）→ ok，不产生任何明细。"""
    db = _make_db(
        tmp_path / "b4.db",
        [("s1", 1, "assistant", "", _assistant("v1", intent="custom.intent", rules=_rules("custom.intent")))],
    )
    report = report_mod.build_report(report_mod._load_turns(report_mod._open_readonly(db)))
    assert report["kinds"] == {"ok": 1}
    assert report["details"] == []


def test_v1_finer_v2_key_is_reported_as_reference_only(report_mod, tmp_path):
    """归一后一致但 v2 键更细（drama.pipeline 与 query 同映射）→ v1_fine，不阻塞。"""
    db = _make_db(
        tmp_path / "b2.db",
        [
            ("s1", 1, "assistant", "", _assistant("v1", intent="query", rules=_rules("drama.next_step"))),
            ("s1", 2, "assistant", "", _assistant("v1", intent="generate_request", rules=_rules("music.song"))),
        ],
    )
    report = report_mod.build_report(report_mod._load_turns(report_mod._open_readonly(db)))
    assert report["kinds"] == {"v1_fine": 2}
    assert {d["kind"] for d in report["details"]} == {"v1_fine"}


def test_unknown_v2_key_is_not_silently_treated_as_match(report_mod, tmp_path):
    """映射表外的 v2 键原样参与比较，不会被静默当成一致。"""
    db = _make_db(
        tmp_path / "b3.db",
        [("s1", 1, "assistant", "", _assistant("v1", intent="query", rules=_rules("some.brand.new")))],
    )
    report = report_mod.build_report(report_mod._load_turns(report_mod._open_readonly(db)))
    assert report["kinds"] == {"v1_diff": 1}


def test_key_to_intent_matches_builtin(report_mod):
    """脚本内的 _KEY_TO_INTENT 必须与 builtin.py 同源，防止日后漂移导致误报/漏报。"""
    from app.services.chat.executors import builtin

    assert report_mod._KEY_TO_INTENT == builtin._KEY_TO_INTENT


def test_v1_no_rule_candidate_is_not_a_diff(report_mod, tmp_path):
    """规则无候选（fallback）时无从对比，不能算作不一致。"""
    db = _make_db(
        tmp_path / "c.db",
        [
            (
                "s1",
                1,
                "assistant",
                "",
                _assistant("v1", intent="generate_request", rules=_rules("chat.answer", "fallback"), llm_calls=1),
            )
        ],
    )
    report = report_mod.build_report(report_mod._load_turns(report_mod._open_readonly(db)))
    assert report["kinds"] == {"ok": 1}


def test_v2_overridden_and_fallback_are_separated(report_mod, tmp_path):
    """v2 轮次：规则有候选被推翻 → 关注；规则无候选靠 LLM → 预期，不算不一致。"""
    db = _make_db(
        tmp_path / "d.db",
        [
            ("s1", 1, "assistant", "", _assistant("v2", intent_key="music.song", rules=_rules("chat.answer"))),
            ("s1", 2, "assistant", "", _assistant("v2", intent_key="drama.generate", rules=_rules("chat.answer", "fallback"))),
            ("s1", 3, "assistant", "", _assistant("v2", intent_key="drama.pipeline", rules=_rules("drama.pipeline"))),
        ],
    )
    report = report_mod.build_report(report_mod._load_turns(report_mod._open_readonly(db)))
    assert report["by_pipeline"] == {"v2": 3}
    assert report["kinds"] == {"ok": 2, "v2_overridden": 1}
    assert report["details"][0]["rule"] == "chat.answer"
    assert report["details"][0]["actual"] == "music.song"


def test_bad_payload_and_missing_trace_are_skipped(report_mod, tmp_path):
    """坏 JSON、非对象 payload、无 turn_trace 的消息都不计入，也不报错。"""
    db = _make_db(
        tmp_path / "e.db",
        [
            ("s1", 1, "assistant", "", "not-json"),
            ("s1", 2, "assistant", "", "[1, 2]"),
            ("s1", 3, "assistant", "", json.dumps({"route_action": "x"})),
            ("s1", 4, "assistant", "", None),
            ("s1", 5, "assistant", "", _assistant("v1", intent="query", rules=_rules("chat.answer"))),
        ],
    )
    report = report_mod.build_report(report_mod._load_turns(report_mod._open_readonly(db)))
    # 本例只关心「脏数据被跳过」：分类归属由其它用例覆盖，这里不绑定。
    assert report["total"] == 1
    assert sum(report["kinds"].values()) == 1


def test_user_text_pairs_within_session_not_across_sessions(report_mod, tmp_path):
    """用户原文只取同会话内更早的最近一条，不串会话。"""
    db = _make_db(
        tmp_path / "f.db",
        [
            ("s1", 1, "user", "会话一的话", None),
            ("s2", 1, "user", "会话二的话", None),
            ("s1", 2, "assistant", "", _assistant("v1", intent="query", rules=_rules("chat.answer"))),
            ("s2", 2, "assistant", "", _assistant("v1", intent="query", rules=_rules("chat.answer"))),
        ],
    )
    turns = report_mod._load_turns(report_mod._open_readonly(db))
    assert [t["user_text"] for t in turns] == ["会话一的话", "会话二的话"]


def test_unknown_pipeline_is_reported_as_untracked(report_mod, tmp_path):
    db = _make_db(
        tmp_path / "g.db",
        [("s1", 1, "assistant", "", _assistant("v0", intent="query", rules=_rules("chat.answer")))],
    )
    report = report_mod.build_report(report_mod._load_turns(report_mod._open_readonly(db)))
    assert report["kinds"] == {"untracked": 1}


def test_report_does_not_write_database(report_mod, tmp_path):
    """报告必须只读：跑完后库文件字节不变。"""
    db = _make_db(
        tmp_path / "h.db",
        [("s1", 1, "assistant", "", _assistant("v1", intent="query", rules=_rules("drama.pipeline")))],
    )
    before = db.read_bytes()
    conn = report_mod._open_readonly(db)
    try:
        with pytest.raises(sqlite3.OperationalError):
            conn.execute("DELETE FROM agent_message")
    finally:
        conn.close()
    assert db.read_bytes() == before


def test_main_reports_missing_database(report_mod, tmp_path, capsys):
    assert report_mod.main(["--db", str(tmp_path / "missing.db")]) == 2
    assert "不存在" in capsys.readouterr().err


def test_main_rejects_database_without_message_table(report_mod, tmp_path):
    db = tmp_path / "empty.db"
    sqlite3.connect(db).close()
    assert report_mod.main(["--db", str(db)]) == 2


def test_main_json_output_roundtrips(report_mod, tmp_path, capsys):
    db = _make_db(
        tmp_path / "i.db",
        [("s1", 1, "assistant", "", _assistant("v2", intent_key="music.song", rules=_rules("chat.answer")))],
    )
    assert report_mod.main(["--db", str(db), "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["total"] == 1
    assert data["kinds"] == {"v2_overridden": 1}


@pytest.mark.parametrize(
    ("v2_turns", "diffs", "ready"),
    [
        (30, 0, True),
        (29, 0, False),
        (30, 1, False),
    ],
)
def test_shadow_gate_requires_thirty_v2_turns_and_no_diffs(
    report_mod, tmp_path, capsys, v2_turns, diffs, ready
):
    """RS6 第二步后门槛 = v2 轮次 ≥30 且无待定性条目；存量 v1 轮次不计入门槛。"""
    rows: list[tuple] = []
    seq = 1
    for _ in range(v2_turns):
        rows.append(("s1", seq, "assistant", "", _assistant("v2", intent_key="chat.answer", rules=_rules("chat.answer"))))
        seq += 1
    for _ in range(5):
        rows.append(("s1", seq, "assistant", "", _assistant("v1", intent="query", rules=_rules("chat.answer"))))
        seq += 1
    for _ in range(diffs):
        rows.append(("s1", seq, "assistant", "", _assistant("v2", intent_key="drama.pipeline", rules=_rules("chat.answer"))))
        seq += 1
    db = _make_db(tmp_path / "j.db", rows)
    assert report_mod.main(["--db", str(db), "--show", "0"]) == 0
    out = capsys.readouterr().out
    # 不一致的那条本身也是 v2 轮次，所以 v2 总数 = 一致轮次 + 不一致轮次。
    assert f"v2 轮次 {v2_turns + diffs}/30" in out
    assert ("已满足 RS6 第二步" in out) is ready
