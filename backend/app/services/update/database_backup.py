"""SQLite 一致性备份与恢复（使用 SQLite Backup API，不直接复制 WAL 库文件）。"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import tempfile
import time
from pathlib import Path

from app.services.update.errors import UpdateError

_REQUIRED_TABLES = ("alembic_version", "task")


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def inspect_sqlite(path: Path) -> dict:
    """校验 SQLite 文件可打开、结构完整、关键表存在；返回元信息。"""
    p = Path(path)
    if not p.is_file():
        raise UpdateError("update_database_backup_invalid", f"数据库备份不存在：{p}", 500)
    try:
        conn = sqlite3.connect(f"file:{p.as_posix()}?mode=ro", uri=True)
    except sqlite3.Error as exc:
        raise UpdateError("update_database_backup_invalid", f"数据库备份无法打开：{exc}", 500) from exc
    try:
        integrity = conn.execute("PRAGMA integrity_check").fetchone()
        if not integrity or str(integrity[0]).lower() != "ok":
            raise UpdateError(
                "update_database_backup_invalid",
                f"数据库备份完整性校验失败：{integrity[0] if integrity else 'unknown'}",
                500,
            )
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        missing = [t for t in _REQUIRED_TABLES if t not in tables]
        if missing:
            raise UpdateError(
                "update_database_backup_invalid",
                f"数据库备份缺少关键表：{', '.join(missing)}",
                500,
            )
        alembic_version = None
        try:
            row = conn.execute("SELECT version_num FROM alembic_version LIMIT 1").fetchone()
            alembic_version = row[0] if row else None
        except sqlite3.Error:
            alembic_version = None
        return {"alembic_version": alembic_version, "size": p.stat().st_size}
    except sqlite3.Error as exc:
        raise UpdateError("update_database_backup_invalid", f"数据库备份校验失败：{exc}", 500) from exc
    finally:
        conn.close()


def create_database_backup(
    database_path: Path | str,
    backup_dir: Path | str,
    *,
    app_version: str,
    run_id: str,
) -> dict:
    """在线一致性备份，校验可读后写入元数据 sidecar。"""
    src_path = Path(database_path)
    if not src_path.is_file():
        raise UpdateError("update_database_missing", f"数据库文件不存在，无法创建更新前备份：{src_path}", 409)
    out_dir = Path(backup_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    ts = time.strftime("%Y%m%d_%H%M%S")
    backup_path = out_dir / f"director_lab_{ts}.sqlite"
    suffix = 2
    while backup_path.exists():
        backup_path = out_dir / f"director_lab_{ts}_{suffix}.sqlite"
        suffix += 1
    try:
        src = sqlite3.connect(str(src_path), timeout=30)
        try:
            dst = sqlite3.connect(str(backup_path))
            try:
                src.backup(dst)
                dst.commit()
            finally:
                dst.close()
        finally:
            src.close()
    except sqlite3.Error as exc:
        try:
            if backup_path.exists():
                backup_path.unlink()
        except OSError:
            pass
        raise UpdateError("update_database_backup_failed", f"数据库备份失败：{exc}", 500) from exc

    try:
        info = inspect_sqlite(backup_path)
    except UpdateError:
        try:
            backup_path.unlink()
        except OSError:
            pass
        raise

    digest = _sha256(backup_path)
    metadata = {
        "run_id": run_id,
        "app_version": app_version,
        "source_path": str(src_path),
        "backup_path": str(backup_path),
        "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "size": backup_path.stat().st_size,
        "sha256": digest,
        "alembic_version": info.get("alembic_version"),
    }
    meta_path = backup_path.with_suffix(backup_path.suffix + ".json")
    try:
        meta_path.write_text(json.dumps(metadata, ensure_ascii=False, indent=2), encoding="utf-8")
    except OSError:
        pass
    return metadata


def restore_database(backup_path: Path | str, database_path: Path | str, *, run_id: str | None = None) -> dict:
    """用备份覆盖数据库（仅在新版进程完全退出后调用），清理 WAL/SHM 旁文件。"""
    backup = Path(backup_path)
    db_path = Path(database_path)
    inspect_sqlite(backup)  # 不合格直接拒绝恢复
    db_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(db_path.parent), prefix=db_path.name + ".restore.", suffix=".tmp")
    os.close(fd)
    tmp_path = Path(tmp)
    try:
        shutil.copyfile(backup, tmp_path)
        # 恢复前清理 WAL/SHM，避免旧 WAL 被重放到恢复后的库上
        for suffix in ("-wal", "-shm", "-journal"):
            side = Path(str(db_path) + suffix)
            try:
                if side.exists():
                    side.unlink()
            except OSError:
                pass
        os.replace(tmp_path, db_path)
    except Exception:
        try:
            if tmp_path.exists():
                tmp_path.unlink()
        except OSError:
            pass
        raise
    return {"restored": True, "database_path": str(db_path), "backup_path": str(backup), "run_id": run_id}
