"""scripts/publish_update_release.py 测试：发布顺序/校验、失败不污染线上清单、真实 HTTPS 自检。"""
from __future__ import annotations

import base64
import importlib.util
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

REPO = Path(__file__).resolve().parents[2]


def _load_script(name: str):
    path = REPO / "scripts" / f"{name}.py"
    spec = importlib.util.spec_from_file_location(f"dlab_script_pub_{name}", path)
    mod = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(mod)
    return mod


def _make_release(tmp_path: Path, version: str = "1.2.0", base_url: str = "https://127.0.0.1"):
    build_release = _load_script("build_release")
    artifacts = tmp_path / f"artifacts-{version}"
    artifacts.mkdir(parents=True, exist_ok=True)
    (artifacts / "DirectorLab.exe").write_bytes(b"exe-" + version.encode() * 10)
    (artifacts / "DirectorLabUpdater.exe").write_bytes(b"upd-" + version.encode() * 5)
    key = Ed25519PrivateKey.generate()
    priv_file = tmp_path / f"key-{version}.pem"
    priv_file.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
        )
    )
    pub_b64 = base64.b64encode(
        key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    ).decode("ascii")
    out = tmp_path / f"release-{version}"
    build_release.create_release(
        artifacts_dir=artifacts,
        output_dir=out,
        version=version,
        download_base_url=base_url,
        release_notes=["测试发布"],
        private_key_source=str(priv_file),
    )
    return out, pub_b64


def test_publish_release_copies_and_validates(tmp_path):
    publish = _load_script("publish_update_release")
    release_dir, _ = _make_release(tmp_path, "1.2.0")
    target = tmp_path / "published" / "v1.0.0"
    target.mkdir(parents=True)  # 已有旧版本目录

    result = publish.publish_release(release_dir, target)
    assert result["version"] == "1.2.0"
    assert (target / "latest.json").read_bytes() == (release_dir / "latest.json").read_bytes()
    assert (target / "latest.json.sig").read_bytes() == (release_dir / "latest.json.sig").read_bytes()
    for name in ("DirectorLab.exe", "DirectorLabUpdater.exe"):
        assert (target / "v1.2.0" / name).read_bytes() == (release_dir / "v1.2.0" / name).read_bytes()
    info = publish.load_release(target)
    assert info["version"] == "1.2.0"
    assert len(info["assets"]) == 2
    # 发布的文件必须对静态服务器（不同用户，如 nginx www-data）可读：mkstemp 默认 0600 会导致 403
    import stat as _stat

    for pth in [target / "latest.json", target / "latest.json.sig", *[Path(a) for a in result["assets"]]]:
        assert _stat.S_IMODE(pth.stat().st_mode) & 0o044 == 0o044, pth


def test_publish_failure_leaves_online_manifest_untouched(tmp_path):
    publish = _load_script("publish_update_release")
    rel_120, _ = _make_release(tmp_path, "1.2.0")
    target = tmp_path / "published"
    publish.publish_release(rel_120, target)
    before = (target / "latest.json").read_bytes()

    rel_121, _ = _make_release(tmp_path, "1.2.1")
    # 资产被篡改（与清单摘要不符）→ 必须在动 latest.json 之前失败
    exe = rel_121 / "v1.2.1" / "DirectorLab.exe"
    exe.write_bytes(exe.read_bytes() + b"x")
    with pytest.raises(publish.PublishError):
        publish.publish_release(rel_121, target)
    assert (target / "latest.json").read_bytes() == before
    assert not (target / "v1.2.1").exists()

    # 清单缺失也拒绝
    empty = tmp_path / "empty-release"
    empty.mkdir()
    with pytest.raises(publish.PublishError):
        publish.publish_release(empty, target)


def test_verify_remote_over_real_tls_with_pinned_ca(tmp_path):
    from tests.test_update_tls_ip import _TLSFixture, _load_script as _load_tls_script

    publish = _load_script("publish_update_release")
    gen = _load_tls_script("generate_update_tls")
    cert_dir = tmp_path / "tls"
    tls = gen.generate_bundle(cert_dir, host="127.0.0.1")
    other_ca = gen.generate_bundle(tmp_path / "tls-other", host="127.0.0.1")["ca_pem"]

    rel, pub_b64 = _make_release(tmp_path, "1.2.0", base_url="https://127.0.0.1")
    target = tmp_path / "published"
    publish.publish_release(rel, target)

    routes: dict[str, bytes] = {}
    for p in target.rglob("*"):
        if p.is_file():
            routes["/director-lab/" + p.relative_to(target).as_posix()] = p.read_bytes()
    with _TLSFixture(routes, cert_dir) as fixture:
        manifest_url = f"https://127.0.0.1:{fixture.port}/director-lab/latest.json"
        res = publish.verify_remote(manifest_url, pub_b64, target, tls["ca_pem"])
        assert res["version"] == "1.2.0"
        assert len(res["verified"]) == 2

        with pytest.raises(publish.PublishError):
            publish.verify_remote(manifest_url, pub_b64, target, other_ca)
        # 公钥不匹配 → 验签失败
        wrong_pub = base64.b64encode(b"0" * 32).decode("ascii")
        with pytest.raises(publish.PublishError):
            publish.verify_remote(manifest_url, wrong_pub, target, tls["ca_pem"])
