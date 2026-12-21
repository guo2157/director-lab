"""下载器（流式/校验/取消）与 SQLite 备份恢复测试。"""
from __future__ import annotations

import hashlib
import sqlite3
import threading
from pathlib import Path

import httpx
import pytest

from app.services.update import database_backup, downloader
from app.services.update.errors import UpdateError

URL = "https://downloads.example.com/director-lab/v1.2.0/DirectorLab.exe"


def _client(content: bytes, *, chunk_size: int = 7, content_length: str | None = None):
    def handler(request: httpx.Request) -> httpx.Response:
        headers = {}
        if content_length is not None:
            headers["content-length"] = content_length
        return httpx.Response(200, content=content, headers=headers)

    return httpx.Client(transport=httpx.MockTransport(handler))


def test_download_file_streaming_success_and_progress(tmp_path):
    content = b"new-directorlab-binary" * 100
    digest = hashlib.sha256(content).hexdigest()
    dest = tmp_path / "dl" / "DirectorLab.exe"
    progress: list[int] = []
    client = _client(content)
    try:
        out = downloader.download_file(
            URL,
            dest,
            expected_size=len(content),
            expected_sha256=digest,
            progress_cb=progress.append,
            client=client,
        )
    finally:
        client.close()
    assert out == dest
    assert dest.read_bytes() == content
    assert not (tmp_path / "dl" / "DirectorLab.exe.part").exists()
    assert progress and progress[-1] == len(content)
    downloader.verify_file(dest, expected_size=len(content), expected_sha256=digest)


def test_download_size_mismatch_rejected_and_part_removed(tmp_path):
    content = b"abc" * 10
    dest = tmp_path / "DirectorLab.exe"
    client = _client(content)
    try:
        with pytest.raises(UpdateError) as e:
            downloader.download_file(
                URL, dest, expected_size=len(content) + 5,
                expected_sha256=hashlib.sha256(content).hexdigest(), client=client,
            )
    finally:
        client.close()
    assert e.value.code == "update_size_mismatch"
    assert not dest.exists()
    assert not dest.with_name(dest.name + ".part").exists()


def test_download_checksum_mismatch_rejected(tmp_path):
    content = b"abc" * 10
    dest = tmp_path / "DirectorLab.exe"
    client = _client(content)
    try:
        with pytest.raises(UpdateError) as e:
            downloader.download_file(
                URL, dest, expected_size=len(content), expected_sha256="0" * 64, client=client,
            )
    finally:
        client.close()
    assert e.value.code == "update_checksum_mismatch"
    assert not dest.exists()
    assert not dest.with_name(dest.name + ".part").exists()


def test_download_cancel_removes_part(tmp_path):
    content = b"x" * 100
    dest = tmp_path / "DirectorLab.exe"
    cancel = threading.Event()
    cancel.set()
    client = _client(content)
    try:
        with pytest.raises(UpdateError) as e:
            downloader.download_file(
                URL, dest, expected_size=len(content),
                expected_sha256=hashlib.sha256(content).hexdigest(),
                cancel_event=cancel, client=client,
            )
    finally:
        client.close()
    assert e.value.code == "update_canceled"
    assert not dest.exists()
    assert not dest.with_name(dest.name + ".part").exists()


def test_download_rejects_http_and_oversize(tmp_path):
    with pytest.raises(UpdateError) as e:
        downloader.download_file(
            "http://downloads.example.com/DirectorLab.exe",
            tmp_path / "x.exe", expected_size=1, expected_sha256="a" * 64,
        )
    assert e.value.code == "update_insecure_url"

    with pytest.raises(UpdateError) as e:
        downloader.download_file(
            URL, tmp_path / "x.exe", expected_size=10, expected_sha256="a" * 64, max_bytes=5,
        )
    assert e.value.code == "update_asset_too_large"


def test_download_allows_github_release_cdn_redirect_only_from_github(tmp_path):
    content = b"release-asset"
    digest = hashlib.sha256(content).hexdigest()
    github_url = "https://github.com/guo2157/director-lab-releases/releases/download/v1.2.0/DirectorLab.exe"
    cdn_url = "https://objects.githubusercontent.com/github-production-release-asset/123"

    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == github_url:
            return httpx.Response(302, headers={"location": cdn_url})
        if str(request.url) == cdn_url:
            return httpx.Response(200, content=content)
        return httpx.Response(404)

    client = httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True)
    try:
        dest = tmp_path / "DirectorLab.exe"
        downloader.download_file(
            github_url, dest, expected_size=len(content), expected_sha256=digest,
            allowed_hosts={"github.com"}, client=client,
        )
        assert dest.read_bytes() == content
    finally:
        client.close()

    # 非 github 初始域跳到 CDN 不在可信列表时仍必须拒绝
    other_url = "https://downloads.example.com/DirectorLab.exe"

    def handler2(request: httpx.Request) -> httpx.Response:
        if str(request.url) == other_url:
            return httpx.Response(302, headers={"location": cdn_url})
        if str(request.url) == cdn_url:
            return httpx.Response(200, content=content)
        return httpx.Response(404)

    client2 = httpx.Client(transport=httpx.MockTransport(handler2), follow_redirects=True)
    try:
        with pytest.raises(UpdateError) as e:
            downloader.download_file(
                other_url, tmp_path / "x.exe", expected_size=len(content),
                expected_sha256=digest, allowed_hosts={"downloads.example.com"}, client=client2,
            )
        assert e.value.code == "update_untrusted_host"
    finally:
        client2.close()


def test_download_maps_network_timeout(tmp_path):
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectTimeout("timeout", request=request)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    try:
        with pytest.raises(UpdateError) as e:
            downloader.download_file(
                URL, tmp_path / "x.exe", expected_size=10,
                expected_sha256="a" * 64, client=client,
            )
    finally:
        client.close()
    assert e.value.code == "update_network_timeout"


# ---------------------------------------------------------------------------
# SQLite 备份与恢复
# ---------------------------------------------------------------------------
def _make_db(path):
    conn = sqlite3.connect(str(path))
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL)")
        conn.execute("CREATE TABLE task (id VARCHAR(32) PRIMARY KEY, title TEXT)")
        conn.execute("INSERT INTO alembic_version VALUES ('abc123')")
        conn.execute("INSERT INTO task VALUES ('tsk_1', '旧数据')")
        conn.commit()
    finally:
        conn.close()


def test_database_backup_and_restore_roundtrip(tmp_path):
    db_path = tmp_path / "data" / "director_lab.db"
    db_path.parent.mkdir(parents=True)
    _make_db(db_path)
    backup_dir = tmp_path / "update" / "backups" / "run1"
    meta = database_backup.create_database_backup(
        db_path, backup_dir, app_version="1.1.0", run_id="run1"
    )
    backup = backup_dir / meta["backup_path"].split("\\")[-1].split("/")[-1]
    assert backup.is_file()
    assert meta["alembic_version"] == "abc123"
    assert meta["sha256"] == hashlib.sha256(backup.read_bytes()).hexdigest()
    meta_sidecar = backup.with_suffix(".sqlite.json")
    assert meta_sidecar.is_file()

    # 模拟新版迁移改坏数据并留下 WAL
    conn = sqlite3.connect(str(db_path))
    conn.execute("UPDATE task SET title='新版本迁移后的数据'")
    conn.execute("INSERT INTO task VALUES ('tsk_2', '新数据')")
    conn.commit()
    conn.close()
    Path(str(db_path) + "-wal").write_bytes(b"stale wal")
    Path(str(db_path) + "-shm").write_bytes(b"stale shm")

    result = database_backup.restore_database(backup, db_path, run_id="run1")
    assert result["restored"] is True
    assert not Path(str(db_path) + "-wal").exists()
    assert not Path(str(db_path) + "-shm").exists()
    conn = sqlite3.connect(str(db_path))
    try:
        rows = conn.execute("SELECT id, title FROM task ORDER BY id").fetchall()
    finally:
        conn.close()
    assert rows == [("tsk_1", "旧数据")]


def test_database_backup_rejects_corrupt_or_incomplete(tmp_path):
    bad = tmp_path / "bad.sqlite"
    bad.write_bytes(b"not a database")
    with pytest.raises(UpdateError) as e:
        database_backup.inspect_sqlite(bad)
    assert e.value.code == "update_database_backup_invalid"

    incomplete = tmp_path / "incomplete.sqlite"
    conn = sqlite3.connect(str(incomplete))
    conn.execute("CREATE TABLE foo (id INTEGER)")
    conn.commit()
    conn.close()
    with pytest.raises(UpdateError) as e:
        database_backup.inspect_sqlite(incomplete)
    assert e.value.code == "update_database_backup_invalid"
    with pytest.raises(UpdateError):
        database_backup.restore_database(bad, tmp_path / "db.sqlite")

    with pytest.raises(UpdateError) as e:
        database_backup.create_database_backup(
            tmp_path / "missing.db", tmp_path / "b", app_version="1.0.0", run_id="r"
        )
    assert e.value.code == "update_database_missing"
