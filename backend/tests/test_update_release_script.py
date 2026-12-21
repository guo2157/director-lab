"""发布脚本测试：密钥生成、清单生成/签名、验签与资产摘要校验。"""
from __future__ import annotations

import base64
import importlib.util
import json
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from app.services.update import downloader
from app.services.update.errors import UpdateError
from app.services.update.signature import verify_signature

REPO = Path(__file__).resolve().parents[2]


def _load_script(name: str):
    path = REPO / "scripts" / f"{name}.py"
    spec = importlib.util.spec_from_file_location(f"dlab_script_{name}", path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def _pub_b64_from_private_file(path: Path) -> str:
    key = serialization.load_pem_private_key(path.read_bytes(), password=None)
    raw = key.public_key().public_bytes(
        encoding=serialization.Encoding.Raw, format=serialization.PublicFormat.Raw
    )
    return base64.b64encode(raw).decode("ascii")


def test_generate_keys_and_build_release_roundtrip(tmp_path):
    gen = _load_script("generate_update_keys")
    release = _load_script("build_release")
    verify_script = _load_script("verify_update_release")

    key_path = tmp_path / "signing-key.pem"
    keys = gen.generate_keypair(key_path)
    assert key_path.is_file()
    assert _pub_b64_from_private_file(key_path) == keys["public_key_base64"]
    with pytest.raises(FileExistsError):
        gen.generate_keypair(key_path)

    artifacts = tmp_path / "dist_desktop"
    artifacts.mkdir()
    app_bytes = b"app-binary" * 100
    updater_bytes = b"updater-binary" * 50
    (artifacts / "DirectorLab.exe").write_bytes(app_bytes)
    (artifacts / "DirectorLabUpdater.exe").write_bytes(updater_bytes)

    output = tmp_path / "dist_release"
    result = release.create_release(
        artifacts_dir=artifacts,
        output_dir=output,
        version="1.2.0",
        download_base_url="https://downloads.example.com/director-lab",
        release_notes=["优化连续集工作流", "修复已知问题"],
        private_key_source=str(key_path),
        published_at="2026-12-21T10:00:00Z",
    )
    manifest_path = output / "latest.json"
    sig_path = output / "latest.json.sig"
    assert manifest_path == Path(result["manifest_path"])
    assert sig_path.is_file()
    data = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert data["version"] == "1.2.0"
    assert data["product"] == "director-lab"
    assert data["channel"] == "stable"
    assert data["release_notes"] == ["优化连续集工作流", "修复已知问题"]
    app_asset = data["assets"]["windows-x64"]["app"]
    updater_asset = data["assets"]["windows-x64"]["updater"]
    assert app_asset["download_url"] == "https://downloads.example.com/director-lab/v1.2.0/DirectorLab.exe"
    assert app_asset["size"] == len(app_bytes)
    assert app_asset["sha256"] == downloader.sha256_file(artifacts / "DirectorLab.exe")
    assert updater_asset["sha256"] == downloader.sha256_file(artifacts / "DirectorLabUpdater.exe")
    assert updater_asset["version"] == "1.0.0"
    assert (output / "v1.2.0" / "DirectorLab.exe").read_bytes() == app_bytes
    assert (output / "v1.2.0" / "DirectorLabUpdater.exe").read_bytes() == updater_bytes

    verify_signature(manifest_path.read_bytes(), sig_path.read_bytes(), keys["public_key_base64"])

    checked = verify_script.verify_release_files(
        manifest_path,
        sig_path,
        keys["public_key_base64"],
        "1.1.0",
        "https://downloads.example.com/director-lab/latest.json",
        assets_dir=output / "v1.2.0",
    )
    assert checked["manifest"]["has_update"] is True
    assert len(checked["verified_assets"]) == 2

    # 篡改清单/资产必须失败
    tampered = manifest_path.read_bytes().replace(b"1.2.0", b"1.3.0")
    bad_manifest = tmp_path / "bad.json"
    bad_manifest.write_bytes(tampered)
    with pytest.raises(UpdateError) as e:
        verify_script.verify_release_files(
            bad_manifest, sig_path, keys["public_key_base64"], "1.1.0",
            "https://downloads.example.com/director-lab/latest.json",
        )
    assert e.value.code == "update_signature_invalid"

    (output / "v1.2.0" / "DirectorLab.exe").write_bytes(b"tampered-asset")
    with pytest.raises(UpdateError) as e:
        verify_script.verify_release_files(
            manifest_path, sig_path, keys["public_key_base64"], "1.1.0",
            "https://downloads.example.com/director-lab/latest.json",
            assets_dir=output / "v1.2.0",
        )
    assert e.value.code in ("update_size_mismatch", "update_checksum_mismatch")


def test_configure_update_source_script_writes_only_public_config(tmp_path):
    configure = _load_script("configure_update_source")
    key = Ed25519PrivateKey.generate()
    pub_raw = key.public_key().public_bytes(
        encoding=serialization.Encoding.Raw, format=serialization.PublicFormat.Raw
    )
    pub_b64 = base64.b64encode(pub_raw).decode("ascii")
    target = tmp_path / "release_config.json"
    data = configure.configure(
        "https://downloads.example.com/director-lab/latest.json",
        pub_b64,
        ["cdn.example.com", "CDN2.example.com"],
        "stable",
        target,
    )
    saved = json.loads(target.read_text(encoding="utf-8"))
    assert saved["manifest_url"] == "https://downloads.example.com/director-lab/latest.json"
    assert saved["public_key"] == pub_b64
    assert saved["trusted_hosts"] == ["cdn.example.com", "cdn2.example.com"]
    assert "private" not in json.dumps(saved).lower()
    assert data["channel"] == "stable"

    with pytest.raises(ValueError):
        configure.configure("http://downloads.example.com/latest.json", pub_b64, target=target)
    with pytest.raises(ValueError):
        configure.configure("https://downloads.example.com/latest.json", "-----BEGIN PRIVATE KEY-----", target=target)
    with pytest.raises(ValueError):
        configure.configure("https://downloads.example.com/latest.json", "not-a-key", target=target)


def test_build_release_rejects_non_https_and_missing_artifacts(tmp_path):
    release = _load_script("build_release")
    artifacts = tmp_path / "a"
    artifacts.mkdir()
    (artifacts / "DirectorLab.exe").write_bytes(b"x")
    (artifacts / "DirectorLabUpdater.exe").write_bytes(b"y")
    key = Ed25519PrivateKey.generate()
    pem = key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )
    key_path = tmp_path / "k.pem"
    key_path.write_bytes(pem)
    with pytest.raises(ValueError):
        release.build_manifest(
            version="1.2.0",
            app_path=artifacts / "DirectorLab.exe",
            updater_path=artifacts / "DirectorLabUpdater.exe",
            download_base_url="http://downloads.example.com/x",
            release_notes=[],
        )
    with pytest.raises(ValueError):
        release.build_manifest(
            version="1.2.0",
            app_path=artifacts / "Missing.exe",
            updater_path=artifacts / "DirectorLabUpdater.exe",
            download_base_url="https://downloads.example.com/x",
            release_notes=[],
        )
    # 缺私钥必须失败，绝不生成未签名清单
    with pytest.raises(ValueError):
        release.create_release(
            artifacts_dir=artifacts,
            output_dir=tmp_path / "out",
            version="1.2.0",
            download_base_url="https://downloads.example.com/x",
            release_notes=[],
            private_key_source=None,
        )
