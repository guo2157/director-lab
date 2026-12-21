#!/usr/bin/env python3
"""生成「IP 直连 HTTPS」用的本地 CA 与服务器证书（无需域名 / 无需备案）。

背景：客户端在线更新只允许 HTTPS。没有域名（或域名无法备案）时，可以直接用
``https://<服务器IP>/...``，但证书必须带 ``IP`` 类型的 SAN。公共 CA 一般不签 IP
证书，因此这里的做法是：

  1. 生成一个本地 CA（``ca.crt`` / ``ca.key``），自签、长期有效；
  2. 用该 CA 签一张服务器证书（``server.crt`` / ``server.key``），SAN 写
     ``IP:服务器地址``；
  3. 把 ``ca.crt`` 通过 ``scripts/configure_update_source.py --ca-certificate-file``
     写入随 EXE 打包的 ``backend/app/services/update/release_config.json``——客户端
     只内置这张**公开**的 CA 证书；``ca.key`` 留在发布机，绝不入库、绝不打包。

产物（默认 ``certs/update-tls/``，已在 .gitignore 中忽略）：
    ca.key / ca.crt      本地 CA 私钥与证书
    server.key           服务器私钥（给 nginx ssl_certificate_key）
    server.crt           服务器证书（叶子）
    fullchain.crt        server.crt + ca.crt（给 nginx ssl_certificate）

用法：
    python scripts/generate_update_tls.py --host 212.64.16.68
    python scripts/generate_update_tls.py --host 212.64.16.68 --renew-leaf   # 沿用已有 CA 只换叶子
    python scripts/generate_update_tls.py --host 212.64.16.68 --new-ca --force
"""
from __future__ import annotations

import argparse
import datetime as _dt
import ipaddress
import os
import sys
from pathlib import Path

try:
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID
except Exception as exc:  # noqa: BLE001
    print("需要 cryptography（backend/.venv 已安装）：%s" % exc, file=sys.stderr)
    raise SystemExit(2)

CA_COMMON_NAME = "DirectorLab Update Local CA"
DEFAULT_OUT_DIR = Path(__file__).resolve().parents[1] / "certs" / "update-tls"


def _now() -> _dt.datetime:
    return _dt.datetime.now(_dt.timezone.utc)


def _write_private(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def _write_public(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


def _new_key():
    return ec.generate_private_key(ec.SECP256R1())


def _key_pem(key) -> bytes:
    return key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )


def _cert_pem(cert) -> bytes:
    return cert.public_bytes(serialization.Encoding.PEM)


def create_ca(ca_years: int = 10):
    key = _new_key()
    now = _now()
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, CA_COMMON_NAME)])
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - _dt.timedelta(days=1))
        .not_valid_after(now + _dt.timedelta(days=int(ca_years * 365)))
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .add_extension(
            x509.KeyUsage(
                digital_signature=True,
                content_commitment=False,
                key_encipherment=False,
                data_encipherment=False,
                key_agreement=False,
                key_cert_sign=True,
                crl_sign=True,
                encipher_only=False,
                decipher_only=False,
            ),
            critical=True,
        )
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
        .sign(key, hashes.SHA256())
    )
    return key, cert


def create_leaf(ca_key, ca_cert, host: str, leaf_years: float = 2):
    key = _new_key()
    now = _now()
    try:
        san_entry: x509.GeneralName = x509.IPAddress(ipaddress.ip_address(host))
    except ValueError:
        san_entry = x509.DNSName(host)
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, host)])
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(ca_cert.subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - _dt.timedelta(days=1))
        .not_valid_after(now + _dt.timedelta(days=int(leaf_years * 365)))
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(
            x509.KeyUsage(
                digital_signature=True,
                content_commitment=False,
                key_encipherment=True,
                data_encipherment=False,
                key_agreement=False,
                key_cert_sign=False,
                crl_sign=False,
                encipher_only=False,
                decipher_only=False,
            ),
            critical=True,
        )
        .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
        .add_extension(x509.SubjectAlternativeName([san_entry]), critical=False)
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
        .add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()), critical=False
        )
        .sign(ca_key, hashes.SHA256())
    )
    return key, cert


def _load_ca(ca_key_path: Path, ca_cert_path: Path):
    key = serialization.load_pem_private_key(ca_key_path.read_bytes(), password=None)
    cert = x509.load_pem_x509_certificate(ca_cert_path.read_bytes())
    if key.public_key().public_numbers() != cert.public_key().public_numbers():
        raise ValueError("ca.key 与 ca.crt 不匹配")
    return key, cert


def generate_bundle(
    out_dir: Path | str = DEFAULT_OUT_DIR,
    *,
    host: str,
    ca_years: int = 10,
    leaf_years: float = 2,
    new_ca: bool = False,
    force: bool = False,
) -> dict:
    """生成（或沿用）CA 并签发带 IP/DNS SAN 的服务器证书，返回文件路径字典。"""
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    ca_key_path = out / "ca.key"
    ca_cert_path = out / "ca.crt"
    server_key_path = out / "server.key"
    server_cert_path = out / "server.crt"
    fullchain_path = out / "fullchain.crt"

    have_ca = ca_key_path.is_file() and ca_cert_path.is_file()
    if new_ca:
        if have_ca and not force:
            raise FileExistsError(f"{out} 已存在 CA，如需重建请加 --force")
        ca_key, ca_cert = create_ca(ca_years)
        _write_private(ca_key_path, _key_pem(ca_key))
        _write_public(ca_cert_path, _cert_pem(ca_cert))
    elif have_ca:
        ca_key, ca_cert = _load_ca(ca_key_path, ca_cert_path)
    else:
        if (server_key_path.exists() or server_cert_path.exists()) and not force:
            raise FileExistsError(f"{out} 已存在证书但缺少 ca.crt/ca.key，请加 --force 重建")
        ca_key, ca_cert = create_ca(ca_years)
        _write_private(ca_key_path, _key_pem(ca_key))
        _write_public(ca_cert_path, _cert_pem(ca_cert))

    leaf_key, leaf_cert = create_leaf(ca_key, ca_cert, host, leaf_years)
    _write_private(server_key_path, _key_pem(leaf_key))
    leaf_pem = _cert_pem(leaf_cert)
    ca_pem = _cert_pem(ca_cert)
    _write_public(server_cert_path, leaf_pem)
    _write_public(fullchain_path, leaf_pem + ca_pem)
    return {
        "dir": str(out),
        "host": host,
        "ca_key": str(ca_key_path),
        "ca_cert": str(ca_cert_path),
        "server_key": str(server_key_path),
        "server_cert": str(server_cert_path),
        "fullchain": str(fullchain_path),
        "ca_pem": ca_pem.decode("utf-8"),
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="生成 IP 直连 HTTPS 用的自签 CA 与服务器证书")
    parser.add_argument("--host", required=True, help="服务器 IP（如 212.64.16.68）或域名")
    parser.add_argument("--out-dir", default=str(DEFAULT_OUT_DIR))
    parser.add_argument("--ca-years", type=int, default=10, help="CA 有效期（年）；客户端内置它，建议长期")
    parser.add_argument("--leaf-years", type=float, default=2, help="服务器证书有效期（年）")
    parser.add_argument("--new-ca", action="store_true", help="重建 CA（客户端需重新内置 ca.crt）")
    parser.add_argument("--force", action="store_true")
    parser.add_argument("--renew-leaf", action="store_true", help="沿用已有 CA 只重签服务器证书（默认行为）")
    args = parser.parse_args(argv)
    try:
        result = generate_bundle(
            args.out_dir,
            host=args.host,
            ca_years=args.ca_years,
            leaf_years=args.leaf_years,
            new_ca=args.new_ca,
            force=args.force,
        )
    except Exception as exc:  # noqa: BLE001
        print(f"生成失败：{exc}", file=sys.stderr)
        return 1
    print(f"已生成：{result['dir']}")
    print(f"  CA 证书（公开，写入随包配置）: {result['ca_cert']}")
    print(f"  CA 私钥（仅留在发布机，切勿入库/打包）: {result['ca_key']}")
    print(f"  服务器私钥: {result['server_key']}")
    print(f"  服务器证书链（nginx ssl_certificate）: {result['fullchain']}")
    print("")
    print("下一步：")
    print("  python scripts/configure_update_source.py \\")
    print("    --manifest-url https://%s/director-lab/latest.json \\" % args.host)
    print("    --public-key <Ed25519 公钥> \\")
    print("    --ca-certificate-file %s" % result["ca_cert"])
    print("  nginx: ssl_certificate %s; ssl_certificate_key %s;" % (result["fullchain"], result["server_key"]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
