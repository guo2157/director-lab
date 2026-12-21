#!/usr/bin/env python3
"""发布后校验：验证 latest.json 签名、字段与（可选）本地资产摘要。"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

_REPO = Path(__file__).resolve().parents[1]
_BACKEND = _REPO / "backend"
if str(_BACKEND) not in sys.path:
    sys.path.insert(0, str(_BACKEND))

from app.services.update import downloader  # noqa: E402
from app.services.update.errors import UpdateError  # noqa: E402
from app.services.update.signature import verify_signature  # noqa: E402


def verify_release_files(manifest_path: Path, signature_path: Path, public_key: str,
                         current_version: str, manifest_url: str,
                         trusted_hosts: tuple[str, ...] = (),
                         assets_dir: Path | None = None) -> dict:
    from app.services.update.manifest import PLATFORM, validate_manifest

    raw = Path(manifest_path).read_bytes()
    verify_signature(raw, Path(signature_path).read_bytes(), public_key)
    import json

    data = json.loads(raw.decode("utf-8"))
    manifest = validate_manifest(
        data,
        current_version=current_version,
        manifest_url=manifest_url,
        trusted_hosts=trusted_hosts,
    )
    checked = []
    if assets_dir is not None:
        assets_dir = Path(assets_dir)
        platform_assets = manifest["assets"][PLATFORM]
        for name, filename in (("app", "DirectorLab.exe"), ("updater", "DirectorLabUpdater.exe")):
            asset = platform_assets.get(name)
            if not asset:
                continue
            path = assets_dir / filename
            downloader.verify_file(path, expected_size=asset["size"], expected_sha256=asset["sha256"])
            checked.append(str(path))
    return {"manifest": manifest, "verified_assets": checked}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="校验 Director-Lab 更新清单与发布资产")
    parser.add_argument("--manifest-file", required=True)
    parser.add_argument("--signature-file", required=True)
    parser.add_argument("--public-key", default=None, help="Ed25519 公钥（base64/hex/PEM）；默认读 DLAB_UPDATE_PUBLIC_KEY")
    parser.add_argument("--current-version", default=None, help="用于比较的当前版本；默认读 VERSION")
    parser.add_argument("--manifest-url", required=True, help="清单将部署到的 HTTPS URL（用于域名白名单校验）")
    parser.add_argument("--trusted-hosts", default="")
    parser.add_argument("--assets-dir", default=None, help="可选：同时校验本地资产大小与 SHA-256")
    args = parser.parse_args(argv)
    public_key = args.public_key
    if not public_key:
        import os

        public_key = os.environ.get("DLAB_UPDATE_PUBLIC_KEY", "")
    current = args.current_version
    if not current:
        current = (_REPO / "VERSION").read_text(encoding="utf-8").strip()
    try:
        result = verify_release_files(
            Path(args.manifest_file),
            Path(args.signature_file),
            public_key,
            current,
            args.manifest_url,
            tuple(h.strip().lower() for h in args.trusted_hosts.split(",") if h.strip()),
            Path(args.assets_dir) if args.assets_dir else None,
        )
    except UpdateError as exc:
        print(f"校验失败：{exc.code} - {exc.message}", file=sys.stderr)
        return 1
    manifest = result["manifest"]
    print(f"签名与清单校验通过：version={manifest['version']} has_update={manifest['has_update']}")
    if manifest.get("release_notes"):
        for note in manifest["release_notes"]:
            print(f"  - {note}")
    for path in result["verified_assets"]:
        print(f"资产校验通过：{path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
