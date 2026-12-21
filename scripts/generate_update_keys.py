#!/usr/bin/env python3
"""生成 Ed25519 更新清单签名密钥对。

私钥只写到仓库外的受控路径（默认 ~/.director-lab-update-signing-key.pem），
用于 CI Secret / 受控发布机；仓库和客户端只保留公钥。
"""
from __future__ import annotations

import argparse
import base64
import os
import sys
from pathlib import Path

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey


def generate_keypair(private_key_path: Path) -> dict:
    private_key_path = Path(private_key_path).expanduser()
    if private_key_path.exists():
        raise FileExistsError(f"私钥文件已存在，拒绝覆盖：{private_key_path}")
    key = Ed25519PrivateKey.generate()
    pem = key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )
    private_key_path.parent.mkdir(parents=True, exist_ok=True)
    private_key_path.write_bytes(pem)
    try:
        os.chmod(private_key_path, 0o600)
    except OSError:
        pass
    public_raw = key.public_key().public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )
    public_b64 = base64.b64encode(public_raw).decode("ascii")
    return {
        "private_key_path": str(private_key_path),
        "public_key_base64": public_b64,
        "public_key_hex": public_raw.hex(),
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="生成 Director-Lab 更新清单 Ed25519 密钥对")
    parser.add_argument(
        "--private-key-out",
        default=str(Path.home() / ".director-lab-update-signing-key.pem"),
        help="私钥输出路径（必须在仓库外，默认用户主目录隐藏文件）",
    )
    args = parser.parse_args(argv)
    try:
        result = generate_keypair(Path(args.private_key_out))
    except FileExistsError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    repo_root = Path(__file__).resolve().parents[1]
    target = Path(result["private_key_path"]).resolve()
    if repo_root in target.parents:
        print("警告：私钥位于仓库目录内，请立即移出并加入忽略列表！", file=sys.stderr)
    print(f"私钥已写入：{result['private_key_path']}（请妥善保管，设为 CI Secret，不要提交）")
    print("客户端公钥（写入 DLAB_UPDATE_PUBLIC_KEY 或 runtime_settings.json 的 update_public_key）：")
    print(result["public_key_base64"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
