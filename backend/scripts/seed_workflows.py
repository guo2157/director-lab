#!/usr/bin/env python3
"""工作流种子导入 CLI：将内置工作流定义及其能力声明写入 workflow 表。

核心逻辑已收口到 app.services.workflow.seeding（应用启动自检也复用它），
本脚本仅保留命令行入口。运行方式：在 backend 目录执行
.venv/bin/python scripts/seed_workflows.py
"""
import logging
import sys
from pathlib import Path

# 允许以脚本方式直接运行时定位到 backend 包根
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.services.workflow.seeding import seed_builtin_workflows  # noqa: E402


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(message)s", stream=sys.stdout)
    try:
        seed_builtin_workflows()
    except Exception as e:  # noqa: BLE001
        print(f"[failed] {e}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
