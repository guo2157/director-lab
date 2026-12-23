"""后端 Ruff 基线检查：只让新增告警失败。

现有代码存在大量历史告警，一次性清零不在 F6 范围内。
本脚本把当前 `ruff check app tests` 的结果固化为基线，
CI 与本地只比较“当前 - 基线”，新增告警即失败；修复旧告警不会失败。
"""
from __future__ import annotations

import argparse
from collections import Counter
import json
import os
from pathlib import Path
import subprocess
import sys

BACKEND_ROOT = Path(__file__).resolve().parents[2]
BASELINE_PATH = BACKEND_ROOT / "ruff_baseline.json"
SCAN_PATHS = ("app", "tests")


def _ruff_version() -> str:
    proc = subprocess.run(
        [sys.executable, "-m", "ruff", "--version"],
        cwd=BACKEND_ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    return proc.stdout.strip() if proc.returncode == 0 else "unknown"


def _collect_findings() -> Counter[str]:
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "ruff",
            "check",
            *SCAN_PATHS,
            "--output-format",
            "json",
        ],
        cwd=BACKEND_ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    if proc.returncode not in (0, 1):
        sys.stderr.write(proc.stderr)
        raise SystemExit(f"ruff 执行失败（exit {proc.returncode}）")

    items = json.loads(proc.stdout or "[]")
    counts: Counter[str] = Counter()
    for item in items:
        filename = item.get("filename") or ""
        rel = os.path.relpath(filename, BACKEND_ROOT).replace(os.sep, "/")
        code = item.get("code") or ""
        message = item.get("message") or ""
        counts[f"{rel}|{code}|{message}"] += 1
    return counts


def _format_key(key: str) -> str:
    path, code, message = key.split("|", 2)
    return f"{path} [{code}] {message}"


def _load_baseline() -> Counter[str]:
    if not BASELINE_PATH.exists():
        raise SystemExit(f"缺少基线文件 {BASELINE_PATH}，请先运行 --update 生成")
    payload = json.loads(BASELINE_PATH.read_text(encoding="utf-8"))
    return Counter(payload.get("findings") or {})


def _write_baseline(counts: Counter[str]) -> None:
    payload = {
        "schema": 1,
        "ruff": _ruff_version(),
        "paths": list(SCAN_PATHS),
        "findings": dict(sorted(counts.items())),
    }
    BASELINE_PATH.write_text(
        json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n",
        encoding="utf-8",
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Ruff 基线检查（只对新增告警失败）")
    parser.add_argument("--update", action="store_true", help="重新生成 ruff_baseline.json")
    parser.add_argument("--check", action="store_true", help="检查是否出现新增告警（默认）")
    args = parser.parse_args(argv)

    current = _collect_findings()
    if args.update:
        _write_baseline(current)
        print(f"[ruff-baseline] 已写入 {BASELINE_PATH.name}：{sum(current.values())} 条基线告警")
        return 0

    baseline = _load_baseline()
    added = current - baseline
    removed = baseline - current
    if added:
        print(
            f"[ruff-baseline] 发现 {sum(added.values())} 条新增告警"
            f"（基线 {sum(baseline.values())}，当前 {sum(current.values())}）："
        )
        for key, count in sorted(added.items()):
            print(f"  {_format_key(key)} × {count}")
        return 1

    print(
        f"[ruff-baseline] 通过：无新增告警"
        f"（基线 {sum(baseline.values())}，当前 {sum(current.values())}，"
        f"已减少 {sum(removed.values())} 条）"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
