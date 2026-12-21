"""更新清单 latest.json 的协议校验。"""
from __future__ import annotations

import re
from urllib.parse import urlsplit

from app.services.update.errors import UpdateError
from app.services.update.version import compare_versions, is_newer, parse_version

PRODUCT = "director-lab"
CHANNEL = "stable"
PLATFORM = "windows-x64"
SCHEMA_VERSION = 1

APP_FILE_NAME = "DirectorLab.exe"
UPDATER_FILE_NAME = "DirectorLabUpdater.exe"
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


def _invalid(message: str) -> UpdateError:
    return UpdateError("invalid_manifest", f"更新清单无效：{message}", 502)


def parse_trusted_hosts(value: str | None) -> tuple[str, ...]:
    if not value:
        return ()
    return tuple(h.strip().lower() for h in str(value).split(",") if h.strip())


def _validate_https_url(url: str, allowed_hosts: set[str], label: str) -> str:
    if not isinstance(url, str) or not url.strip():
        raise _invalid(f"{label} 下载地址为空")
    parts = urlsplit(url.strip())
    if parts.scheme.lower() != "https":
        raise UpdateError("update_insecure_url", f"{label} 下载地址必须使用 HTTPS：{url}", 502)
    if not parts.hostname:
        raise _invalid(f"{label} 下载地址缺少主机名")
    if parts.username or parts.password:
        raise _invalid(f"{label} 下载地址不允许携带凭据")
    host = parts.hostname.lower()
    if host not in allowed_hosts:
        raise UpdateError(
            "update_untrusted_host",
            f"{label} 下载地址域名不在可信列表内：{host}",
            502,
            host=host,
        )
    return url.strip()


def _validate_asset(
    raw,
    *,
    label: str,
    expected_file_name: str,
    allowed_hosts: set[str],
    max_asset_size: int,
    require_version: bool = False,
) -> dict:
    if not isinstance(raw, dict):
        raise _invalid(f"assets.windows-x64.{label} 必须是对象")
    file_name = raw.get("file_name")
    if file_name != expected_file_name:
        raise _invalid(f"{label}.file_name 必须为 {expected_file_name}")
    download_url = raw.get("download_url")
    if not isinstance(download_url, str):
        raise _invalid(f"{label}.download_url 必须是字符串")
    url = _validate_https_url(download_url, allowed_hosts, label)
    size = raw.get("size")
    if isinstance(size, bool) or not isinstance(size, int) or size <= 0:
        raise _invalid(f"{label}.size 必须是正整数")
    if size > max_asset_size:
        raise UpdateError(
            "update_asset_too_large",
            f"{label} 文件大小 {size} 超过客户端上限 {max_asset_size}",
            502,
        )
    sha256 = raw.get("sha256")
    if not isinstance(sha256, str) or not _SHA256_RE.match(sha256.strip().lower()):
        raise _invalid(f"{label}.sha256 必须是 64 位十六进制")
    out = {
        "file_name": file_name,
        "download_url": url,
        "size": size,
        "sha256": sha256.strip().lower(),
    }
    version = raw.get("version")
    if version is not None:
        try:
            parse_version(str(version))
        except UpdateError as exc:
            raise _invalid(f"{label}.version 不是合法 SemVer: {version!r}") from exc
        out["version"] = str(version)
    elif require_version:
        raise _invalid(f"{label}.version 缺失（清单要求更高版本更新器时必须声明）")
    return out


def _validate_history(raw) -> list[dict]:
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise _invalid("history 必须是数组")
    out: list[dict] = []
    for item in raw[:50]:
        if not isinstance(item, dict):
            continue
        version = item.get("version")
        if not isinstance(version, str):
            continue
        try:
            parse_version(version)
        except UpdateError:
            continue
        notes = item.get("release_notes") or []
        if not isinstance(notes, list):
            notes = []
        out.append(
            {
                "version": version,
                "published_at": item.get("published_at") if isinstance(item.get("published_at"), str) else None,
                "release_notes": [str(n) for n in notes if isinstance(n, str)][:50],
            }
        )
    return out


def validate_manifest(
    data,
    *,
    current_version: str,
    manifest_url: str,
    trusted_hosts: tuple[str, ...] = (),
    updater_version: str = "1.0.0",
    max_asset_size: int = 1_000_000_000,
) -> dict:
    """校验清单字段与签名后的业务约束，返回规范化清单。"""
    if not isinstance(data, dict):
        raise _invalid("顶层必须是 JSON 对象")

    if data.get("schema_version") != SCHEMA_VERSION:
        raise _invalid(f"schema_version 必须为 {SCHEMA_VERSION}")
    if data.get("product") != PRODUCT:
        raise _invalid(f"product 必须为 {PRODUCT}")
    channel = data.get("channel")
    if channel != CHANNEL:
        raise _invalid(f"channel 仅支持 {CHANNEL}")

    version = data.get("version")
    if not isinstance(version, str):
        raise _invalid("version 缺失或不是字符串")
    parse_version(version)  # 抛 invalid_version

    current_parsed = parse_version(current_version)
    del current_parsed

    manifest_parts = urlsplit(manifest_url)
    if manifest_parts.scheme.lower() != "https":
        raise UpdateError("update_insecure_url", f"更新清单地址必须使用 HTTPS：{manifest_url}", 502)
    if not manifest_parts.hostname:
        raise _invalid("更新清单地址缺少主机名")
    allowed_hosts = {manifest_parts.hostname.lower(), *[h.lower() for h in trusted_hosts]}

    min_updater = data.get("min_updater_version", "1.0.0")
    if not isinstance(min_updater, str):
        raise _invalid("min_updater_version 必须是字符串")
    parse_version(min_updater)

    force_update = data.get("force_update", False)
    if not isinstance(force_update, bool):
        raise _invalid("force_update 必须是布尔值")

    display_name = data.get("display_name")
    if display_name is not None and not isinstance(display_name, str):
        raise _invalid("display_name 必须是字符串")
    display_name = display_name or f"Director-Lab {version}"

    published_at = data.get("published_at")
    if published_at is not None and not isinstance(published_at, str):
        raise _invalid("published_at 必须是字符串")

    notes_raw = data.get("release_notes") or []
    if not isinstance(notes_raw, list) or any(not isinstance(n, str) for n in notes_raw):
        raise _invalid("release_notes 必须是字符串数组")
    release_notes = [n for n in notes_raw if n.strip()][:100]

    release_url = data.get("release_url")
    if release_url is not None:
        if not isinstance(release_url, str):
            raise _invalid("release_url 必须是字符串")
        release_url = release_url.strip()
        parsed_url = urlsplit(release_url)
        if parsed_url.scheme.lower() != "https" or not parsed_url.hostname or parsed_url.username or parsed_url.password:
            raise _invalid("release_url 必须是合法 HTTPS 地址且不允许携带凭据")

    assets = data.get("assets")
    if not isinstance(assets, dict):
        raise _invalid("assets 缺失")
    platform_assets = assets.get(PLATFORM)
    if not isinstance(platform_assets, dict):
        raise _invalid(f"assets.{PLATFORM} 缺失")

    min_upgrade_required = compare_versions(min_updater, updater_version) > 0
    app_asset = _validate_asset(
        platform_assets.get("app"),
        label="app",
        expected_file_name=APP_FILE_NAME,
        allowed_hosts=allowed_hosts,
        max_asset_size=max_asset_size,
    )
    updater_raw = platform_assets.get("updater")
    if updater_raw is None:
        raise _invalid("缺少 updater 资产（发布清单必须同时提供主程序与独立更新器）")
    updater_asset = _validate_asset(
        updater_raw,
        label="updater",
        expected_file_name=UPDATER_FILE_NAME,
        allowed_hosts=allowed_hosts,
        max_asset_size=max_asset_size,
        require_version=min_upgrade_required,
    )
    if updater_asset.get("version") is not None:
        if compare_versions(updater_asset["version"], min_updater) < 0:
            raise UpdateError(
                "updater_incompatible",
                f"更新器资产版本 {updater_asset['version']} 低于清单要求 {min_updater}",
                502,
            )

    has_update = is_newer(version, current_version)
    normalized = {
        "schema_version": SCHEMA_VERSION,
        "product": PRODUCT,
        "channel": CHANNEL,
        "version": version,
        "display_name": display_name,
        "published_at": published_at,
        "min_updater_version": min_updater,
        "force_update": force_update,
        "release_notes": release_notes,
        "release_url": release_url,
        "assets": {
            PLATFORM: {
                "app": app_asset,
                "updater": updater_asset,
            }
        },
        "has_update": has_update,
        "updater_upgrade_required": min_upgrade_required,
        "history": _validate_history(data.get("history")),
    }
    return normalized
