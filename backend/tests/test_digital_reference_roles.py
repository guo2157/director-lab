"""P0：参考图角色清单（reference manifest）——角色显式声明，禁止按上传顺序猜语义。

规则（方案 §2.2）：
- `composite` 与 `portrait + scene` 互斥；
- 数字人口播必须提供 `composite` 或 `portrait`；`scene` 单独存在不构成有效输入；
- `prop` / `style` 可选，不提供时基础口播照常运行；
- 旧请求（不带 roles）：1 张 = composite，2 张 = scene + portrait，标 `input_schema_version=legacy`。
"""
from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from sqlalchemy.orm import sessionmaker

from app.core.config import Settings
from app.core.database import make_engine
from app.models import Base
from app.mv import media as mv_media
from app.mv import references as mv_refs
from app.mv import service

# ---------- 纯函数：清单归一与校验 ----------

def test_legacy_mapping_matches_old_semantics():
    assert mv_refs.legacy_manifest(["a.png"]) == [{"role": "composite", "path": "a.png"}]
    assert mv_refs.legacy_manifest(["s.png", "p.png"]) == [
        {"role": "scene", "path": "s.png"},
        {"role": "portrait", "path": "p.png"},
    ]
    assert mv_refs.legacy_manifest([]) == []


def test_roles_follow_declared_role_not_upload_order():
    manifest = mv_refs.build_manifest(["portrait", "scene"], ["p.png", "s.png"])
    assert mv_refs.manifest_paths(manifest) == {"portrait": "p.png", "scene": "s.png"}
    # 反序上传但角色字段相同 → 语义相同
    reversed_manifest = mv_refs.build_manifest(["scene", "portrait"], ["s.png", "p.png"])
    assert mv_refs.manifest_paths(reversed_manifest) == mv_refs.manifest_paths(manifest)


@pytest.mark.parametrize(
    "roles,paths,code",
    [
        (["composite", "portrait"], ["c.png", "p.png"], "mv_reference_role_conflict"),
        (["composite", "scene"], ["c.png", "s.png"], "mv_reference_role_conflict"),
        (["unknown"], ["x.png"], "mv_reference_role_invalid"),
        (["portrait", "portrait"], ["a.png", "b.png"], "mv_reference_role_duplicate"),
        (["scene"], ["s.png"], "mv_reference_role_required"),
        ([], [], "mv_reference_required"),
    ],
)
def test_invalid_role_combinations_are_rejected(roles, paths, code):
    with pytest.raises(HTTPException) as exc:
        mv_refs.validate_manifest(
            mv_refs.build_manifest(roles, paths) if roles else [],
            task_type="digital",
        )
    assert exc.value.detail["code"] == code


def test_prop_and_style_are_optional_extras():
    manifest = mv_refs.build_manifest(
        ["portrait", "scene", "prop"], ["p.png", "s.png", "prop.png"]
    )
    mv_refs.validate_manifest(manifest, task_type="digital")
    assert mv_refs.manifest_paths(manifest)["prop"] == "prop.png"
    # 不提供 prop 同样合法
    mv_refs.validate_manifest(
        mv_refs.build_manifest(["portrait"], ["p.png"]), task_type="digital"
    )


# ---------- API 契约 ----------

@pytest.fixture()
def api_env(tmp_path, monkeypatch):
    media_dir = tmp_path / "media"
    media_dir.mkdir()
    engine = make_engine(f"sqlite:///{tmp_path / 'roles.db'}")
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    settings = Settings(
        data_dir=tmp_path,
        media_dir=media_dir,
        render_mock=True,
        mv_tool_enabled=True,
        mv_history_limit=20,
        mv_max_segments=8,
        mv_min_free_bytes=0,
    )
    import app.core.database as db_mod
    from app.mv import api as mv_api

    monkeypatch.setattr(db_mod, "engine", engine)
    monkeypatch.setattr(db_mod, "SessionLocal", factory)
    monkeypatch.setattr(mv_api, "SessionLocal", factory)
    monkeypatch.setattr(mv_api, "get_settings", lambda: settings)
    monkeypatch.setattr(service, "get_settings", lambda: settings)
    monkeypatch.setattr(mv_media, "get_settings", lambda: settings)
    wav = tmp_path / "voice.wav"
    subprocess.run(
        ["ffmpeg", "-y", "-v", "error", "-nostdin", "-f", "lavfi",
         "-i", "sine=frequency=440:duration=2", "-c:a", "pcm_s16le", str(wav)],
        check=True, capture_output=True, timeout=120,
    )
    from app.main import app

    return TestClient(app), factory, wav, tmp_path


def _png(name: str, color=(10, 20, 30)):
    import io

    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", (512, 512), color=color).save(buf, format="PNG")
    buf.seek(0)
    return (name, buf, "image/png")


def _post_task(client, wav: Path, roles, files, *, task_type="digital", aspect="9:16"):
    data = {"task_type": task_type, "aspect_ratio": aspect, "lyrics": "今天我们来认识原子的基本结构。"}
    if roles is not None:
        data["reference_roles"] = roles
    return client.post(
        "/api/mv/tasks",
        data=data,
        files=[
            ("audio", (wav.name, wav.read_bytes(), "audio/wav")),
            *[("reference_images", item) for item in files],
        ],
    )


def test_create_task_persists_role_manifest_and_legacy_flag(api_env):
    client, factory, wav, _tmp = api_env
    # 显式角色：人物先上传、场景后上传 → 语义按 role 而非顺序
    resp = _post_task(client, wav, ["portrait", "scene"], [_png("p.png"), _png("s.png", (90, 90, 90))])
    assert resp.status_code == 202, resp.text
    task = resp.json()
    assert task["reference_roles"] == ["portrait", "scene"]
    assert task["input_schema_version"] == "roles"

    # 旧客户端：不带 roles → 1 张 = composite，2 张 = scene + portrait
    single = _post_task(client, wav, None, [_png("c.png")])
    assert single.status_code == 202, single.text
    assert single.json()["reference_roles"] == ["composite"]
    assert single.json()["input_schema_version"] == "legacy"

    db = factory()
    try:
        row = service.get_task(db, single.json()["id"])
        assert mv_refs.manifest_paths(mv_refs.parse_manifest(row.reference_manifest)) == {
            "composite": service.reference_paths(row)[0]
        }
    finally:
        db.close()


def test_create_task_rejects_conflicting_roles(api_env):
    client, _factory, wav, _tmp = api_env
    resp = _post_task(
        client, wav, ["composite", "portrait"], [_png("c.png"), _png("p.png", (1, 2, 3))]
    )
    assert resp.status_code == 422
    assert resp.json()["detail"]["code"] == "mv_reference_role_conflict"

    scene_only = _post_task(client, wav, ["scene"], [_png("s.png")])
    assert scene_only.status_code == 422
    assert scene_only.json()["detail"]["code"] == "mv_reference_role_required"

    mismatched = _post_task(client, wav, ["portrait", "scene"], [_png("p.png")])
    assert mismatched.status_code == 422
    assert mismatched.json()["detail"]["code"] == "mv_reference_role_count_mismatch"
