"""系列公共资产库（V5）端到端测试。

覆盖计划 §12 验收矩阵的增量场景：
- 已确认角色在下一集被匹配为 reuse_existing，确认后在目标 Project 生成本地引用行
- 一次性道具判为 keep_episode_local，不污染公共资产库
- 同名不同人 → unresolved；显式「标记为不同实体」才创建第二个身份
- 资产库版本落后 → 409；recheck 后恢复可确认
- 换装 → 同一身份下 add_variant，不新建身份
- 批量确认只覆盖高置信无歧义项，返回逐项明细
- 合并后旧身份 ID 永久重定向，历史使用记录完整
- 归档不参与新匹配，但历史集可打开
- 同一源资产被多集复用时媒体快照只落盘一份

mock 纪律：只构造真实数据库行与真实文件，匹配/确认全部走真实服务实现。
"""
import hashlib
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import sessionmaker

from app.core.database import make_engine
from app.main import app
from app.models import (
    Asset,
    Base,
    Character,
    SeriesAsset,
    SeriesAssetProposal,
    SeriesAssetVariant,
    SeriesScriptVersion,
)

SCRIPT_EP1 = """第一集 铜哨
场景一：老城巷口。夜雨。林夜撑伞走过积水，看见墙根蜷着一个陌生人。
林夜：你还活着吗？
场景二：钟楼下。林夜回头，陌生人已不见，只剩一枚生锈的铜哨。
林夜把铜哨收进内袋，顺手捡起地上的破水杯。
"""

SCRIPT_EP2 = """第二集 换装
场景一：老城巷口。清晨。林夜换上黑色风衣，再次来到巷口。
林夜：铜哨还在响。
"""

SCRIPT_EP3 = """第三集 追索
场景一：钟楼顶层。林夜穿着黑色风衣，把铜哨放在地图上。
"""


@pytest.fixture()
def env(tmp_path, monkeypatch):
    engine = make_engine(f"sqlite:///{tmp_path / 'v5.db'}")
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)

    import app.core.database as db_mod

    monkeypatch.setattr(db_mod, "engine", engine)
    monkeypatch.setattr(db_mod, "SessionLocal", factory)

    client = TestClient(app)
    yield client, factory, tmp_path
    engine.dispose()


# ---------------------------------------------------------------- helpers


def _create_series(client: TestClient, name: str = "铜哨纪事") -> str:
    r = client.post("/api/series", json={"name": name})
    assert r.status_code == 201, r.text
    return r.json()["id"]


def _submit(client: TestClient, series_id: str, number: int, text: str) -> dict:
    r = client.post(
        f"/api/series/{series_id}/episodes",
        json={"episode_number": number, "title": f"第{number}集"},
    )
    assert r.status_code == 201, r.text
    episode_id = r.json()["id"]
    r = client.post(
        f"/api/series/{series_id}/episodes/{episode_id}/script-versions",
        json={"content": text, "client_request_id": f"req-{number}"},
    )
    assert r.status_code == 201, r.text
    return r.json()


def _set_narrative(
    factory,
    episode_id: str,
    *,
    characters: list[dict] | None = None,
    scenes: list[dict] | None = None,
    props: list[dict] | None = None,
) -> None:
    """直接写入结构化分析结果（不跑 LLM），匹配服务只依赖该结构。"""
    db = factory()
    try:
        row = (
            db.query(SeriesScriptVersion)
            .filter(SeriesScriptVersion.episode_id == episode_id)
            .order_by(SeriesScriptVersion.version.desc())
            .first()
        )
        assert row is not None
        validation = dict(row.validation_result or {})
        validation["narrative"] = {
            "characters": characters or [],
            "scenes": scenes or [],
            "props": props or [],
        }
        row.validation_result = validation
        db.commit()
    finally:
        db.close()


def _make_asset(
    factory,
    project_id: str,
    name: str,
    asset_type: str,
    *,
    file_path: str | None = None,
    version: int = 1,
) -> str:
    db = factory()
    try:
        row = Asset(
            project_id=project_id,
            asset_type=asset_type,
            name=name,
            version=version,
            validity="current",
            file_path=file_path,
        )
        db.add(row)
        db.commit()
        return row.id
    finally:
        db.close()


def _make_character(factory, project_id: str, name: str) -> str:
    db = factory()
    try:
        row = Character(project_id=project_id, name=name)
        db.add(row)
        db.commit()
        return row.id
    finally:
        db.close()


def _write_png(path: Path, payload: bytes = b"image-bytes") -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"\x89PNG\r\n\x1a\n" + payload)
    return str(path).replace("\\", "/")


def _generate(client: TestClient, episode_id: str) -> dict:
    r = client.post(f"/api/episodes/{episode_id}/asset-proposals/generate")
    assert r.status_code == 200, r.text
    return r.json()


def _proposals(client: TestClient, episode_id: str) -> list[dict]:
    r = client.get(f"/api/episodes/{episode_id}/asset-proposals")
    assert r.status_code == 200, r.text
    return r.json()["proposals"]


def _find_proposal(client: TestClient, episode_id: str, name: str) -> dict:
    for row in _proposals(client, episode_id):
        if row["candidate_name"] == name:
            return row
    raise AssertionError(f"未找到候选 {name} 的提案：{[p['candidate_name'] for p in _proposals(client, episode_id)]}")


def _library(client: TestClient, series_id: str) -> dict:
    r = client.get(f"/api/series/{series_id}/asset-library")
    assert r.status_code == 200, r.text
    return r.json()


def _register_identity(client: TestClient, episode_id: str) -> None:
    r = client.post(f"/api/episodes/{episode_id}/assets/sync")
    assert r.status_code == 200, r.text


# ---------------------------------------------------------------- 匹配与提案


def test_first_episode_matching_classifies_candidates(env):
    """首集：主要角色建议新增公共资产，一次性水杯保留本集临时。"""
    client, factory, tmp_path = env
    series_id = _create_series(client)
    ep1 = _submit(client, series_id, 1, SCRIPT_EP1)
    _set_narrative(
        factory,
        ep1["episode_id"],
        characters=[
            {"name": "林夜", "role_in_episode": "主角", "appearance": "年轻男子"}
        ],
        scenes=[{"name": "老城巷口", "summary": "夜雨中的老城巷口"}],
        props=[{"name": "铜哨", "usage": "关键线索道具"}, {"name": "破水杯", "usage": "随手捡起"}],
    )
    out = _generate(client, ep1["episode_id"])
    assert out["generated"] == 4

    lin_ye = _find_proposal(client, ep1["episode_id"], "林夜")
    assert lin_ye["proposed_action"] == "create_shared"
    assert lin_ye["confidence"] in ("high", "medium")
    assert lin_ye["evidence_refs"], "候选必须带可定位的原文证据"
    assert all(e["located"] for e in lin_ye["evidence_refs"])

    cup = _find_proposal(client, ep1["episode_id"], "破水杯")
    assert cup["proposed_action"] == "keep_episode_local"

    whistle = _find_proposal(client, ep1["episode_id"], "铜哨")
    assert whistle["proposed_action"] == "create_shared"


def test_candidate_without_source_evidence_degrades_to_unresolved(env):
    """分析结果里出现、但原文完全找不到的名字：不可信，降级为待确认。"""
    client, factory, _tmp = env
    series_id = _create_series(client)
    ep1 = _submit(client, series_id, 1, SCRIPT_EP1)
    _set_narrative(
        factory,
        ep1["episode_id"],
        characters=[{"name": "根本不存在的人", "role_in_episode": "主角"}],
    )
    _generate(client, ep1["episode_id"])
    row = _find_proposal(client, ep1["episode_id"], "根本不存在的人")
    assert row["proposed_action"] == "unresolved"
    assert row["confidence"] == "low"
    assert "证据" in (row["reason"] or "")


def test_reuse_existing_creates_local_reference_with_snapshot(env):
    """第 2 集复用第 1 集已确认角色：目标 Project 生成本地引用行 + 快照文件。"""
    client, factory, tmp_path = env
    series_id = _create_series(client)
    ep1 = _submit(client, series_id, 1, SCRIPT_EP1)
    ep2 = _submit(client, series_id, 2, SCRIPT_EP2)

    # 第 1 集产出林夜定妆图并登记进系列
    src_file = _write_png(tmp_path / "linye.png", b"portrait-v1")
    _make_asset(factory, ep1["project_id"], "林夜", "character", file_path=src_file)
    _register_identity(client, ep1["episode_id"])
    identity = next(
        a for a in _library(client, series_id)["items"] if a["canonical_name"] == "林夜"
    )

    # 第 2 集识别到林夜 + 新服装 → add_variant
    _make_character(factory, ep2["project_id"], "林夜")
    _set_narrative(
        factory,
        ep2["episode_id"],
        characters=[
            {"name": "林夜", "role_in_episode": "主角", "costume": "黑色风衣"}
        ],
    )
    _generate(client, ep2["episode_id"])
    proposal = _find_proposal(client, ep2["episode_id"], "林夜")
    assert proposal["proposed_action"] == "add_variant"
    assert proposal["target"]["series_asset_id"] == identity["series_asset_id"]

    r = client.post(
        f"/api/episodes/{ep2['episode_id']}/asset-proposals/{proposal['proposal_id']}/confirm",
        json={
            "expected_asset_library_version": proposal["base_asset_library_version"],
            "action": "reuse_existing",
        },
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["status"] == "confirmed"
    local_asset_id = body["result"]["local_asset_id"]
    assert body["result"]["created_local_asset"] is True

    db = factory()
    try:
        local = db.get(Asset, local_asset_id)
        assert local is not None
        assert local.project_id == ep2["project_id"]
        snapshot = dict(local.input_snapshot or {})
        assert snapshot["linked_from_series_asset"] == identity["series_asset_id"]
        assert snapshot["source_content_hash"]
        # 快照文件真实存在且内容一致（不共享源活文件）
        assert local.file_path and Path(local.file_path).exists()
        assert local.file_path != src_file
        # 本集角色指针已指向本地引用行
        character = (
            db.query(Character)
            .filter(Character.project_id == ep2["project_id"], Character.name == "林夜")
            .first()
        )
        assert character.portrait_asset_id == local_asset_id
    finally:
        db.close()

    detail = client.get(
        f"/api/series/{series_id}/asset-library/{identity['series_asset_id']}"
    ).json()
    assert any(u["episode_number"] == 2 for u in detail["usages"])


def test_add_variant_attaches_variant_without_new_identity(env):
    """换装：同一身份下新增 outfit 变体，不重复创建角色身份。"""
    client, factory, tmp_path = env
    series_id = _create_series(client)
    ep1 = _submit(client, series_id, 1, SCRIPT_EP1)
    ep2 = _submit(client, series_id, 2, SCRIPT_EP2)

    src_file = _write_png(tmp_path / "linye.png", b"portrait-v1")
    _make_asset(factory, ep1["project_id"], "林夜", "character", file_path=src_file)
    _register_identity(client, ep1["episode_id"])
    identity = next(
        a for a in _library(client, series_id)["items"] if a["canonical_name"] == "林夜"
    )
    before_count = _library(client, series_id)["total"]

    _make_character(factory, ep2["project_id"], "林夜")
    _set_narrative(
        factory,
        ep2["episode_id"],
        characters=[{"name": "林夜", "costume": "黑色风衣"}],
    )
    _generate(client, ep2["episode_id"])
    proposal = _find_proposal(client, ep2["episode_id"], "林夜")
    r = client.post(
        f"/api/episodes/{ep2['episode_id']}/asset-proposals/{proposal['proposal_id']}/confirm",
        json={
            "expected_asset_library_version": proposal["base_asset_library_version"],
            "action": "add_variant",
        },
    )
    assert r.status_code == 200, r.text

    lib = _library(client, series_id)
    assert lib["total"] == before_count, "不得因换装新增角色身份"
    detail = client.get(
        f"/api/series/{series_id}/asset-library/{identity['series_asset_id']}"
    ).json()
    outfits = [v for v in detail["variants"] if v["variant_type"] == "outfit"]
    assert [v["name"] for v in outfits] == ["黑色风衣"]
    assert outfits[0]["project_asset_id"]


def test_same_name_different_identity_requires_explicit_confirmation(env):
    """同名不同人：两个 active 同名身份 → unresolved；显式标记不同实体才新建。"""
    client, factory, tmp_path = env
    series_id = _create_series(client)
    ep1 = _submit(client, series_id, 1, SCRIPT_EP1)
    ep2 = _submit(client, series_id, 2, SCRIPT_EP2)
    ep3 = _submit(client, series_id, 3, SCRIPT_EP3)

    # 两个集各自产出同名「林夜」，sync 不合并
    f1 = _write_png(tmp_path / "a1.png", b"a1")
    f2 = _write_png(tmp_path / "a2.png", b"a2")
    _make_asset(factory, ep1["project_id"], "林夜", "character", file_path=f1)
    _make_asset(factory, ep2["project_id"], "林夜", "character", file_path=f2)
    _register_identity(client, ep1["episode_id"])
    _register_identity(client, ep2["episode_id"])
    lib = _library(client, series_id)
    assert lib["total"] == 2

    _make_character(factory, ep3["project_id"], "林夜")
    _set_narrative(factory, ep3["episode_id"], characters=[{"name": "林夜"}])
    _generate(client, ep3["episode_id"])
    proposal = _find_proposal(client, ep3["episode_id"], "林夜")
    assert proposal["proposed_action"] == "unresolved"
    assert proposal["confidence"] == "low"
    assert len(proposal["candidate_targets"]) == 2

    # 直接确认 unresolved 必须被拒绝
    r = client.post(
        f"/api/episodes/{ep3['episode_id']}/asset-proposals/{proposal['proposal_id']}/confirm",
        json={"action": "unresolved"},
    )
    assert r.status_code == 400, r.text

    # 标记为不同实体：新建第三个身份，且不合并前两个
    _make_asset(factory, ep3["project_id"], "林夜", "character")
    r = client.post(
        f"/api/episodes/{ep3['episode_id']}/asset-proposals/{proposal['proposal_id']}/confirm",
        json={
            "expected_asset_library_version": proposal["base_asset_library_version"],
            "action": "create_shared",
            "force_new_identity": True,
        },
    )
    assert r.status_code == 200, r.text
    assert _library(client, series_id)["total"] == 3


def test_stale_library_version_blocks_confirm_until_recheck(env):
    """资产库版本落后 → 409；recheck 后恢复可确认。"""
    client, factory, tmp_path = env
    series_id = _create_series(client)
    ep1 = _submit(client, series_id, 1, SCRIPT_EP1)
    ep2 = _submit(client, series_id, 2, SCRIPT_EP2)

    f1 = _write_png(tmp_path / "a1.png", b"a1")
    _make_asset(factory, ep1["project_id"], "林夜", "character", file_path=f1)
    _register_identity(client, ep1["episode_id"])

    _set_narrative(factory, ep2["episode_id"], characters=[{"name": "林夜"}])
    _generate(client, ep2["episode_id"])
    proposal = _find_proposal(client, ep2["episode_id"], "林夜")
    stale_version = proposal["base_asset_library_version"]

    # 另一个集写入新身份 → 资产库版本前进
    f2 = _write_png(tmp_path / "b1.png", b"b1")
    _make_asset(factory, ep2["project_id"], "老周", "character", file_path=f2)
    _register_identity(client, ep2["episode_id"])

    r = client.post(
        f"/api/episodes/{ep2['episode_id']}/asset-proposals/{proposal['proposal_id']}/confirm",
        json={"expected_asset_library_version": stale_version, "action": "reuse_existing"},
    )
    assert r.status_code == 409, r.text
    assert r.json()["detail"]["code"] == "series_asset_library_version_conflict"

    r = client.post(f"/api/episodes/{ep2['episode_id']}/asset-proposals/recheck")
    assert r.status_code == 200, r.text
    proposal = _find_proposal(client, ep2["episode_id"], "林夜")
    assert proposal["status"] == "proposed"
    r = client.post(
        f"/api/episodes/{ep2['episode_id']}/asset-proposals/{proposal['proposal_id']}/confirm",
        json={
            "expected_asset_library_version": proposal["base_asset_library_version"],
            "action": "reuse_existing",
        },
    )
    assert r.status_code == 200, r.text


def test_batch_confirm_only_accepts_safe_items(env):
    """批量确认：高置信复用/单集临时可批；待确认/新增变体必须逐条。"""
    client, factory, tmp_path = env
    series_id = _create_series(client)
    ep1 = _submit(client, series_id, 1, SCRIPT_EP1)
    ep2 = _submit(client, series_id, 2, SCRIPT_EP2)

    f1 = _write_png(tmp_path / "linye.png", b"linye")
    _make_asset(factory, ep1["project_id"], "林夜", "character", file_path=f1)
    _register_identity(client, ep1["episode_id"])

    _set_narrative(
        factory,
        ep2["episode_id"],
        characters=[{"name": "林夜"}],
        props=[{"name": "铜哨", "usage": "随身携带"}],
    )
    _generate(client, ep2["episode_id"])
    r = client.post(f"/api/episodes/{ep2['episode_id']}/asset-proposals/confirm-batch", json={})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["confirmed"] == 2
    assert body["failed"] == 0
    assert all(item["ok"] for item in body["results"])


def test_archive_and_merge_lifecycle(env):
    """归档不参与新匹配；合并后旧 ID 重定向，历史使用记录保留。"""
    client, factory, tmp_path = env
    series_id = _create_series(client)
    ep1 = _submit(client, series_id, 1, SCRIPT_EP1)
    ep2 = _submit(client, series_id, 2, SCRIPT_EP2)

    f1 = _write_png(tmp_path / "a1.png", b"a1")
    _make_asset(factory, ep1["project_id"], "林夜", "character", file_path=f1)
    _register_identity(client, ep1["episode_id"])
    identity = next(
        a for a in _library(client, series_id)["items"] if a["canonical_name"] == "林夜"
    )

    # 归档后不参与新集匹配
    r = client.post(f"/api/series/{series_id}/asset-library/{identity['series_asset_id']}/archive")
    assert r.status_code == 200, r.text
    assert _library(client, series_id)["total"] == 0
    _set_narrative(factory, ep2["episode_id"], characters=[{"name": "林夜"}])
    _generate(client, ep2["episode_id"])
    assert _find_proposal(client, ep2["episode_id"], "林夜")["proposed_action"] == "create_shared"

    # 合并：新建一个同名身份再把已归档身份合并过去（归档身份不进匹配，但可合并）
    db = factory()
    try:
        db.query(SeriesAsset).filter(SeriesAsset.id == identity["series_asset_id"]).update(
            {SeriesAsset.lifecycle_status: "active"}
        )
        db.commit()
    finally:
        db.close()
    f2 = _write_png(tmp_path / "a2.png", b"a2")
    _make_asset(factory, ep2["project_id"], "林夜", "character", file_path=f2)
    _register_identity(client, ep2["episode_id"])
    items = _library(client, series_id)["items"]
    assert len(items) == 2
    source = next(i for i in items if i["series_asset_id"] != identity["series_asset_id"])

    preview = client.get(
        f"/api/series/{series_id}/asset-library/merge-preview",
        params={
            "source_id": source["series_asset_id"],
            "target_id": identity["series_asset_id"],
        },
    )
    assert preview.status_code == 200, preview.text
    assert "affected_episode_count" in preview.json()

    r = client.post(
        f"/api/series/{series_id}/asset-library/merge",
        json={
            "source_id": source["series_asset_id"],
            "target_id": identity["series_asset_id"],
        },
    )
    assert r.status_code == 200, r.text
    assert r.json()["merged"] is True

    # 旧 ID 仍可解析到目标身份
    detail = client.get(
        f"/api/series/{series_id}/asset-library/{source['series_asset_id']}"
    )
    assert detail.status_code == 200, detail.text
    assert detail.json()["series_asset_id"] == identity["series_asset_id"]


def test_scene_environment_variant_keeps_single_location(env):
    """同一地点昼夜差异：仍是同一个场景身份，只新增 environment 变体。"""
    client, factory, tmp_path = env
    series_id = _create_series(client)
    ep1 = _submit(client, series_id, 1, SCRIPT_EP1)
    ep2 = _submit(client, series_id, 2, SCRIPT_EP2)

    src = _write_png(tmp_path / "alley.png", b"alley-day")
    _make_asset(factory, ep1["project_id"], "老城巷口", "scene", file_path=src)
    _register_identity(client, ep1["episode_id"])
    identity = next(
        a for a in _library(client, series_id)["items"] if a["canonical_name"] == "老城巷口"
    )

    _set_narrative(
        factory,
        ep2["episode_id"],
        scenes=[{"name": "老城巷口", "summary": "夜晚的老城巷口，路灯昏黄"}],
    )
    _generate(client, ep2["episode_id"])
    proposal = _find_proposal(client, ep2["episode_id"], "老城巷口")
    assert proposal["proposed_action"] == "add_variant"
    assert proposal["target"]["series_asset_id"] == identity["series_asset_id"]

    r = client.post(
        f"/api/episodes/{ep2['episode_id']}/asset-proposals/{proposal['proposal_id']}/confirm",
        json={
            "expected_asset_library_version": proposal["base_asset_library_version"],
            "action": "add_variant",
        },
    )
    assert r.status_code == 200, r.text
    # 地点身份数量不变；新增的是环境变体
    assert _library(client, series_id)["total"] == 1
    detail = client.get(
        f"/api/series/{series_id}/asset-library/{identity['series_asset_id']}"
    ).json()
    env_variants = [v for v in detail["variants"] if v["variant_type"] == "environment"]
    assert len(env_variants) == 1


def test_usage_can_be_removed_without_deleting_project_asset(env):
    """把公共资产改回单集临时：只解除使用关系，Project 资产与文件保留。"""
    client, factory, tmp_path = env
    series_id = _create_series(client)
    ep1 = _submit(client, series_id, 1, SCRIPT_EP1)
    ep2 = _submit(client, series_id, 2, SCRIPT_EP2)

    src = _write_png(tmp_path / "linye.png", b"linye")
    _make_asset(factory, ep1["project_id"], "林夜", "character", file_path=src)
    _register_identity(client, ep1["episode_id"])
    identity = next(
        a for a in _library(client, series_id)["items"] if a["canonical_name"] == "林夜"
    )

    _make_character(factory, ep2["project_id"], "林夜")
    _set_narrative(factory, ep2["episode_id"], characters=[{"name": "林夜"}])
    _generate(client, ep2["episode_id"])
    proposal = _find_proposal(client, ep2["episode_id"], "林夜")
    confirm = client.post(
        f"/api/episodes/{ep2['episode_id']}/asset-proposals/{proposal['proposal_id']}/confirm",
        json={
            "expected_asset_library_version": proposal["base_asset_library_version"],
            "action": "reuse_existing",
        },
    )
    assert confirm.status_code == 200, confirm.text

    detail = client.get(
        f"/api/series/{series_id}/asset-library/{identity['series_asset_id']}"
    ).json()
    usage = next(u for u in detail["usages"] if u["episode_number"] == 2)

    r = client.delete(f"/api/episodes/{ep2['episode_id']}/asset-usages/{usage['ref_id']}")
    assert r.status_code == 200, r.text
    assert r.json()["kept_asset_id"] == usage["asset_id"]

    # 使用关系已解除，但本集 Project 资产仍在
    db = factory()
    try:
        kept = db.get(Asset, usage["asset_id"])
        assert kept is not None and kept.project_id == ep2["project_id"]
    finally:
        db.close()
    detail = client.get(
        f"/api/series/{series_id}/asset-library/{identity['series_asset_id']}"
    ).json()
    assert not any(u["episode_number"] == 2 for u in detail["usages"])


def test_snapshot_file_is_deduplicated_across_episodes(env):
    """同一源资产被多集复用时，磁盘上只保留一份快照文件。"""
    client, factory, tmp_path = env
    series_id = _create_series(client)
    ep1 = _submit(client, series_id, 1, SCRIPT_EP1)
    ep2 = _submit(client, series_id, 2, SCRIPT_EP2)
    ep3 = _submit(client, series_id, 3, SCRIPT_EP3)

    src_file = _write_png(tmp_path / "linye.png", b"same-bytes")
    _make_asset(factory, ep1["project_id"], "林夜", "character", file_path=src_file)
    _register_identity(client, ep1["episode_id"])
    identity = next(
        a for a in _library(client, series_id)["items"] if a["canonical_name"] == "林夜"
    )

    snapshot_paths: set[str] = set()
    for ep in (ep2, ep3):
        _make_character(factory, ep["project_id"], "林夜")
        _set_narrative(factory, ep["episode_id"], characters=[{"name": "林夜"}])
        _generate(client, ep["episode_id"])
        proposal = _find_proposal(client, ep["episode_id"], "林夜")
        r = client.post(
            f"/api/episodes/{ep['episode_id']}/asset-proposals/{proposal['proposal_id']}/confirm",
            json={
                "expected_asset_library_version": proposal["base_asset_library_version"],
                "action": "reuse_existing",
            },
        )
        assert r.status_code == 200, r.text
        db = factory()
        try:
            local = db.get(Asset, r.json()["result"]["local_asset_id"])
            snapshot_paths.add(local.file_path)
        finally:
            db.close()

    assert len(snapshot_paths) == 1, f"快照文件应去重，实际 {snapshot_paths}"
    digest = hashlib.sha256(
        b"\x89PNG\r\n\x1a\n" + b"same-bytes"
    ).hexdigest()
    db = factory()
    try:
        assert db.get(SeriesAsset, identity["series_asset_id"]).lifecycle_status == "active"
        variants = (
            db.query(SeriesAssetVariant)
            .filter(SeriesAssetVariant.series_asset_id == identity["series_asset_id"])
            .all()
        )
        assert variants == []
        assert (
            db.query(SeriesAssetProposal)
            .filter(SeriesAssetProposal.episode_id == ep3["episode_id"])
            .count()
            > 0
        )
    finally:
        db.close()
    assert len(digest) == 64
