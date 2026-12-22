"""一次性排查脚本（F7 归档自 backend/ 根目录）：打印 workflow 表结构与记录，只读。

用法：在 backend/ 目录执行 `.venv/bin/python scripts/dev/_chk_db.py`。
"""
import sqlite3
conn = sqlite3.connect('data/director_lab.db')
c = conn.cursor()
print("=== workflow 表结构 ===")
for row in c.execute("PRAGMA table_info(workflow)"):
    print(row)
print()
print("=== 现有工作流记录 ===")
for row in c.execute("SELECT id, name, description, workflow_type, is_builtin, is_default, version FROM workflow ORDER BY name"):
    print(row)
print()
print("=== workflow_version 表结构 ===")
for row in c.execute("PRAGMA table_info(workflow_version)"):
    print(row)
conn.close()
