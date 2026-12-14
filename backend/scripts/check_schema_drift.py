"""ORM 与 SQLite 实库结构一致性检查（只读）。

用途：迁移链版本号到了 head 不代表列真的齐（历史 stamp / 手工改库都会造成漂移）。
本脚本逐表比较 SQLAlchemy 模型声明与实库列，输出缺失列 / 多余列，供补修迁移参考。

用法：
    python scripts/check_schema_drift.py [database_path]
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy import create_engine, inspect  # noqa: E402

from app.models import Base  # noqa: E402


def main() -> int:
    db_path = Path(sys.argv[1] if len(sys.argv) > 1 else "data/director_lab.db")
    if not db_path.exists():
        print(f"数据库不存在：{db_path}")
        return 1
    engine = create_engine(f"sqlite:///{db_path}")
    insp = inspect(engine)
    existing_tables = set(insp.get_table_names())
    missing_tables = []
    drift: list[tuple[str, list[str], list[str]]] = []
    for table in Base.metadata.sorted_tables:
        if table.name not in existing_tables:
            missing_tables.append(table.name)
            continue
        db_cols = {c["name"] for c in insp.get_columns(table.name)}
        orm_cols = {c.name for c in table.columns}
        missing = sorted(orm_cols - db_cols)
        extra = sorted(db_cols - orm_cols)
        if missing or extra:
            drift.append((table.name, missing, extra))

    print(f"数据库：{db_path}")
    print(f"ORM 表数：{len(Base.metadata.sorted_tables)}，实库表数：{len(existing_tables)}")
    if missing_tables:
        print(f"\n缺失表（{len(missing_tables)}）：")
        for name in missing_tables:
            print(f"  - {name}")
    if drift:
        print(f"\n列漂移（{len(drift)} 张表）：")
        for name, missing, extra in drift:
            print(f"  - {name}: 缺失列={missing or '无'} 多余列={extra or '无'}")
    if not missing_tables and not drift:
        print("\n✓ ORM 与实库结构一致")
        engine.dispose()
        return 0
    engine.dispose()
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
