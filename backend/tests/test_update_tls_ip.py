"""IP 直连 HTTPS（无域名 / 无备案）在线更新测试。

覆盖：
- 自签本地 CA + 带 IP SAN 的服务器证书生成（scripts/generate_update_tls.py）
- 客户端只信任随包 CA（证书钉扎）时的真实 TLS 清单校验与流式下载；无 CA / 错误 CA 必须失败
- configure_update_source.py 写入 ca_certificate；release_config 读取随包 CA；manager 传递 CA
"""
from __future__ import annotations

import base64
import hashlib
import json
import ssl
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.x509.oid import ExtensionOID

from app.services.update import downloader, release_config
from app.services.update.errors import UpdateError

REPO = Path(__file__).resolve().parents[2]


def _load_script(name: str):
    import importlib.util

    path = REPO / "scripts" / f"{name}.py"
    spec = importlib.util.spec_from_file_location(f"dlab_script_{name}", path)
    mod = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(mod)
    return mod


def _manifest_bytes(version: str, app_bytes: bytes, updater_bytes: bytes, base_url: str) -> bytes:
    data = {
        "schema_version": 1,
        "product": "director-lab",
        "channel": "stable",
        "version": version,
        "published_at": "2026-12-21T10:00:00Z",
        "min_updater_version": "1.0.0",
        "force_update": False,
        "release_notes": ["IP 直连 HTTPS 测试"],
        "assets": {
            "windows-x64": {
                "app": {
                    "file_name": "DirectorLab.exe",
                    "download_url": f"{base_url}/v{version}/DirectorLab.exe",
                    "size": len(app_bytes),
                    "sha256": hashlib.sha256(app_bytes).hexdigest(),
                },
                "updater": {
                    "file_name": "DirectorLabUpdater.exe",
                    "version": "1.0.0",
                    "download_url": f"{base_url}/v{version}/DirectorLabUpdater.exe",
                    "size": len(updater_bytes),
                    "sha256": hashlib.sha256(updater_bytes).hexdigest(),
                },
            }
        },
    }
    return json.dumps(data, ensure_ascii=False, indent=2).encode("utf-8")


class _TLSFixture:
    def __init__(self, routes: dict[str, bytes], cert_dir: Path):
        self.routes = routes
        self.cert_dir = cert_dir
        handler = type("Handler", (_Handler,), {"routes": routes})
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(str(cert_dir / "fullchain.crt"), str(cert_dir / "server.key"))
        self.server.socket = ctx.wrap_socket(self.server.socket, server_side=True)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)


class _Handler(BaseHTTPRequestHandler):
    routes: dict[str, bytes] = {}

    def do_GET(self):  # noqa: N802
        data = type(self).routes.get(self.path)
        if data is None:
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        self.send_response(200)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Content-Type", "application/octet-stream")
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args):  # noqa: D401
        return


def test_generate_tls_bundle_ca_and_ip_san(tmp_path):
    gen = _load_script("generate_update_tls")
    res = gen.generate_bundle(tmp_path / "tls", host="212.64.16.68")
    ca = x509.load_pem_x509_certificate(Path(res["ca_cert"]).read_bytes())
    leaf = x509.load_pem_x509_certificate(Path(res["server_cert"]).read_bytes())

    ca_bc = ca.extensions.get_extension_for_oid(ExtensionOID.BASIC_CONSTRAINTS).value
    leaf_bc = leaf.extensions.get_extension_for_oid(ExtensionOID.BASIC_CONSTRAINTS).value
    assert ca_bc.ca is True
    assert leaf_bc.ca is False
    assert leaf.issuer == ca.subject
    san = leaf.extensions.get_extension_for_oid(ExtensionOID.SUBJECT_ALTERNATIVE_NAME).value
    assert "212.64.16.68" in [str(v.value) for v in san]
    # 叶子由 CA 签发（签名链可验证）
    leaf.verify_directly_issued_by(ca)
    # 默认沿用已有 CA 只换叶子；重建 CA 必须显式 --new-ca --force
    res2 = gen.generate_bundle(tmp_path / "tls", host="212.64.16.68")
    leaf2 = x509.load_pem_x509_certificate(Path(res2["server_cert"]).read_bytes())
    assert leaf2.issuer == ca.subject and leaf2.serial_number != leaf.serial_number
    assert Path(res2["ca_cert"]).read_bytes() == Path(res["ca_cert"]).read_bytes()
    with pytest.raises(FileExistsError):
        gen.generate_bundle(tmp_path / "tls", host="212.64.16.68", new_ca=True)
    old_ca_bytes = Path(res["ca_cert"]).read_bytes()
    res3 = gen.generate_bundle(tmp_path / "tls", host="212.64.16.68", new_ca=True, force=True)
    assert Path(res3["ca_cert"]).read_bytes() != old_ca_bytes
    ca3 = x509.load_pem_x509_certificate(Path(res3["ca_cert"]).read_bytes())
    assert ca3.serial_number != ca.serial_number
    # 公钥里不应包含任何私钥标记
    assert "PRIVATE KEY" not in res["ca_pem"]


def test_https_ip_manifest_and_download_with_pinned_ca(tmp_path):
    gen = _load_script("generate_update_tls")
    cert_dir = tmp_path / "tls"
    res = gen.generate_bundle(cert_dir, host="127.0.0.1")
    ca_pem = res["ca_pem"]
    other_ca_pem = gen.generate_bundle(tmp_path / "tls-other", host="127.0.0.1")["ca_pem"]

    app_bytes = b"directorlab-exe-bytes-" * 40
    updater_bytes = b"directorlab-updater-bytes-" * 10
    key = Ed25519PrivateKey.generate()
    pub_b64 = base64.b64encode(
        key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    ).decode("ascii")

    routes: dict[str, bytes] = {}
    with _TLSFixture(routes, cert_dir) as fixture:
        base = f"https://127.0.0.1:{fixture.port}"
        base_url = f"{base}/director-lab"
        manifest_url = f"{base}/director-lab/latest.json"
        raw_manifest = _manifest_bytes("1.2.0", app_bytes, updater_bytes, base)
        sig_b64 = base64.b64encode(key.sign(raw_manifest)).decode("ascii") + "\n"
        routes["/director-lab/latest.json"] = raw_manifest
        routes["/director-lab/latest.json.sig"] = sig_b64.encode("ascii")
        routes["/v1.2.0/DirectorLab.exe"] = app_bytes
        routes["/v1.2.0/DirectorLabUpdater.exe"] = updater_bytes
        assert base_url  # 便于阅读：清单里的下载地址前缀

        manifest = downloader.fetch_and_verify_manifest(
            manifest_url,
            pub_b64,
            current_version="1.0.0",
            updater_version="1.0.0",
            timeout=5.0,
            max_asset_size=10 * 1024 * 1024,
            ca_certificate=ca_pem,
        )
        assert manifest["has_update"] is True
        assert manifest["version"] == "1.2.0"

        # 不配置随包 CA（系统 CA 不信任自签证书）→ 必须失败，不能静默放行
        with pytest.raises(UpdateError) as ei:
            downloader.fetch_and_verify_manifest(
                manifest_url, pub_b64, current_version="1.0.0", updater_version="1.0.0", timeout=5.0
            )
        assert ei.value.code in ("update_network_error", "update_network_timeout", "update_download_failed")

        # 信任了另一张 CA → 同样失败（证书钉扎生效，不是关闭校验）
        with pytest.raises(UpdateError):
            downloader.fetch_and_verify_manifest(
                manifest_url,
                pub_b64,
                current_version="1.0.0",
                updater_version="1.0.0",
                timeout=5.0,
                ca_certificate=other_ca_pem,
            )

        # 流式下载 + SHA-256 校验（只信任随包 CA）
        dest = tmp_path / "downloads" / "DirectorLab.exe"
        progress: list[int] = []
        got = downloader.download_file(
            manifest["assets"]["windows-x64"]["app"]["download_url"],
            dest,
            expected_size=len(app_bytes),
            expected_sha256=hashlib.sha256(app_bytes).hexdigest(),
            timeout=5.0,
            allowed_hosts={"127.0.0.1"},
            progress_cb=progress.append,
            ca_certificate=ca_pem,
        )
        assert got == dest and dest.read_bytes() == app_bytes
        assert progress and progress[-1] == len(app_bytes)
        assert not dest.with_name(dest.name + ".part").exists()

        # 下载同样不能绕过证书校验
        with pytest.raises(UpdateError):
            downloader.download_file(
                manifest["assets"]["windows-x64"]["app"]["download_url"],
                tmp_path / "downloads" / "bad.exe",
                expected_size=len(app_bytes),
                expected_sha256=hashlib.sha256(app_bytes).hexdigest(),
                timeout=5.0,
                allowed_hosts={"127.0.0.1"},
                ca_certificate=other_ca_pem,
            )
        assert not (tmp_path / "downloads" / "bad.exe").exists()
        assert not (tmp_path / "downloads" / "bad.exe.part").exists()


def test_build_ssl_context_rejects_invalid_pem():
    assert downloader.build_ssl_context("") is None
    assert downloader.build_ssl_context(None) is None
    with pytest.raises(UpdateError) as ei:
        downloader.build_ssl_context("not a pem")
    assert ei.value.code == "update_ca_certificate_invalid"
    with pytest.raises(UpdateError) as ei:
        downloader.build_ssl_context("-----BEGIN CERTIFICATE-----\nAAAA\n-----END CERTIFICATE-----\n")
    assert ei.value.code == "update_ca_certificate_invalid"


def test_configure_update_source_with_ca_certificate(tmp_path):
    configure = _load_script("configure_update_source")
    gen = _load_script("generate_update_tls")
    res = gen.generate_bundle(tmp_path / "tls", host="212.64.16.68")
    ca_text = Path(res["ca_cert"]).read_text(encoding="utf-8")
    key = Ed25519PrivateKey.generate()
    pub_b64 = base64.b64encode(
        key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    ).decode("ascii")
    target = tmp_path / "release_config.json"
    configure.configure(
        "https://212.64.16.68/director-lab/latest.json",
        pub_b64,
        [],
        "stable",
        target,
        ca_certificate=ca_text,
    )
    saved = json.loads(target.read_text(encoding="utf-8"))
    assert saved["ca_certificate"].startswith("-----BEGIN CERTIFICATE-----")
    assert "PRIVATE" not in json.dumps(saved)

    # 传入私钥必须被拒绝
    with pytest.raises(ValueError):
        configure.configure(
            "https://212.64.16.68/director-lab/latest.json",
            pub_b64,
            [],
            "stable",
            target,
            ca_certificate=Path(res["ca_key"]).read_text(encoding="utf-8"),
        )
    # 传非证书内容必须被拒绝
    with pytest.raises(ValueError):
        configure.configure(
            "https://212.64.16.68/director-lab/latest.json",
            pub_b64,
            [],
            "stable",
            target,
            ca_certificate="hello",
        )


def test_resolve_update_config_reads_bundled_ca(tmp_path, monkeypatch):
    from app.core.config import Settings

    ca_pem = "-----BEGIN CERTIFICATE-----\nMIIB\n-----END CERTIFICATE-----\n"
    monkeypatch.setattr(
        release_config,
        "load_bundled_release_config",
        lambda: {
            "channel": "stable",
            "manifest_url": "https://212.64.16.68/director-lab/latest.json",
            "public_key": "BASE64PUB",
            "trusted_hosts": [],
            "ca_certificate": ca_pem,
        },
    )
    settings = Settings(update_manifest_url="", update_public_key="", update_ca_certificate="")
    cfg = release_config.resolve_update_config(settings)
    assert cfg.manifest_url == "https://212.64.16.68/director-lab/latest.json"
    assert cfg.ca_certificate == ca_pem.strip()
    assert cfg.custom_ca_configured is True

    override = Settings(update_ca_certificate="-----BEGIN CERTIFICATE-----\nOTHER\n")
    cfg2 = release_config.resolve_update_config(override)
    assert "OTHER" in cfg2.ca_certificate


def test_manager_passes_ca_certificate_to_check_and_download(tmp_path, monkeypatch):
    import copy

    from tests.test_update_manager import Env

    env = Env(tmp_path, monkeypatch)
    ca_pem = "-----BEGIN CERTIFICATE-----\nFAKE-CA-PEM\n-----END CERTIFICATE-----\n"
    env.settings.update_ca_certificate = ca_pem

    seen: dict = {}

    def capture_fetch(*a, **k):
        seen["fetch_ca"] = k.get("ca_certificate")
        return copy.deepcopy(env.manifest)

    env.monkeypatch.setattr(downloader, "fetch_and_verify_manifest", capture_fetch)
    env.manager.check()
    assert seen["fetch_ca"] == ca_pem.strip()
    assert env.manager.status()["state"] == "available"

    real_download = env.fake_download

    def capture_download(url, dest, *, ca_certificate=None, **k):
        seen["download_ca"] = ca_certificate
        return real_download(url, dest, **k)

    env.monkeypatch.setattr(downloader, "download_file", capture_download)
    env.manager.start_download()
    env.wait_state("ready_to_install")
    assert seen["download_ca"] == ca_pem.strip()


def test_make_http_client_ignores_env_proxy(monkeypatch):
    """进程设置了 socks5 ALL_PROXY（且未装 socksio）时，更新客户端仍可创建（trust_env=False）。"""
    monkeypatch.setenv("ALL_PROXY", "socks5://127.0.0.1:7890")
    monkeypatch.setenv("all_proxy", "socks5://127.0.0.1:7890")
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:7890")
    monkeypatch.setenv("https_proxy", "http://127.0.0.1:7890")
    client = downloader.make_http_client(1.0, None)
    try:
        assert client is not None
    finally:
        client.close()


def test_repo_bundled_update_source_is_valid_public_deployment():
    """仓库随包 release_config.json 必须是可直接工作的公开部署配置（Windows EXE 开箱即可检查更新）。"""
    from app.core.config import Settings
    from app.services.update import release_config

    raw = release_config.load_bundled_release_config()
    assert raw["channel"] == "stable"
    url = raw["manifest_url"]
    assert url.startswith("https://")
    host = url.split("://", 1)[1].split("/", 1)[0]
    assert "@" not in host, "清单地址不允许内嵌凭据"
    pub = base64.b64decode(raw["public_key"])
    assert len(pub) == 32, "Ed25519 公钥应为 32 字节"
    # 自签 CA 必须能解析（客户端只信任这张 CA）
    ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT).load_verify_locations(cadata=raw["ca_certificate"])

    cfg = release_config.resolve_update_config(Settings(
        update_manifest_url="", update_public_key="", update_ca_certificate="", update_trusted_hosts=""))
    assert cfg.configured is True
    assert cfg.source_configured and cfg.signature_configured and cfg.custom_ca_configured
    assert cfg.manifest_url == url
    assert host in cfg.trusted_hosts
