"""Agent Runtime 运维体检 CLI（Phase F F8）。

默认只读：列出超过 N 小时无进展的非终态 Goal 及可能原因。
``--fix`` 只做安全修复（补恢复标记 / 释放过期 Goal 锁 / 回收超时 running 步骤），
不推进 tick、不改 Job / 审批 / 审核 / 产物等业务数据，每项修复写 manual 执行日志。

用法：
    python scripts/agent_doctor.py [--hours 6] [--fix] [--json]
打包 exe 环境：
    DirectorLab.exe --agent-doctor [--hours 6] [--fix] [--json]
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.services.agent_doctor import (  # noqa: E402
    DEFAULT_STALE_HOURS,
    format_report,
    report_json,
    run_doctor,
)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Agent Runtime 运维体检（默认只读）")
    parser.add_argument(
        "--hours",
        type=float,
        default=DEFAULT_STALE_HOURS,
        help=f"无进展阈值小时数（默认 {DEFAULT_STALE_HOURS}）",
    )
    parser.add_argument("--fix", action="store_true", help="执行安全修复（默认只读）")
    parser.add_argument("--json", action="store_true", help="输出 JSON 报告")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.hours <= 0:
        print("--hours 必须大于 0", file=sys.stderr)
        return 2
    try:
        report = run_doctor(fix=args.fix, hours=args.hours)
    except Exception as exc:  # noqa: BLE001
        print(f"Agent Doctor 执行失败：{exc}", file=sys.stderr)
        return 1
    print(report_json(report) if args.json else format_report(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
