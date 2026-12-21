"""版本来源 / SemVer / Ed25519 签名 / 清单协议校验测试。"""
from __future__ import annotations

import base64
import json
from pathlib import Path

import httpx
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from app.core.version import get_app_version
from app.services.update import downloader
from app.services.update.errors import UpdateError
from app.services.update.manifest import validate_manifest
from app.services.update.signature import parse_public_key, parse_signature, verify_signature
from app.services.update.version import (
    compare_versions,
    is_newer,
    is_valid_version,
    parse_version,
)

REPO = Path(__file__).resolve().parents[2]


def make_keypair():
    key = Ed25519PrivateKey.generate()
    public_raw = key.public_key().public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )
    return key, base64.b64encode(public_raw).decode("ascii")


def raw_manifest(version="1.2.0", *, base="https://downloads.example.com/director-lab", **overrides):
    data = {
        "schema_version": 1,
        "product": "director-lab",
        "channel": "stable",
        "version": version,
        "display_name": f"Director-Lab {version}",
        "published_at": "2026-12-21T10:00:00Z",
        "min_updater_version": "1.0.0",
        "force_update": False,
        "release_notes": ["优化连续集工作流", "修复已知问题"],
        "assets": {
            "windows-x64": {
                "app": {
                    "file_name": "DirectorLab.exe",
                    "download_url": f"{base}/v{version}/DirectorLab.exe",
                    "size": 1024,
                    "sha256": "a" * 64,
                },
                "updater": {
                    "file_name": "DirectorLabUpdater.exe",
                    "version": "1.0.0",
                    "download_url": f"{base}/v{version}/DirectorLabUpdater.exe",
                    "size": 512,
                    "sha256": "b" * 64,
                },
            }
        },
    }
    data.update(overrides)
    return data


def signed_payload(manifest: dict, key) -> tuple[bytes, bytes]:
    raw = json.dumps(manifest, ensure_ascii=False).encode("utf-8")
    sig = base64.b64encode(key.sign(raw))
    return raw, sig


# ---------------------------------------------------------------------------
# 版本来源与 SemVer
# ---------------------------------------------------------------------------
def test_version_source_is_single_semver_and_matches_metadata():
    version_file = REPO / "VERSION"
    assert version_file.is_file()
    value = version_file.read_text(encoding="utf-8").strip()
    assert is_valid_version(value)
    assert get_app_version() == value
    pyproject = (REPO / "backend" / "pyproject.toml").read_text(encoding="utf-8")
    package = json.loads((REPO / "frontend" / "package.json").read_text(encoding="utf-8"))
    assert f'version = "{value}"' in pyproject
    assert package["version"] == value


def test_semver_compare_not_lexicographic():
    assert compare_versions("1.10.0", "1.9.0") == 1
    assert compare_versions("1.9.0", "1.10.0") == -1
    assert compare_versions("1.0.0", "1.0.0") == 0
    assert compare_versions("2.0.0", "1.99.99") == 1
    assert is_newer("1.2.0", "1.1.0")
    assert not is_newer("1.1.0", "1.1.0")
    assert not is_newer("1.0.9", "1.1.0")


def test_semver_prerelease_rules():
    assert compare_versions("1.0.0-alpha", "1.0.0") == -1
    assert compare_versions("1.0.0", "1.0.0-rc.1") == 1
    assert compare_versions("1.0.0-alpha", "1.0.0-alpha.1") == -1
    assert compare_versions("1.0.0-alpha.1", "1.0.0-beta") == -1
    assert compare_versions("1.0.0-rc.2", "1.0.0-rc.10") == -1
    assert compare_versions("1.0.0+build.1", "1.0.0+build.2") == 0


@pytest.mark.parametrize("bad", ["latest", "v1.2.0", "1.2", "1.2.3.4", "01.2.3", "1.2.x", ""])
def test_semver_rejects_invalid(bad):
    with pytest.raises(UpdateError) as e:
        parse_version(bad)
    assert e.value.code == "invalid_version"


# ---------------------------------------------------------------------------
# Ed25519 签名
# ---------------------------------------------------------------------------
def test_ed25519_signature_verify_and_tamper():
    key, pub_b64 = make_keypair()
    data = b'{"hello":"world"}'
    sig = key.sign(data)
    verify_signature(data, base64.b64encode(sig), pub_b64)
    verify_signature(data, sig.hex().encode(), pub_b64)
    verify_signature(data, sig, parse_public_key(pub_b64))
    with pytest.raises(UpdateError) as e:
        verify_signature(data + b" ", base64.b64encode(sig), pub_b64)
    assert e.value.code == "update_signature_invalid"


def test_signature_and_key_parse_errors():
    key, pub_b64 = make_keypair()
    sig = key.sign(b"x")
    assert parse_signature(base64.b64encode(sig)) == sig
    assert parse_signature(sig.hex()) == sig
    with pytest.raises(UpdateError) as e:
        parse_signature(b"not-a-signature")
    assert e.value.code == "update_signature_invalid"
    with pytest.raises(UpdateError) as e:
        parse_public_key("")
    assert e.value.code == "update_public_key_not_configured"
    with pytest.raises(UpdateError) as e:
        parse_public_key("AAAA")
    assert e.value.code == "update_public_key_invalid"


# ---------------------------------------------------------------------------
# 清单校验
# ---------------------------------------------------------------------------
def test_validate_manifest_good_has_update():
    m = validate_manifest(
        raw_manifest("1.2.0"),
        current_version="1.1.0",
        manifest_url="https://downloads.example.com/director-lab/latest.json",
    )
    assert m["has_update"] is True
    assert m["version"] == "1.2.0"
    assert m["assets"]["windows-x64"]["app"]["file_name"] == "DirectorLab.exe"
    assert m["release_notes"] == ["优化连续集工作流", "修复已知问题"]
    assert m["updater_upgrade_required"] is False


def test_validate_manifest_up_to_date_and_current_newer():
    m = validate_manifest(
        raw_manifest("1.2.0"),
        current_version="1.2.0",
        manifest_url="https://downloads.example.com/director-lab/latest.json",
    )
    assert m["has_update"] is False
    m2 = validate_manifest(
        raw_manifest("1.2.0"),
        current_version="1.3.0",
        manifest_url="https://downloads.example.com/director-lab/latest.json",
    )
    assert m2["has_update"] is False


def test_validate_manifest_rejects_insecure_and_untrusted_urls():
    url = "https://downloads.example.com/director-lab/latest.json"
    bad = raw_manifest()
    bad["assets"]["windows-x64"]["app"]["download_url"] = "http://downloads.example.com/v1.2.0/DirectorLab.exe"
    with pytest.raises(UpdateError) as e:
        validate_manifest(bad, current_version="1.1.0", manifest_url=url)
    assert e.value.code == "update_insecure_url"

    bad2 = raw_manifest()
    bad2["assets"]["windows-x64"]["app"]["download_url"] = "https://evil.example.net/DirectorLab.exe"
    with pytest.raises(UpdateError) as e:
        validate_manifest(bad2, current_version="1.1.0", manifest_url=url)
    assert e.value.code == "update_untrusted_host"

    # 额外信任域可显式放行
    ok = validate_manifest(
        bad2,
        current_version="1.1.0",
        manifest_url=url,
        trusted_hosts=("evil.example.net",),
    )
    assert ok["has_update"] is True


@pytest.mark.parametrize(
    "mutate,code",
    [
        (lambda d: d.update({"slot": "x", "schema_version": 2}), "invalid_manifest"),
        (lambda d: d.update({"product": "other"}), "invalid_manifest"),
        (lambda d: d.update({"channel": "beta"}), "invalid_manifest"),
        (lambda d: d.update({"version": "latest"}), "invalid_version"),
        (lambda d: d["assets"]["windows-x64"]["app"].update({"file_name": "../evil.exe"}), "invalid_manifest"),
        (lambda d: d["assets"]["windows-x64"]["app"].update({"sha256": "zz"}), "invalid_manifest"),
        (lambda d: d["assets"]["windows-x64"]["app"].update({"size": 0}), "invalid_manifest"),
        (lambda d: d["assets"]["windows-x64"]["app"].update({"size": 10**13}), "update_asset_too_large"),
        (lambda d: d.update({"force_update": "yes"}), "invalid_manifest"),
        (lambda d: d.update({"release_notes": "not-list"}), "invalid_manifest"),
        (lambda d: d["assets"]["windows-x64"].pop("updater"), "invalid_manifest"),
    ],
)
def test_validate_manifest_field_guards(mutate, code):
    data = raw_manifest()
    mutate(data)
    with pytest.raises(UpdateError) as e:
        validate_manifest(
            data,
            current_version="1.1.0",
            manifest_url="https://downloads.example.com/director-lab/latest.json",
        )
    assert e.value.code == code


def test_min_updater_version_requires_compatible_updater_asset():
    data = raw_manifest()
    data["min_updater_version"] = "2.0.0"
    with pytest.raises(UpdateError) as e:
        validate_manifest(
            data,
            current_version="1.1.0",
            manifest_url="https://downloads.example.com/director-lab/latest.json",
            updater_version="1.0.0",
        )
    assert e.value.code in ("invalid_manifest", "updater_incompatible")

    data["assets"]["windows-x64"]["updater"]["version"] = "2.0.0"
    ok = validate_manifest(
        data,
        current_version="1.1.0",
        manifest_url="https://downloads.example.com/director-lab/latest.json",
        updater_version="1.0.0",
    )
    assert ok["updater_upgrade_required"] is True


def test_release_config_bundled_defaults_and_settings_override(tmp_path, monkeypatch):
    from app.core.config import Settings
    from app.services.update import release_config

    monkeypatch.setattr(
        release_config, "load_bundled_release_config",
        lambda: {
            "channel": "stable",
            "manifest_url": "https://bundled.example.com/director-lab/latest.json",
            "public_key": "bundled-public-key",
            "trusted_hosts": ["cdn.example.com"],
        },
    )
    cfg = release_config.resolve_update_config(Settings(update_manifest_url="", update_public_key=""))
    assert cfg.manifest_url == "https://bundled.example.com/director-lab/latest.json"
    assert cfg.public_key == "bundled-public-key"
    assert cfg.trusted_hosts == ("cdn.example.com",)
    assert cfg.configured is True

    cfg2 = release_config.resolve_update_config(Settings(
        update_manifest_url="https://override.example.com/latest.json",
        update_public_key="override-key",
        update_trusted_hosts="a.example.com, b.example.com",
    ))
    assert cfg2.manifest_url == "https://override.example.com/latest.json"
    assert cfg2.public_key == "override-key"
    assert cfg2.trusted_hosts == ("a.example.com", "b.example.com")

    # 仓库自带 release_config.json 只能放公开部署信息（HTTPS 清单地址 / Ed25519 公钥 / CA 证书），
    # 绝不含私钥或任何长期访问令牌；可以留空占位，也允许写入实际部署的公开值
    raw_bundled = (REPO / "backend" / "app" / "services" / "update" / "release_config.json").read_text(encoding="utf-8")
    bundled = json.loads(raw_bundled)
    assert bundled["channel"] == "stable"
    assert isinstance(bundled.get("manifest_url", ""), str)
    assert bundled["manifest_url"] == "" or bundled["manifest_url"].startswith("https://")
    assert isinstance(bundled.get("public_key", ""), str)
    if bundled["manifest_url"]:
        host_part = bundled["manifest_url"].split("://", 1)[1].split("/", 1)[0]
        assert "@" not in host_part, "更新清单地址不允许内嵌凭据"
    lowered = raw_bundled.lower()
    for forbidden in ("private key", "ghp_", "github_pat_", "gho_", "x-access-token", "bearer "):
        assert forbidden not in lowered, f"release_config.json 不得包含敏感内容：{forbidden}"


def test_validate_manifest_release_url_must_be_https():
    data = raw_manifest(release_url="https://downloads.example.com/director-lab/releases/v1.2.0")
    m = validate_manifest(
        data,
        current_version="1.1.0",
        manifest_url="https://downloads.example.com/director-lab/latest.json",
    )
    assert m["release_url"] == "https://downloads.example.com/director-lab/releases/v1.2.0"

    bad = raw_manifest(release_url="http://downloads.example.com/releases/v1.2.0")
    with pytest.raises(UpdateError) as e:
        validate_manifest(
            bad,
            current_version="1.1.0",
            manifest_url="https://downloads.example.com/director-lab/latest.json",
        )
    assert e.value.code == "invalid_manifest"


def test_validate_manifest_history():
    data = raw_manifest(history=[
        {"version": "1.1.0", "published_at": "2026-11-01T00:00:00Z", "release_notes": ["旧版本"]},
        {"version": "bad", "release_notes": ["忽略"]},
    ])
    m = validate_manifest(
        data,
        current_version="1.0.0",
        manifest_url="https://downloads.example.com/director-lab/latest.json",
    )
    assert [h["version"] for h in m["history"]] == ["1.1.0"]


# ---------------------------------------------------------------------------
# 拉取 + 先验签再解析
# ---------------------------------------------------------------------------
def test_fetch_and_verify_manifest_with_mock_transport():
    key, pub_b64 = make_keypair()
    raw, sig = signed_payload(raw_manifest("1.2.0"), key)
    url = "https://downloads.example.com/director-lab/latest.json"

    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == url:
            return httpx.Response(200, content=raw)
        if str(request.url) == url + ".sig":
            return httpx.Response(200, content=sig)
        return httpx.Response(404)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    try:
        manifest = downloader.fetch_and_verify_manifest(
            url,
            pub_b64,
            current_version="1.1.0",
            updater_version="1.0.0",
            client=client,
        )
    finally:
        client.close()
    assert manifest["version"] == "1.2.0"
    assert manifest["has_update"] is True


def test_fetch_rejects_tampered_manifest_and_http_errors():
    key, pub_b64 = make_keypair()
    raw, sig = signed_payload(raw_manifest("1.2.0"), key)
    url = "https://downloads.example.com/director-lab/latest.json"
    tampered = raw.replace(b"1.2.0", b"1.3.0")

    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == url:
            return httpx.Response(200, content=tampered)
        return httpx.Response(200, content=sig)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    try:
        with pytest.raises(UpdateError) as e:
            downloader.fetch_and_verify_manifest(
                url, pub_b64, current_version="1.1.0", updater_version="1.0.0", client=client
            )
        assert e.value.code == "update_signature_invalid"
    finally:
        client.close()

    def handler_500(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500)

    client = httpx.Client(transport=httpx.MockTransport(handler_500))
    try:
        with pytest.raises(UpdateError) as e:
            downloader.fetch_and_verify_manifest(
                url, pub_b64, current_version="1.1.0", updater_version="1.0.0", client=client
            )
        assert e.value.code == "update_http_error"
    finally:
        client.close()


def test_manifest_without_signature_configured_fails_first():
    # 签名无效时不得进入 JSON 解析（否则会泄露“解析成功”的假象）
    key, pub_b64 = make_keypair()
    raw = b"{not json at all"
    url = "https://downloads.example.com/director-lab/latest.json"

    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == url:
            return httpx.Response(200, content=raw)
        return httpx.Response(200, content=base64.b64encode(b"\x00" * 64))

    client = httpx.Client(transport=httpx.MockTransport(handler))
    try:
        with pytest.raises(UpdateError) as e:
            downloader.fetch_and_verify_manifest(
                url, pub_b64, current_version="1.1.0", updater_version="1.0.0", client=client
            )
        assert e.value.code == "update_signature_invalid"
    finally:
        client.close()
