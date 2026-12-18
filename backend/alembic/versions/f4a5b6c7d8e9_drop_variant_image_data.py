"""清理造型图片链路历史数据（保留造型文字记录）

- 删除由造型派生的公共资产库条目（如「角色·造型」），避免误删合法的含「·」场景名。
- 删除单集中多出的「角色·造型」重复本地实体（character/scene/prop）及其资产、绑定与引用。
- 删除 `episode_asset_refs` 中的造型引用，并清空 `series_asset_variants.project_asset_id/asset_version`。
- 若身份/本地实体的主图指针曾被造型图覆盖，回退到非造型的主定妆图。
- `series_asset_variants` 文本记录（name/description 等）保留不动。

Revision ID: f4a5b6c7d8e9
Revises: e3f4a5b6c7d8
Create Date: 2026-12-18
"""
from collections import defaultdict

import sqlalchemy as sa
from alembic import op

revision = "f4a5b6c7d8e9"
down_revision = "e3f4a5b6c7d8"
branch_labels = None
depends_on = None

_ENTITY_TABLES = {
    "character": ("character", "name", "portrait_asset_id"),
    "scene": ("scene", "title", "baseline_asset_id"),
    "prop": ("prop", "name", "anchor_asset_id"),
}


def _delete_in(bind: sa.Connection, table: str, column: str, ids) -> None:
    ids = sorted({i for i in ids if i})
    if not ids:
        return
    stmt = sa.text(f"DELETE FROM {table} WHERE {column} IN :ids").bindparams(
        sa.bindparam("ids", expanding=True)
    )
    bind.execute(stmt, {"ids": ids})


def _select_in(bind: sa.Connection, sql: str, ids, extra: dict | None = None):
    ids = sorted({i for i in ids if i})
    if not ids:
        return []
    stmt = sa.text(sql).bindparams(sa.bindparam("ids", expanding=True))
    params = {"ids": ids, **(extra or {})}
    return bind.execute(stmt, params).all()


def upgrade() -> None:
    bind = op.get_bind()

    variant_rows = bind.execute(
        sa.text(
            """
            SELECT v.id AS variant_id,
                   sa.series_id AS series_id,
                   sa.asset_type AS asset_type,
                   sa.canonical_name AS canonical_name,
                   v.name AS variant_name,
                   v.project_asset_id AS project_asset_id
            FROM series_asset_variants v
            JOIN series_assets sa ON sa.id = v.series_asset_id
            """
        )
    ).all()
    if not variant_rows:
        return

    # 系列 -> 造型派生出的完整名称（规范名·造型名）
    names_by_series: dict[str, set[str]] = defaultdict(set)
    pairs_by_series: dict[str, set[tuple[str, str]]] = defaultdict(set)
    derived_asset_ids: set[str] = set()
    for row in variant_rows:
        if row.project_asset_id:
            derived_asset_ids.add(row.project_asset_id)
        if not row.canonical_name or not row.variant_name:
            continue
        full_name = f"{row.canonical_name}·{row.variant_name}"
        names_by_series[row.series_id].add(full_name)
        pairs_by_series[row.series_id].add((row.asset_type, full_name))

    # 系列 -> 关联项目（通过单集）
    projects_by_series: dict[str, set[str]] = defaultdict(set)
    for sid, pid in bind.execute(
        sa.text("SELECT series_id, project_id FROM series_episodes WHERE project_id IS NOT NULL")
    ).all():
        projects_by_series[sid].add(pid)

    # 1) 删除造型派生的公共资产库条目
    deleted_library_ids: list[str] = []
    for sid, pairs in pairs_by_series.items():
        for asset_type, full_name in pairs:
            rows = bind.execute(
                sa.text(
                    """
                    SELECT id FROM series_library_assets
                    WHERE series_id = :sid AND asset_type = :asset_type AND name = :name
                    """
                ),
                {"sid": sid, "asset_type": asset_type, "name": full_name},
            ).all()
            deleted_library_ids.extend(r[0] for r in rows)
    _delete_in(bind, "series_library_assets", "id", deleted_library_ids)

    # 2) 收集造型派生的项目资产（按系列项目 + 变体指针 + 导入文件名）
    for sid, names in names_by_series.items():
        projects = projects_by_series.get(sid)
        if not projects or not names:
            continue
        rows = bind.execute(
            sa.text(
                "SELECT id FROM asset WHERE name IN :names AND project_id IN :projects"
            ).bindparams(
                sa.bindparam("names", expanding=True),
                sa.bindparam("projects", expanding=True),
            ),
            {"names": sorted(names), "projects": sorted(projects)},
        ).all()
        derived_asset_ids.update(r[0] for r in rows)
    for library_id in deleted_library_ids:
        rows = bind.execute(
            sa.text("SELECT id FROM asset WHERE file_path LIKE :pattern"),
            {"pattern": f"%sla_{library_id}_%"},
        ).all()
        derived_asset_ids.update(r[0] for r in rows)

    # 3) 单集中多出的「规范名·造型名」重复本地实体
    duplicate_entities: dict[str, set[str]] = defaultdict(set)
    for sid, pairs in pairs_by_series.items():
        projects = projects_by_series.get(sid)
        if not projects:
            continue
        for asset_type, full_name in pairs:
            spec = _ENTITY_TABLES.get(asset_type)
            if not spec:
                continue
            table, name_col, _ = spec
            rows = bind.execute(
                sa.text(
                    f"SELECT id FROM {table} WHERE project_id IN :projects AND {name_col} = :name"
                ).bindparams(sa.bindparam("projects", expanding=True)),
                {"projects": sorted(projects), "name": full_name},
            ).all()
            duplicate_entities[asset_type].update(r[0] for r in rows)

    # 重复实体名下的所有资产也视为造型派生资产
    for entity_ids in duplicate_entities.values():
        rows = _select_in(bind, "SELECT id FROM asset WHERE entity_id IN :ids", entity_ids)
        derived_asset_ids.update(r[0] for r in rows)

    # 若重复实体已被分镜引用则中止，避免误删正在使用的数据
    for asset_type, column in (
        ("character", "character_id"),
        ("scene", "scene_id"),
        ("prop", "prop_id"),
    ):
        ids = duplicate_entities.get(asset_type)
        if not ids:
            continue
        count = bind.execute(
            sa.text(
                f"SELECT count(*) FROM shot WHERE {column} IN :ids"
            ).bindparams(sa.bindparam("ids", expanding=True)),
            {"ids": sorted(ids)},
        ).scalar()
        if count:
            raise RuntimeError(
                f"造型重复实体仍被分镜引用，终止清理：{asset_type} x {count}"
            )

    # 4) 清理重复实体的依赖与实体本身
    all_dup_ids = {i for ids in duplicate_entities.values() for i in ids}
    for table, column in (
        ("series_entity_bindings", "entity_id"),
        ("character_prop_binding", "character_id"),
        ("character_prop_binding", "prop_id"),
        ("voice_profile", "character_id"),
        ("audio_segment", "character_id"),
        ("workspace_page_context", "entity_id"),
        ("scene_episode", "scene_id"),
        ("prop_lifecycle_event", "prop_id"),
        ("prop_shot_state", "prop_id"),
        ("prop_episode_snapshot", "prop_id"),
    ):
        if column == "prop_id":
            _delete_in(bind, table, column, duplicate_entities.get("prop", set()))
        else:
            _delete_in(bind, table, column, all_dup_ids)
    for asset_type, ids in duplicate_entities.items():
        if ids:
            _delete_in(bind, "asset", "entity_id", ids)
            _delete_in(bind, _ENTITY_TABLES[asset_type][0], "id", ids)

    # 5) 主图回退：本地实体指针指向造型图时，回退到该实体的非造型主定妆图
    if derived_asset_ids:
        for table, name_col, pointer_col in _ENTITY_TABLES.values():
            rows = _select_in(
                bind,
                f"SELECT id, {name_col} AS name FROM {table} WHERE {pointer_col} IN :ids",
                derived_asset_ids,
            )
            for row in rows:
                entity_id, entity_name = row[0], row[1]
                ident = bind.execute(
                    sa.text(
                        """
                        SELECT sa.canonical_name, sa.canonical_asset_id, sa.asset_id
                        FROM series_entity_bindings b
                        JOIN series_assets sa ON sa.id = b.series_asset_id
                        WHERE b.entity_id = :entity_id
                        ORDER BY b.created_at DESC
                        LIMIT 1
                        """
                    ),
                    {"entity_id": entity_id},
                ).first()
                preferred_name = (ident[0] if ident and ident[0] else entity_name)
                fallback = bind.execute(
                    sa.text(
                        """
                        SELECT id FROM asset
                        WHERE entity_id = :entity_id AND id NOT IN :derived
                        ORDER BY CASE WHEN name = :preferred THEN 0 ELSE 1 END,
                                 version DESC, updated_at DESC
                        LIMIT 1
                        """
                    ).bindparams(sa.bindparam("derived", expanding=True)),
                    {
                        "entity_id": entity_id,
                        "derived": sorted(derived_asset_ids),
                        "preferred": preferred_name,
                    },
                ).scalar()
                if not fallback and ident:
                    for candidate in (ident[1], ident[2]):
                        if candidate and candidate not in derived_asset_ids:
                            fallback = candidate
                            break
                bind.execute(
                    sa.text(f"UPDATE {table} SET {pointer_col} = :asset_id WHERE id = :id"),
                    {"asset_id": fallback, "id": entity_id},
                )

        # 系列身份主图指针回退
        identity_rows = bind.execute(
            sa.text(
                """
                SELECT id, asset_id, canonical_asset_id, canonical_asset_version,
                       approved_asset_version
                FROM series_assets
                WHERE canonical_asset_id IN :ids OR asset_id IN :ids
                """
            ).bindparams(sa.bindparam("ids", expanding=True)),
            {"ids": sorted(derived_asset_ids)},
        ).all()
        for row in identity_rows:
            main_asset = row.asset_id if row.asset_id not in derived_asset_ids else None
            canonical = (
                row.canonical_asset_id
                if row.canonical_asset_id not in derived_asset_ids
                else None
            )
            if not main_asset:
                main_asset = canonical
            if not canonical:
                canonical = main_asset
            canonical_version = row.canonical_asset_version
            approved_version = row.approved_asset_version
            if row.canonical_asset_id in derived_asset_ids:
                canonical_version = (
                    bind.execute(
                        sa.text("SELECT version FROM asset WHERE id = :id"),
                        {"id": canonical},
                    ).scalar()
                    if canonical
                    else None
                )
            if row.asset_id in derived_asset_ids:
                approved_version = (
                    bind.execute(
                        sa.text("SELECT version FROM asset WHERE id = :id"),
                        {"id": main_asset},
                    ).scalar()
                    if main_asset
                    else None
                )
            bind.execute(
                sa.text(
                    """
                    UPDATE series_assets
                    SET asset_id = :asset_id,
                        canonical_asset_id = :canonical,
                        canonical_asset_version = :canonical_version,
                        approved_asset_version = :approved_version
                    WHERE id = :id
                    """
                ),
                {
                    "asset_id": main_asset,
                    "canonical": canonical,
                    "canonical_version": canonical_version,
                    "approved_version": approved_version,
                    "id": row.id,
                },
            )

    # 6) 清理单集资产引用与任务输入引用：造型引用直接删除
    bind.execute(sa.text("DELETE FROM episode_asset_refs WHERE variant_id IS NOT NULL"))
    _delete_in(bind, "episode_asset_refs", "asset_id", derived_asset_ids)
    _delete_in(bind, "job_input_ref", "asset_id", derived_asset_ids)

    # 7) 清理公共库可能剩余的造型来源指针
    _clear = sa.text(
        "UPDATE series_library_assets SET source_asset_id = NULL WHERE source_asset_id IN :ids"
    ).bindparams(sa.bindparam("ids", expanding=True))
    if derived_asset_ids:
        bind.execute(_clear, {"ids": sorted(derived_asset_ids)})

    # 8) 删除造型派生的项目资产
    _delete_in(bind, "asset", "id", derived_asset_ids)

    # 9) 清空变体图片指针，保留造型文字记录
    bind.execute(
        sa.text(
            """
            UPDATE series_asset_variants
            SET project_asset_id = NULL, asset_version = NULL
            WHERE project_asset_id IS NOT NULL OR asset_version IS NOT NULL
            """
        )
    )


def downgrade() -> None:
    # 一次性数据清理不可逆；造型文字记录仍保留
    pass
