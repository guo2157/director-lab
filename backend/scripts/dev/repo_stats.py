"""仓库统计（F7）：Agent 工具数、后端接口数、测试用例数，供 README 数字更新。

用法（在 backend/ 目录）：
    .venv/bin/python scripts/dev/repo_stats.py            # 打印统计结果
    .venv/bin/python scripts/dev/repo_stats.py --json     # 输出 JSON
    .venv/bin/python scripts/dev/repo_stats.py --date     # 附带统计日期（YYYY-MM-DD）

说明：
- Agent 工具栏：读取统一工具目录（app.services.agent_tool_catalog），列出注册工具数量；
- 接口数：遍历 FastAPI app.routes，统计 APIRoute 的路径数（含前缀）；
- 测试用例数：执行 `pytest --collect-only -q tests`，取最后一行“N tests collected”中的 N（跳过 0 行与报错行）。
"""
from __future__ import annotations

import argparse
from datetime import date
import json
from pathlib import Path
import re
import subprocess
import sys

BACKEND_ROOT = Path(__file__).resolve().parents[2]
TESTS_DIR = BACKEND_ROOT / "tests"


def count_agent_tools() -> int:
    sys.path.insert(0, str(BACKEND_ROOT))
    from app.services import agent_tool_catalog  # noqa: PLC0415

    for attr in ("tool_names", "get_tool_catalog", "list_tool_catalog", "list_tools"):
        fn = getattr(agent_tool_catalog, attr, None)
        if fn is None:
            continue
        try:
            result = fn()
        except TypeError:
            continue
        if isinstance(result, dict):
            return len(result)
        if isinstance(result, (list, tuple, set)):
            return len(result)
    raise RuntimeError("无法从 agent_tool_catalog 统计工具数量")


def count_api_routes() -> int:
    sys.path.insert(0, str(BACKEND_ROOT))
    from app.main import app  # noqa: PLC0415
    from fastapi.routing import APIRoute  # noqa: PLC0415

    paths: set[tuple[str, str]] = set()

    def _walk(routes: object) -> None:
        for route in getattr(routes, "__iter__", lambda: [])():
            if isinstance(route, APIRoute):
                methods = frozenset(getattr(route, "methods", None) or ())
                for method in methods:
                    paths.add((route.path, method))
            elif hasattr(route, "routes"):
                _walk(route.routes)
            else:
                # 部分 FastAPI 版本用 _IncludedRouter 包装 include_router 的结果
                # 其 original_router 持有真正路由表
                inner = getattr(route, "original_router", None)
                if inner is not None and hasattr(inner, "routes"):
                    _walk(inner.routes)

    _walk(app.routes)
    total = len(paths)
    if not paths:
        raise RuntimeError("app.routes 中没有 APIRoute（检查 main.py 的 app.include_router 挂载）")
    return total


def count_tests() -> int:
    proc = subprocess.run(
        [sys.executable, "-m", "pytest", "--collect-only", "-q", str(TESTS_DIR)],
        cwd=BACKEND_ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="ignore",
    )
    lines = [line.strip() for line in proc.stdout.splitlines() if line.strip()]
    for line in reversed(lines):
        m = re.search(r"(\d+)\s+tests?\s+collected", line)
        if m:
            return int(m.group(1))
        m = re.search(r"(\d+)\s+tests?\s+selected", line)
        if m:
            return int(m.group(1))
    # 静默/无终端时会打印 "N tests collected in ..." 或末尾 "N tests"
    for line in reversed(lines):
        m = re.search(r"(\d+)\s+tests?\b", line)
        if m:
            return int(m.group(1))
    raise RuntimeError("pytest --collect-only 输出无法解析测试数量")


def collect() -> dict[str, object]:
    return {
        "date": date.today().isoformat(),
        "agent_tools": count_agent_tools(),
        "api_routes": count_api_routes(),
        "tests": count_tests(),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="仓库统计")
    parser.add_argument("--json", action="store_true", help="输出 JSON")
    parser.add_argument("--date", action="store_true", help="输出中附带日期")
    args = parser.parse_args(argv)
    stats = collect()
    if args.json:
        print(json.dumps(stats, ensure_ascii=False, indent=2))
        return 0
    date_note = f"（统计日期 {stats['date']}）" if args.date else ""
    print(f"Agent 工具数：{stats['agent_tools']}")
    print(f"HTTP 接口数：{stats['api_routes']}")
    print(f"后端测试用例：{stats['tests']}{date_note}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
