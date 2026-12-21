#!/usr/bin/env python3
"""把发布产物（dist_release）发布到更新源目录，并在需要时做一次真实 HTTPS 自检。

约定（与 docs/ONLINE_UPDATE.md §6 一致）：
    <release-dir>/latest.json
    <release-dir>/latest.json.sig
    <release-dir>/v<version>/DirectorLab.exe
    <release-dir>/v<version>/DirectorLabUpdater.exe

发布顺序：先落 v<version>/ 资产并逐个核对大小/SHA-256，最后才原子替换
latest.json.sig 与 latest.json——客户端任何时刻读到的清单都指向已经就位的资产。

用法：
    python scripts/publish_update_release.py \
      --release-dir dist_release \
      --target-dir /home/ubuntu/director-lab-releases \
      --manifest-url https://212.64.16.68/director-lab/latest.json \
      --public-key <Ed25519 公钥> \
      --ca-certificate-file certs/update-tls/ca.crt
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

_REPO = Path(__file__).resolve().parents[1]
_BACKEND = _REPO / "backend"
if str(_BACKEND) not in sys.path:
    sys.path.insert(0, str(_BACKEND))

PLATFORM = "windows-x64"


class PublishError(Exception):
    pass


def _sha256_file(path: Path) -> str:
    import hashlib

    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _atomic_copy(src: Path, dest: Path) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(dest.parent), prefix=dest.name + ".", suffix=".tmp")
    os.close(fd)
    tmp_path = Path(tmp)
    try:
        shutil.copyfile(src, tmp_path)
        # mkstemp 建出来是 0600：nginx 等静态服务器（www-data）读不到会 403，这里显式放开只读
        os.chmod(tmp_path, 0o644)
        os.replace(tmp_path, dest)
    except BaseException:
        try:
            if tmp_path.exists():
                tmp_path.unlink()
        except OSError:
            pass
        raise


def load_release(release_dir: Path | str) -> dict:
    """读取并校验发布目录（清单存在、字段完整、v<version>/ 资产齐全且摘要一致）。"""
    release_dir = Path(release_dir)
    manifest_path = release_dir / "latest.json"
    sig_path = release_dir / "latest.json.sig"
    if not manifest_path.is_file() or not sig_path.is_file():
        raise PublishError(f"发布目录缺少 latest.json 或 latest.json.sig：{release_dir}")
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except ValueError as exc:
        raise PublishError(f"latest.json 不是合法 JSON：{exc}") from exc
    version = manifest.get("version")
    assets = (manifest.get("assets") or {}).get(PLATFORM) or {}
    app = assets.get("app")
    updater = assets.get("updater")
    if not version or not isinstance(app, dict) or not isinstance(updater, dict):
        raise PublishError("latest.json 缺少 version 或 windows-x64 的 app/updater 资产")
    version_dir = release_dir / f"v{version}"
    checked = []
    for name, asset in (("app", app), ("updater", updater)):
        fname = asset.get("file_name")
        size = int(asset.get("size") or 0)
        sha = str(asset.get("sha256") or "").lower()
        if not fname or size <= 0 or len(sha) != 64:
            raise PublishError(f"清单 {name} 资产字段不完整")
        path = version_dir / fname
        if not path.is_file():
            raise PublishError(f"缺少资产文件：{path}")
        if path.stat().st_size != size:
            raise PublishError(f"资产大小与清单不一致：{path}（{path.stat().st_size} != {size}）")
        if _sha256_file(path) != sha:
            raise PublishError(f"资产 SHA-256 与清单不一致：{path}")
        checked.append(str(path))
    return {
        "manifest": manifest,
        "manifest_path": manifest_path,
        "signature_path": sig_path,
        "version": str(version),
        "version_dir": version_dir,
        "assets": checked,
    }


def publish_release(release_dir: Path | str, target_dir: Path | str) -> dict:
    """把已校验的发布产物复制到更新源目录；先资产、再签名、最后清单。"""
    info = load_release(release_dir)
    release_dir = Path(release_dir)
    target_dir = Path(target_dir)
    target_dir.mkdir(parents=True, exist_ok=True)
    manifest = info["manifest"]
    version = info["version"]
    dest_version_dir = target_dir / f"v{version}"
    dest_version_dir.mkdir(parents=True, exist_ok=True)
    for asset in info["assets"]:
        src = Path(asset)
        _atomic_copy(src, dest_version_dir / src.name)
    _atomic_copy(info["signature_path"], target_dir / "latest.json.sig")
    _atomic_copy(info["manifest_path"], target_dir / "latest.json")
    return {
        "target_dir": str(target_dir),
        "version": version,
        "version_dir": str(dest_version_dir),
        "manifest": str(target_dir / "latest.json"),
        "signature": str(target_dir / "latest.json.sig"),
        "assets": [str(dest_version_dir / Path(a).name) for a in info["assets"]],
    }


def verify_remote(manifest_url: str, public_key: str, target_dir: Path | str,
                  ca_certificate: str | None = None, *, timeout: float = 10.0) -> dict:
    """从真实 HTTPS 地址拉清单并验签，再与 target_dir 中的本地资产逐字节核对。"""
    from app.services.update import downloader
    from app.services.update.errors import UpdateError

    if not public_key:
        raise PublishError("缺少公钥：使用 --public-key 或环境变量 DLAB_UPDATE_PUBLIC_KEY")
    try:
        manifest = downloader.fetch_and_verify_manifest(
            manifest_url,
            public_key,
            current_version="0.0.0",
            updater_version="0.0.0",
            timeout=timeout,
            ca_certificate=ca_certificate or None,
        )
    except UpdateError as exc:
        raise PublishError(f"HTTPS 自检失败：{exc.code} - {exc.message}") from exc
    version = manifest["version"]
    platform_assets = manifest["assets"][PLATFORM]
    checked = []
    for name in ("app", "updater"):
        asset = platform_assets.get(name)
        if not asset:
            continue
        path = Path(target_dir) / f"v{version}" / asset["file_name"]
        try:
            downloader.verify_file(path, expected_size=int(asset["size"]), expected_sha256=asset["sha256"])
        except UpdateError as exc:
            raise PublishError(f"发布目录资产与线上清单不一致：{exc.message}") from exc
        checked.append(str(path))
    return {"version": version, "has_update": manifest.get("has_update"), "verified": checked}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="发布 Director-Lab 更新产物到更新源目录并自检")
    parser.add_argument("--release-dir", required=True, help="build_release.py 的输出目录（dist_release）")
    parser.add_argument("--target-dir", required=True, help="更新源静态目录（nginx alias 指向的目录）")
    parser.add_argument("--manifest-url", default="", help="可选：发布后从该 HTTPS 地址自检清单与资产")
    parser.add_argument("--public-key", default=None, help="Ed25519 公钥；默认读 DLAB_UPDATE_PUBLIC_KEY")
    parser.add_argument("--ca-certificate-file", default="", help="可选：IP 直连自签 HTTPS 的 CA 证书 PEM")
    parser.add_argument("--skip-verify", action="store_true", help="只发布，不做 HTTPS 自检")
    args = parser.parse_args(argv)
    try:
        result = publish_release(args.release_dir, args.target_dir)
        print(f"已发布 v{result['version']} → {result['target_dir']}")
        for path in result["assets"]:
            print(f"  资产：{path}")
        if args.manifest_url and not args.skip_verify:
            public_key = args.public_key or os.environ.get("DLAB_UPDATE_PUBLIC_KEY", "")
            ca_text = None
            if args.ca_certificate_file:
                ca_text = Path(args.ca_certificate_file).read_text(encoding="utf-8")
            verified = verify_remote(args.manifest_url, public_key, args.target_dir, ca_text)
            print(f"HTTPS 自检通过：version={verified['version']} has_update={verified['has_update']}")
            for path in verified["verified"]:
                print(f"  核对：{path}")
    except (PublishError, OSError) as exc:
        print(f"发布失败：{exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
