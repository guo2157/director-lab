"""Phase F F5：GoalSpec 真实 LLM 评测（不在 CI 中运行）。

读取 ``tests/eval/goal_spec_cases.yaml``（与 CI 评测集同一份用例），调用真实配置的
LLM 跑 ``parse_goal_spec(..., use_llm=True)``，输出准确率、澄清率与错误类型统计，
结果写入 ``docs/agent-runtime/eval/goal_spec_eval_<YYYY-MM-DD>.md`` 及同名 ``.json``。

用法（在任意目录）::

    python backend/scripts/eval_goal_spec_live.py
    python backend/scripts/eval_goal_spec_live.py --out-dir path/to/output

说明：
- 使用临时 SQLite 库与临时项目，不连接也不修改 ``backend/data/director_lab.db``；
- 真实 LLM 配置来自当前运行环境（``.env`` / ``backend/data/runtime_settings.json``），
  未配置时直接退出（返回码 2），不产出误导性的报告；
- YAML 中带 ``llm_return`` 的用例是固定 mock 校验用例（其 expect 绑定固定 payload，
  与真实模型语义无关），不参与 live 准确率统计，仅在报告中列出；
- live 中 ``expect.kind=clarify`` 按语义判定「是否返回澄清」；若期望码为
  ``goal_llm_unavailable``（CI 无 LLM 环境的占位期望），不要求真实环境返回同码，
  但仍统计实际澄清码分布；其余期望码要求精确一致。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
import time
from collections import defaultdict
from datetime import datetime
from pathlib import Path

import yaml

BACKEND_DIR = Path(__file__).resolve().parents[1]
REPO_ROOT = BACKEND_DIR.parent
DEFAULT_CASES_PATH = BACKEND_DIR / "tests" / "eval" / "goal_spec_cases.yaml"
DEFAULT_OUT_DIR = REPO_ROOT / "docs" / "agent-runtime" / "eval"

_CI_UNAVAILABLE_CLARIFY_CODE = "goal_llm_unavailable"


class _MissingLLMConfig(RuntimeError):
    """未检测到真实 LLM 配置。"""


class _Intent:
    """最小 IntentResult 替身（只用 intent / subcategory / entities）。"""

    def __init__(self, name: str = "generate_request", subcategory: str = "", entities=None):
        self.intent = name
        self.subcategory = subcategory or ""
        self.entities = entities or {}


def _build_intent(raw) -> _Intent:
    if isinstance(raw, dict):
        return _Intent(
            raw.get("name", "generate_request"),
            raw.get("subcategory", ""),
            raw.get("entities") or {},
        )
    return _Intent(raw or "generate_request")


def _make_eval_project(db):
    """在临时库中建一个最小可解析项目（无需剧本内容，供 scope 校验/进度推断用）。"""
    from app.models import ParseVersion, Project, ScriptVersion, ids

    now = datetime.now()
    project = Project(
        id=ids.project_id(),
        name="GoalSpec 真实 LLM 评测项目",
        aspect_ratio="9:16",
        creation_type="script",
        status="active",
        created_at=now,
        updated_at=now,
    )
    db.add(project)
    db.flush()
    script = ScriptVersion(
        id=ids.script_version_id(),
        project_id=project.id,
        version=1,
        content_snapshot="评测用占位剧本",
        content_hash="goal-eval-v1",
        created_at=now,
    )
    db.add(script)
    db.flush()
    project.current_script_version_id = script.id
    parse = ParseVersion(
        id=ids.parse_version_id(),
        project_id=project.id,
        script_version_id=script.id,
        version=1,
        status="current",
        created_at=now,
    )
    db.add(parse)
    db.flush()
    project.current_parse_version_id = parse.id
    db.commit()
    return project


def _serialize_result(result) -> dict:
    from app.services.goal_spec import Clarification, GoalSpec

    if result is None:
        return {"kind": "not_goal"}
    if isinstance(result, Clarification):
        return {"kind": "clarify", "code": result.code, "question": result.question}
    if isinstance(result, GoalSpec):
        scope = result.scope
        return {
            "kind": "goal",
            "target_stage": result.target_stage,
            "scope": {
                "episodes": scope.episodes,
                "entity_types": scope.entity_types,
                "entity_ids": scope.entity_ids,
                "shot_ids": scope.shot_ids,
            },
            "allow_regenerate": result.allow_regenerate,
            "stop_before": result.stop_before,
            "budget_max_jobs": result.budget.max_jobs if result.budget else None,
            "source": result.source,
        }
    return {"kind": "unknown", "repr": repr(result)}


def _add_error(errors: list[dict], type_: str, detail: str = "") -> None:
    errors.append({"type": type_, "detail": detail})


def _score_case(case: dict, actual: dict) -> tuple[bool, list[dict]]:
    """按 YAML 的 expect 判定语义是否命中，返回 (passed, errors)。"""
    exp = case.get("expect") or {}
    kind = exp.get("kind")
    errors: list[dict] = []

    if kind == "continue":
        ok = actual.get("kind") == "continue"
        if not ok:
            _add_error(errors, "continue_not_detected", f"期望 continue，实际 {actual.get('kind')}")
        return ok, errors

    actual_kind = actual.get("kind")

    if kind == "goal":
        if actual_kind == "not_goal":
            _add_error(errors, "not_taken_over_instead_of_goal", "期望 GoalSpec，实际不接管(None)")
            return False, errors
        if actual_kind == "clarify":
            _add_error(
                errors,
                "clarify_instead_of_goal",
                f"期望 goal={exp.get('target_stage')}，实际澄清 {actual.get('code')}",
            )
            return False, errors
        if actual_kind != "goal":
            _add_error(errors, "unexpected_result", f"实际 {actual}")
            return False, errors

        if "target_stage" in exp and actual.get("target_stage") != exp["target_stage"]:
            _add_error(
                errors,
                "target_stage_mismatch",
                f"期望 {exp['target_stage']}，实际 {actual.get('target_stage')}",
            )
        if "allow_regenerate" in exp and actual.get("allow_regenerate") is not exp["allow_regenerate"]:
            _add_error(
                errors,
                "allow_regenerate_mismatch",
                f"期望 {exp['allow_regenerate']}，实际 {actual.get('allow_regenerate')}",
            )
        if "stop_before" in exp:
            expected_stop = sorted(exp["stop_before"])
            if actual.get("stop_before") != expected_stop:
                _add_error(
                    errors,
                    "stop_before_mismatch",
                    f"期望 {expected_stop}，实际 {actual.get('stop_before')}",
                )
        if "budget_max_jobs" in exp:
            actual_max = actual.get("budget_max_jobs")
            if actual_max != exp["budget_max_jobs"]:
                _add_error(
                    errors,
                    "budget_max_jobs_mismatch",
                    f"期望 {exp['budget_max_jobs']}，实际 {actual_max}",
                )
        actual_scope = actual.get("scope") or {}
        for key in ("episodes", "entity_types", "entity_ids", "shot_ids"):
            if key in exp and actual_scope.get(key) != exp[key]:
                _add_error(
                    errors,
                    f"scope_{key}_mismatch",
                    f"期望 {exp[key]}，实际 {actual_scope.get(key)}",
                )
        return not errors, errors

    if kind == "clarify":
        if actual_kind == "not_goal":
            _add_error(errors, "not_taken_over_instead_of_clarify", "期望澄清，实际不接管(None)")
            return False, errors
        if actual_kind == "goal":
            _add_error(
                errors,
                "goal_instead_of_clarify",
                f"期望澄清，实际目标 {actual.get('target_stage')}",
            )
            return False, errors
        if actual_kind != "clarify":
            _add_error(errors, "unexpected_result", f"实际 {actual}")
            return False, errors
        expected_code = exp.get("code")
        actual_code = actual.get("code")
        # CI 的 goal_llm_unavailable 只是「无 LLM 环境」占位期望；live 只要确实澄清即语义命中
        if expected_code != _CI_UNAVAILABLE_CLARIFY_CODE and actual_code != expected_code:
            _add_error(
                errors,
                "clarify_code_mismatch",
                f"期望澄清码 {expected_code}，实际 {actual_code}",
            )
        return not errors, errors

    if kind == "not_goal":
        if actual_kind == "goal":
            _add_error(
                errors,
                "unexpected_goal",
                f"期望不接管，实际目标 {actual.get('target_stage')}",
            )
            return False, errors
        if actual_kind == "clarify":
            _add_error(
                errors,
                "unexpected_clarify",
                f"期望不接管，实际澄清 {actual.get('code')}",
            )
            return False, errors
        if actual_kind != "not_goal":
            _add_error(errors, "unexpected_result", f"实际 {actual}")
            return False, errors
        return True, errors

    _add_error(errors, "unsupported_expect_kind", f"未知期望类型 {kind}")
    return False, errors


def _percent(numerator: int, denominator: int) -> float:
    if denominator <= 0:
        return 0.0
    return round(numerator * 100.0 / denominator, 2)


def _summarize(results: list[dict]) -> dict:
    total = len(results)
    passed = sum(1 for r in results if r["passed"])
    actual_clarify = [r for r in results if r["actual"].get("kind") == "clarify"]
    expected_clarify = [r for r in results if r["expected"]["kind"] == "clarify"]
    expected_clarify_hit = [r for r in expected_clarify if r["actual"].get("kind") == "clarify"]
    goal_results = [r for r in results if r["actual"].get("kind") == "goal"]
    llm_goals = [r for r in goal_results if r["actual"].get("source") == "llm"]
    return {
        "total": total,
        "passed": passed,
        "failed": total - passed,
        "accuracy": _percent(passed, total),
        "actual_clarify": len(actual_clarify),
        "clarify_rate": _percent(len(actual_clarify), total),
        "expected_clarify": len(expected_clarify),
        "expected_clarify_hit": len(expected_clarify_hit),
        "expected_clarify_recall": _percent(len(expected_clarify_hit), len(expected_clarify)),
        "clarify_precision": _percent(
            len([r for r in actual_clarify if r["expected"]["kind"] == "clarify"]),
            len(actual_clarify),
        ),
        "goal_results": len(goal_results),
        "llm_source_goals": len(llm_goals),
    }


def _case_labels(cases: list[dict], results: list[dict]) -> list[dict]:
    by_id = {r["id"]: r for r in results}
    return [
        {"id": c["id"], "group": c.get("group", ""), "reason": "expect 绑定 llm_return 固定 mock payload"}
        for c in cases
        if "llm_return" in c and c["id"] not in by_id
    ]


def _md_cell(value) -> str:
    text = "" if value is None else str(value)
    return text.replace("|", "\\|").replace("\n", " ").strip()


def _render_markdown(report: dict) -> str:
    meta = report["meta"]
    summary = report["summary"]
    lines: list[str] = []
    lines.append(f"# GoalSpec 真实 LLM 评测报告（{meta['date']}）\n")
    lines.append(f"- 生成时间：{meta['generated_at']}")
    lines.append(f"- 模型：`{meta['model']}`")
    lines.append(f"- 用例文件：`{meta['cases_file']}`")
    lines.append(
        f"- 用例总数：{meta['total_cases']}（计入统计 {meta['scored_cases']} 条，"
        f"排除固定 mock 校验 {meta['excluded_mock_cases']} 条）"
    )
    lines.append(f"- 运行耗时：{meta['duration_seconds']} 秒")
    lines.append("")
    lines.append(
        "> 计分口径：带 `llm_return` 的 CI 固定 mock 用例不参与 live 准确率；"
        "`expect.kind=clarify` 按「是否返回澄清」计语义命中（期望码为 "
        "`goal_llm_unavailable` 的占位期望不要求同码），其他澄清码要求精确一致；"
        "`expect.kind=goal` 比对阶段/范围/重生成/停止阶段/预算（不比对 source）。\n"
    )

    lines.append("## 总览\n")
    lines.append("| 指标 | 数值 |")
    lines.append("| --- | --- |")
    lines.append(f"| 语义准确率 | {summary['accuracy']}%（{summary['passed']}/{summary['total']}） |")
    lines.append(
        f"| 实际澄清率 | {summary['clarify_rate']}%（{summary['actual_clarify']}/{summary['total']}） |"
    )
    lines.append(
        f"| 期望澄清召回率 | {summary['expected_clarify_recall']}%"
        f"（{summary['expected_clarify_hit']}/{summary['expected_clarify']}） |"
    )
    lines.append(f"| 澄清精确率 | {summary['clarify_precision']}% |")
    lines.append(
        f"| Goal 结果 / 其中 LLM 产出 | {summary['goal_results']} / {summary['llm_source_goals']} |"
    )
    lines.append("")

    lines.append("## 分组准确率\n")
    lines.append("| 分组 | 通过 | 总数 | 准确率 |")
    lines.append("| --- | --- | --- | --- |")
    for row in report["groups"]:
        lines.append(f"| {_md_cell(row['group'])} | {row['passed']} | {row['total']} | {row['accuracy']}% |")
    lines.append("")

    lines.append("## 实际澄清码分布\n")
    if report["actual_clarify_codes"]:
        lines.append("| 澄清码 | 次数 | 用例 |")
        lines.append("| --- | --- | --- |")
        for item in report["actual_clarify_codes"]:
            lines.append(
                f"| `{_md_cell(item['code'])}` | {item['count']} | {_md_cell(', '.join(item['case_ids']))} |"
            )
    else:
        lines.append("（本次无澄清输出）")
    lines.append("")

    lines.append("## 错误类型统计\n")
    if report["error_types"]:
        lines.append("| 错误类型 | 次数 | 用例 |")
        lines.append("| --- | --- | --- |")
        for item in report["error_types"]:
            lines.append(
                f"| `{_md_cell(item['type'])}` | {item['count']} | {_md_cell(', '.join(item['case_ids']))} |"
            )
    else:
        lines.append("（无错误）")
    lines.append("")

    lines.append("## 失败用例明细\n")
    failures = [r for r in report["results"] if not r["passed"]]
    if failures:
        lines.append("| 用例 | 分组 | 用户表述 | 期望 | 实际 | 错误 |")
        lines.append("| --- | --- | --- | --- | --- | --- |")
        for row in failures:
            exp_text = json.dumps(row["expected"], ensure_ascii=False, sort_keys=True)
            act_text = json.dumps(row["actual"], ensure_ascii=False, sort_keys=True)
            err_text = "; ".join(
                f"{e['type']}({e['detail']})" if e.get("detail") else e["type"]
                for e in row["errors"]
            )
            lines.append(
                f"| `{_md_cell(row['id'])}` | {_md_cell(row['group'])} | {_md_cell(row['text'])} | "
                f"`{_md_cell(exp_text)}` | `{_md_cell(act_text)}` | `{_md_cell(err_text)}` |"
            )
    else:
        lines.append("无失败用例。")
    lines.append("")

    lines.append("## 排除的固定 mock 校验用例\n")
    if report["excluded_mock_cases_detail"]:
        for item in report["excluded_mock_cases_detail"]:
            lines.append(f"- `{item['id']}`（{item['group']}）：{item['reason']}")
    else:
        lines.append("（无）")
    lines.append("")
    return "\n".join(lines)


def _run_eval(cases_path: Path) -> tuple[list[dict], list[dict], str]:
    """运行真实 LLM 评测，返回 (参与计分的用例, 结果, 模型名)。"""
    with tempfile.TemporaryDirectory(prefix="dlab_goal_eval_") as tmp_dir:
        # 在任何 app 模块导入前把模块级数据库也钉到临时库，确保不碰真实库
        os.environ["DLAB_DATABASE_URL"] = f"sqlite:///{(Path(tmp_dir) / 'eval.db').as_posix()}"
        from sqlalchemy.orm import sessionmaker

        from app.core.database import make_engine
        from app.integrations.llm import LLMClient
        from app.models import Base
        from app.services.goal_spec import is_continue_request, parse_goal_spec

        client = LLMClient()
        if not client.api_key or not client.base_url:
            raise _MissingLLMConfig(
                "未检测到真实 LLM 配置（api_key/base_url），请先配置 .env 或 runtime_settings.json 后再运行；"
                "本脚本只使用真实配置，不做 mock。"
            )
        model_name = client.model or "(未指定模型)"

        raw = yaml.safe_load(cases_path.read_text(encoding="utf-8")) or {}
        all_cases = raw.get("cases") or []
        scored_cases = [c for c in all_cases if "llm_return" not in c]

        engine = make_engine(os.environ["DLAB_DATABASE_URL"])
        Base.metadata.create_all(engine)
        SessionLocal = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
        db = SessionLocal()
        try:
            project = _make_eval_project(db)
            results: list[dict] = []
            for case in scored_cases:
                started = time.perf_counter()
                exp = case.get("expect") or {}
                if exp.get("kind") == "continue":
                    actual = {"kind": "continue"} if is_continue_request(case["text"]) else {"kind": "not_continue"}
                else:
                    result = parse_goal_spec(
                        db,
                        content=case["text"],
                        intent=_build_intent(case.get("intent")),
                        project_id=project.id,
                        use_llm=True,
                    )
                    actual = _serialize_result(result)
                passed, errors = _score_case(case, actual)
                duration_ms = int((time.perf_counter() - started) * 1000)
                results.append(
                    {
                        "id": case["id"],
                        "group": case.get("group", ""),
                        "text": case["text"],
                        "expected": exp,
                        "actual": actual,
                        "passed": passed,
                        "errors": errors,
                        "duration_ms": duration_ms,
                    }
                )
            return scored_cases, results, model_name
        finally:
            db.close()
            engine.dispose()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="GoalSpec 真实 LLM 评测（F5，不在 CI 运行）")
    parser.add_argument("--cases", type=Path, default=DEFAULT_CASES_PATH, help="评测用例 YAML 路径")
    parser.add_argument("--out-dir", type=Path, default=DEFAULT_OUT_DIR, help="输出目录（默认 docs/agent-runtime/eval）")
    args = parser.parse_args(argv)

    os.chdir(BACKEND_DIR)
    if str(BACKEND_DIR) not in sys.path:
        sys.path.insert(0, str(BACKEND_DIR))

    # 用例文件按原始路径解析为绝对路径（chdir 之后仍可读取）
    cases_path = args.cases.expanduser().resolve()
    if not cases_path.is_file():
        print(f"用例文件不存在：{cases_path}", file=sys.stderr)
        return 2
    out_dir = args.out_dir.expanduser()
    if not out_dir.is_absolute():
        out_dir = (REPO_ROOT / out_dir).resolve()

    raw = yaml.safe_load(cases_path.read_text(encoding="utf-8")) or {}
    all_cases = raw.get("cases") or []
    started = time.perf_counter()
    try:
        scored_cases, results, model_name = _run_eval(cases_path)
    except _MissingLLMConfig as exc:
        print(str(exc), file=sys.stderr)
        return 2
    duration = round(time.perf_counter() - started, 2)

    summary = _summarize(results)

    groups: dict[str, dict] = defaultdict(lambda: {"total": 0, "passed": 0})
    for r in results:
        g = groups[r["group"]]
        g["total"] += 1
        g["passed"] += 1 if r["passed"] else 0
    group_rows = [
        {
            "group": name,
            "total": val["total"],
            "passed": val["passed"],
            "accuracy": _percent(val["passed"], val["total"]),
        }
        for name, val in sorted(groups.items(), key=lambda kv: (-kv[1]["total"], kv[0]))
    ]

    clarify_codes: dict[str, list[str]] = defaultdict(list)
    error_map: dict[str, list[str]] = defaultdict(list)
    for r in results:
        if r["actual"].get("kind") == "clarify":
            clarify_codes[r["actual"].get("code", "")].append(r["id"])
        for e in r["errors"]:
            error_map[e["type"]].append(r["id"])
    actual_clarify_codes = [
        {"code": code, "count": len(ids), "case_ids": ids}
        for code, ids in sorted(clarify_codes.items(), key=lambda kv: (-len(kv[1]), kv[0]))
    ]
    error_types = [
        {"type": type_, "count": len(ids), "case_ids": ids}
        for type_, ids in sorted(error_map.items(), key=lambda kv: (-len(kv[1]), kv[0]))
    ]

    now = datetime.now().astimezone()
    date_str = now.strftime("%Y-%m-%d")
    model_name = model_name.replace("`", "'")
    cases_file_label = (
        str(cases_path.relative_to(REPO_ROOT)) if cases_path.is_relative_to(REPO_ROOT) else str(cases_path)
    )
    report = {
        "meta": {
            "date": date_str,
            "generated_at": now.isoformat(timespec="seconds"),
            "model": model_name,
            "cases_file": cases_file_label,
            "total_cases": len(all_cases),
            "scored_cases": len(scored_cases),
            "excluded_mock_cases": len(all_cases) - len(scored_cases),
            "duration_seconds": duration,
        },
        "summary": summary,
        "groups": group_rows,
        "actual_clarify_codes": actual_clarify_codes,
        "error_types": error_types,
        "results": results,
        "excluded_mock_cases_detail": _case_labels(all_cases, results),
    }

    out_dir.mkdir(parents=True, exist_ok=True)
    md_path = out_dir / f"goal_spec_eval_{date_str}.md"
    json_path = out_dir / f"goal_spec_eval_{date_str}.json"
    md_path.write_text(_render_markdown(report), encoding="utf-8")
    json_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    print(f"模型: {model_name}")
    print(
        f"准确率: {summary['accuracy']}% ({summary['passed']}/{summary['total']}) | "
        f"澄清率: {summary['clarify_rate']}% | 错误类型: {len(error_types)} 种"
    )
    print(f"报告: {md_path}")
    print(f"数据: {json_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
