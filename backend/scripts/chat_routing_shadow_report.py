"""RS6 影子期报告：只读统计已落库对话的 routing-diff（规则候选 vs 最终裁决）。

背景（docs/refactor/director_chat_turn_restructure_plan_v2.md §RS6）：
影子期门槛原为「≥30 轮真实对话 + routing-diff 全量人工复核，不一致逐条定性」；
**RS6 第二步已删除 v1 入口（chat_v1）**，v1 链路不可达，门槛改按 **v2 轮次 ≥30 且无阻塞项** 计，
存量 v1 轮次照常统计与归类（v1_diff / v1_fine）仅供回溯，不再计入轮数门槛。
每轮助手消息的 payload.turn_trace 已经带全所需字段：
- pipeline：v1 / v2
- v2_rules：只读规则候选的审计结果（v1、v2 两条链路都会写）
- v1 链路另有 handled_by / domain / intent：v1 实际由谁接住
- v2 链路另有 intent_key / action / domain：v2 最终裁决

因此本脚本不需要线上开关配合，直接从库里读即可。

**只读**：以 SQLite 只读模式（mode=ro）独立打开数据库文件，不 import app，
不触发应用启动、引擎创建或任何写入；可在线上服务运行期间执行。

用法（在 backend 目录执行）：
    .venv/scripts/python scripts/chat_routing_shadow_report.py            # 默认库
    .venv/scripts/python scripts/chat_routing_shadow_report.py --db data/x.db
    .venv/scripts/python scripts/chat_routing_shadow_report.py --show 0   # 只看汇总

退出码：0 = 正常生成报告（无论是否存在不一致）；2 = 数据库不可读。

两类 diff 的含义不同，分开统计，不要合并成一张表：
- v1 会话：v2_rules.intent_key 对比 v1 实际路由（turn_trace.intent）。
  两边命名体系不同：intent 是 v1 意图名（query / generate_request …），
  v2_rules.intent_key 是 v2 键名（chat.answer / drama.pipeline …），不能直接比较。
  本脚本按 _KEY_TO_INTENT（与 app/services/chat/executors/builtin.py 同源，
  由 tests/test_chat_routing_shadow_report.py 锁死一致）把 v2 键归一成 v1 意图名：
  - 归一后仍不同 → v1_diff（强信号，需人工定性是「现状判错」还是「规则漏判」）；
  - 归一后相同、但 v2 键不同 → v1_fine（弱信号：多个 v2 键映射到同一 v1 意图，
    属预期细化，不计入阻塞门槛，仅供人工参考）。
  仅统计 source != fallback 的轮次（fallback 表示规则无候选，本就无从对比）。
- v2 会话：v2_rules.intent_key 对比 intent_key（v2 最终裁决，同一命名体系）。
  规则有候选却被推翻 → v2_overridden，需关注；
  规则无候选（fallback）靠 LLM 兜底 → 预期行为，不算不一致。

R2 口径（v2 每轮 LLM 调用数 ≤ v1 同轮）：v1 中 llm_calls==0 的轮次，
其影子规则不应是 fallback —— 否则说明 v2 会在 v1 零调用的轮次上也去调 LLM。
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from collections import Counter
from pathlib import Path

PIPELINE_V1 = "v1"
PIPELINE_V2 = "v2"
SOURCE_FALLBACK = "fallback"
# 影子期的轮数门槛（方案 §RS6 前置条件 2）。
SHADOW_MIN_TURNS = 30
# RS6 第二步已删除 v1 旧入口（chat_v1）：v1 链路物理不可达，门槛改按 v2 轮次计；
# 原「v1 轮次 ≥30」对存量 v1 轮次仍照常统计、照常归类 v1_diff / v1_fine（不丢历史）。
# 逐轮一致性按 v2 口径判定（规则有候选却被推翻 → v2_overridden；规则无候选靠 LLM → ok）。

# v2 intent_key → v1 意图名。与 app/services/chat/executors/builtin.py::_KEY_TO_INTENT
# 同源；本脚本不 import app（避免触发应用启动），故在此复制一份，
# 一致性由 tests/test_chat_routing_shadow_report.py::test_key_to_intent_matches_builtin 锁死。
_KEY_TO_INTENT = {
    "chat.answer": "query",
    "chat.clarify": "ambiguous",
    "chat.reject": "unsafe",
    "drama.generate": "generate_request",
    "drama.pipeline": "pipeline_action",
    "drama.next_step": "query",
    "drama.video_workflow": "generate_request",
    "drama.goal_control": "query",
    "music.song": "generate_request",
    "mv.make": "generate_request",
    "general.search": "query",
}


def _to_v1_intent(intent_key: str | None) -> str | None:
    """把 v2 键名归一成 v1 意图名；未知键原样返回（视为强差异，不静默吞掉）。"""
    if intent_key is None:
        return None
    return _KEY_TO_INTENT.get(intent_key, intent_key)


def _open_readonly(db_path: Path) -> sqlite3.Connection:
    """以只读模式打开 SQLite；库文件不存在时抛 FileNotFoundError。"""
    if not db_path.is_file():
        raise FileNotFoundError(f"数据库文件不存在：{db_path}")
    uri = f"{db_path.resolve().as_uri()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=30)
    conn.row_factory = sqlite3.Row
    return conn


def _load_json(raw: object) -> dict:
    """payload 列反序列化；坏数据返回空字典，不让单条脏数据中断整份报告。"""
    if not raw:
        return {}
    if isinstance(raw, dict):
        return raw
    try:
        value = json.loads(str(raw))
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _load_turns(conn: sqlite3.Connection) -> list[dict]:
    """读取所有带 turn_trace 的助手消息，按会话、seq 升序返回。

    用户原文取同会话中 seq 小于该助手消息的最近一条 user 消息。
    """
    rows = conn.execute(
        """
        SELECT session_id, seq, role, content, payload, created_at
        FROM agent_message
        WHERE role IN ('user', 'assistant')
        ORDER BY session_id ASC, seq ASC
        """
    ).fetchall()

    turns: list[dict] = []
    last_user: dict[str, str] = {}
    for row in rows:
        session_id = row["session_id"]
        if row["role"] == "user":
            last_user[session_id] = (row["content"] or "").strip()
            continue
        payload = _load_json(row["payload"])
        trace = payload.get("turn_trace")
        if not isinstance(trace, dict):
            continue
        turns.append(
            {
                "session_id": session_id,
                "seq": row["seq"],
                "created_at": row["created_at"],
                "user_text": last_user.get(session_id, ""),
                "reply_to": payload.get("reply_to"),
                "trace": trace,
            }
        )
    return turns


def _rule_key(trace: dict) -> str | None:
    """影子规则候选的 intent_key；规则无候选时返回 None。"""
    rules = trace.get("v2_rules")
    if not isinstance(rules, dict) or rules.get("source") == SOURCE_FALLBACK:
        return None
    return rules.get("intent_key")


def _classify(turn: dict) -> dict:
    """把一轮对话归类为一致 / 需定性 / 预期兜底 / LLM 超额 / 无追踪。"""
    trace = turn["trace"]
    pipeline = trace.get("pipeline")
    rules = trace.get("v2_rules")
    rule_key = _rule_key(trace)
    has_rules = isinstance(rules, dict) and rules.get("source") != SOURCE_FALLBACK

    if pipeline == PIPELINE_V1:
        actual = trace.get("intent")
        if rule_key is None or not actual:
            return {"kind": "ok", "rule": rule_key, "actual": actual}
        if _to_v1_intent(rule_key) != actual:
            return {"kind": "v1_diff", "rule": rule_key, "actual": actual}
        if rule_key != actual:
            # 归一后一致，但 v2 键比 v1 意图更细：预期细化，仅作参考。
            return {"kind": "v1_fine", "rule": rule_key, "actual": actual}
        return {"kind": "ok", "rule": rule_key, "actual": actual}

    if pipeline == PIPELINE_V2:
        final = trace.get("intent_key")
        if has_rules and rule_key != final:
            return {"kind": "v2_overridden", "rule": rule_key, "actual": final}
        return {"kind": "ok", "rule": rule_key, "actual": final}

    return {"kind": "untracked", "rule": rule_key, "actual": None}


def _short(text: str, limit: int = 40) -> str:
    text = " ".join((text or "").split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def build_report(turns: list[dict]) -> dict:
    """把逐轮分类结果汇总成报告数据。"""
    by_pipeline: Counter[str] = Counter()
    kinds: Counter[str] = Counter()
    details: list[dict] = []
    for turn in turns:
        pipeline = turn["trace"].get("pipeline") or "unknown"
        by_pipeline[pipeline] += 1
        result = _classify(turn)
        kinds[result["kind"]] += 1
        if result["kind"] != "ok":
            details.append(
                {
                    "kind": result["kind"],
                    "pipeline": pipeline,
                    "session_id": turn["session_id"],
                    "seq": turn["seq"],
                    "created_at": turn["created_at"],
                    "user_text": turn["user_text"],
                    "rule": result["rule"],
                    "actual": result["actual"],
                    "handled_by": turn["trace"].get("handled_by"),
                    "source": (turn["trace"].get("v2_rules") or {}).get("source"),
                }
            )
    return {
        "total": len(turns),
        "by_pipeline": dict(by_pipeline),
        "kinds": dict(kinds),
        "details": details,
    }


def _print_report(report: dict, show: int) -> None:
    total = report["total"]
    by_pipeline = report["by_pipeline"]
    kinds = report["kinds"]
    print("=" * 72)
    print("RS6 影子期 routing-diff 报告（只读）")
    print("=" * 72)
    print(f"带 turn_trace 的对话轮次：{total}")
    for name in (PIPELINE_V1, PIPELINE_V2):
        print(f"  {name}：{by_pipeline.get(name, 0)}")
    other = {k: v for k, v in by_pipeline.items() if k not in (PIPELINE_V1, PIPELINE_V2)}
    if other:
        print(f"  其他：{other}")

    print("-" * 72)
    v1_diff = kinds.get("v1_diff", 0)
    v1_fine = kinds.get("v1_fine", 0)
    v2_overridden = kinds.get("v2_overridden", 0)
    print(f"v1 实际 vs 规则候选不一致（归一后仍不同）：{v1_diff}")
    print(f"v1 细化差异（归一后一致，仅参考）：{v1_fine}")
    print(f"v2 规则有候选但被推翻：{v2_overridden}")
    print(f"无法归类（pipeline 未知）：{kinds.get('untracked', 0)}")
    print(f"一致：{kinds.get('ok', 0)}")

    print("-" * 72)
    v1_count = by_pipeline.get(PIPELINE_V1, 0)
    v2_count = by_pipeline.get(PIPELINE_V2, 0)
    print(
        f"影子期门槛：v2 轮次 {v2_count}/{SHADOW_MIN_TURNS}"
        f"（方案要求 ≥{SHADOW_MIN_TURNS} 轮真实对话；RS6 第二步已删除 v1 入口）"
    )
    print(f"  （存量 v1 轮次 {v1_count} 轮，仅供回溯，不计入门槛）")
    pending = v1_diff + v2_overridden + kinds.get("untracked", 0)
    print(f"待人工定性（阻塞项）：{pending} 条")
    ready = v2_count >= SHADOW_MIN_TURNS and pending == 0
    print(
        "结论："
        + (
            "已满足 RS6 第二步的影子期前置条件（D7），可提请用户复核。"
            if ready
            else "尚未满足 RS6 第二步的前置条件，需继续观察真实对话并复核。"
        )
    )

    details = report["details"]
    if details and show > 0:
        print("-" * 72)
        print(f"明细（最多显示 {min(show, len(details))} 条，v1_fine 仅供参考）：")
        for item in details[:show]:
            print(
                f"  [{item['kind']}] {item['pipeline']} "
                f"规则={item['rule']} 实际={item['actual']} "
                f"handled_by={item['handled_by']}"
            )
            print(
                f"      session={item['session_id']} seq={item['seq']} "
                f"「{_short(item['user_text'])}」"
            )


def _default_db_path() -> Path:
    """与 app.core.config.Settings.database_url 的默认值保持一致。"""
    return Path(__file__).resolve().parents[1] / "data" / "director_lab.db"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="RS6 影子期 routing-diff 只读报告")
    parser.add_argument(
        "--db",
        default=None,
        help="SQLite 数据库文件路径（默认 data/director_lab.db）",
    )
    parser.add_argument(
        "--show",
        type=int,
        default=30,
        help="显示多少条待定性明细，0 表示只看汇总（默认 30）",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="改为输出 JSON（便于归档或后续对比）",
    )
    args = parser.parse_args(argv)

    db_path = Path(args.db) if args.db else _default_db_path()
    try:
        conn = _open_readonly(db_path)
    except FileNotFoundError as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 2
    except sqlite3.Error as exc:
        print(f"错误：无法以只读模式打开数据库 {db_path}：{exc}", file=sys.stderr)
        return 2

    try:
        if not conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='agent_message'"
        ).fetchone():
            print(f"错误：{db_path} 中没有 agent_message 表", file=sys.stderr)
            return 2
        report = build_report(_load_turns(conn))
    finally:
        conn.close()

    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2, default=str))
    else:
        _print_report(report, args.show)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
