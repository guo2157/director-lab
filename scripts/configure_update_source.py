#!/usr/bin/env python3
"""把公开更新源与 Ed25519 公钥写入随 EXE 打包的 release_config.json。

只允许写入公开信息：manifest_url 必须是 HTTPS；公钥为 Ed25519 公钥；禁止任何
私钥/PAT/长期令牌字段。环境变量 DLAB_UPDATE_PUBLIC_KEY 可提供公钥。
"""
from __future__ import annotations

import argparse
import base64
import json
import re
import sys
from pathlib import Path

TARGET = Path(__file__).resolve().parents[1] / "backend" / "app" / "services" / "update" / "release_config.json"
HEX_RE = re.compile(r"^[0-9a-fA-F]+$")


def _validate_ca_certificate(value: str) -> str:
    """校验并规范化更新源自定义 CA 证书（PEM）。只允许证书，不允许任何私钥。"""
    import ssl

    text = (value or "").strip()
    if not text:
        return ""
    if "PRIVATE" in text.upper():
        raise ValueError("禁止写入私钥：--ca-certificate-file 只能是 CA 证书（公开信息）")
    if "BEGIN CERTIFICATE" not in text:
        raise ValueError("CA 证书必须是 PEM 格式（-----BEGIN CERTIFICATE-----）")
    try:
        ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT).load_verify_locations(cadata=text + "\n")
    except (ssl.SSLError, ValueError) as exc:
        raise ValueError(f"CA 证书无法解析：{exc}") from exc
    return text + ("" if text.endswith("\n") else "\n")


def _validate_public_key(value: str) -> str:
    text = value.strip()
    if not text:
        raise ValueError("public key 不能为空（未配置签名公钥的客户端无法验证更新清单）")
    if "PRIVATE" in text.upper() or "BEGIN PRIVATE KEY" in text.upper():
        raise ValueError("禁止写入私钥，只能配置 Ed25519 公钥")
    if "BEGIN PUBLIC KEY" in text:
        return text
    raw = None
    try:
        raw = base64.b64decode("".join(text.split()), validate=True)
    except Exception:  # noqa: BLE001
        pass
    if raw is not None and len(raw) == 32:
        return base64.b64encode(raw).decode("ascii")
    if HEX_RE.match(text) and len(text) == 64:
        return base64.b64encode(bytes.fromhex(text)).decode("ascii")
    raise ValueError("公钥必须是 Ed25519 公钥：base64/hex 32 字节或 PEM")


def configure(manifest_url: str, public_key: str, trusted_hosts: list[str] | None = None,
              channel: str = "stable", target: Path = TARGET,
              ca_certificate: str = "") -> dict:
    manifest_url = manifest_url.strip()
    if not manifest_url.startswith("https://"):
        raise ValueError("manifest_url 必须使用 HTTPS")
    if "@" in manifest_url.split("://", 1)[1].split("/", 1)[0]:
        raise ValueError("manifest_url 不允许携带凭据")
    if channel != "stable":
        raise ValueError("第一期只支持 stable 渠道")
    hosts = [h.strip().lower() for h in (trusted_hosts or []) if h.strip()]
    ca_pem = _validate_ca_certificate(ca_certificate)
    data = {
        "channel": channel,
        "manifest_url": manifest_url,
        "public_key": _validate_public_key(public_key),
        "trusted_hosts": hosts,
    }
    if ca_pem:
        data["ca_certificate"] = ca_pem
    target = Path(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return data


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="配置 Director-Lab 随包更新源（仅公开信息）")
    parser.add_argument("--manifest-url", required=True)
    parser.add_argument("--public-key", default=None, help="Ed25519 公钥 base64/hex/PEM；默认读 DLAB_UPDATE_PUBLIC_KEY")
    parser.add_argument("--trusted-hosts", default="", help="额外可信下载域名，逗号分隔")
    parser.add_argument(
        "--ca-certificate-file",
        default="",
        help="IP 直连 HTTPS（自签证书）时写入随包的 CA 证书 PEM 文件（公开信息，禁止私钥）",
    )
    parser.add_argument("--channel", default="stable")
    parser.add_argument("--target", default=str(TARGET))
    args = parser.parse_args(argv)
    public_key = args.public_key
    if not public_key:
        import os

        public_key = os.environ.get("DLAB_UPDATE_PUBLIC_KEY", "")
    hosts = [h for h in args.trusted_hosts.split(",") if h.strip()]
    ca_certificate = ""
    if args.ca_certificate_file:
        try:
            ca_certificate = Path(args.ca_certificate_file).read_text(encoding="utf-8")
        except OSError as exc:
            print(f"配置失败：无法读取 CA 证书 {args.ca_certificate_file}：{exc}", file=sys.stderr)
            return 1
    try:
        data = configure(args.manifest_url, public_key, hosts, args.channel, Path(args.target),
                         ca_certificate=ca_certificate)
    except ValueError as exc:
        print(f"配置失败：{exc}", file=sys.stderr)
        return 1
    print(f"已写入 {args.target}")
    shown = {**data, "public_key": data["public_key"][:16] + "…"}
    if shown.get("ca_certificate"):
        shown["ca_certificate"] = shown["ca_certificate"][:60] + "…(PEM)"
    print(json.dumps(shown, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
