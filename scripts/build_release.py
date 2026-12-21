#!/usr/bin/env python3
"""生成 Director-Lab Windows 更新清单 latest.json 与 Ed25519 签名 latest.json.sig。

由发布流水线在 PyInstaller 构建完成后调用；文件大小与 SHA-256 从最终产物计算，
禁止手工填写。默认布局：
    <output-dir>/latest.json
    <output-dir>/latest.json.sig
    <output-dir>/v<version>/DirectorLab.exe
    <output-dir>/v<version>/DirectorLabUpdater.exe
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import re
import shutil
import sys
import time
from pathlib import Path

SEMVER_RE = re.compile(
    r"^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)"
    r"(?:-(?:0|[1-9]\d*|\d*[A-Za-z-][0-9A-Za-z-]*)(?:\.(?:0|[1-9]\d*|\d*[A-Za-z-][0-9A-Za-z-]*))*)?"
    r"(?:\+[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?$"
)
APP_FILE = "DirectorLab.exe"
UPDATER_FILE = "DirectorLabUpdater.exe"


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def read_version(repo_root: Path) -> str:
    version_file = Path(repo_root) / "VERSION"
    if not version_file.is_file():
        raise ValueError(f"未找到版本文件：{version_file}")
    version = version_file.read_text(encoding="utf-8").strip()
    if not SEMVER_RE.match(version) or version.startswith("v"):
        raise ValueError(f"VERSION 不是合法 SemVer（不允许 v 前缀）：{version!r}")
    return version


def load_private_key(key_source: str | None):
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    if not key_source:
        key_source = os.environ.get("DLAB_UPDATE_SIGNING_KEY", "")
    if not key_source:
        raise ValueError("缺少签名私钥：使用 --private-key-file / --private-key-env 或设置 DLAB_UPDATE_SIGNING_KEY")
    candidate = Path(key_source).expanduser()
    if candidate.is_file():
        raw = candidate.read_bytes()
        if b"BEGIN" in raw:
            key = serialization.load_pem_private_key(raw, password=None)
            if not isinstance(key, Ed25519PrivateKey):
                raise ValueError("私钥不是 Ed25519 密钥")
            return key
        text = raw.decode("utf-8").strip()
    else:
        text = key_source.strip()
    for prefix in ("base64:", "hex:"):
        if text.lower().startswith(prefix):
            text = text[len(prefix):].strip()
            break
    compact = "".join(text.split())
    raw = None
    try:
        raw = base64.b64decode(compact, validate=True)
    except Exception:  # noqa: BLE001
        raw = None
    if not raw or len(raw) != 32:
        try:
            raw = bytes.fromhex(compact)
        except ValueError as exc:
            raise ValueError("私钥格式无法识别（需 Ed25519 私钥 PEM、base64 或 hex 种子）") from exc
    if len(raw) != 32:
        raise ValueError("Ed25519 私钥种子必须是 32 字节")
    return Ed25519PrivateKey.from_private_bytes(raw)


def sign_bytes(data: bytes, private_key) -> str:
    return base64.b64encode(private_key.sign(data)).decode("ascii") + "\n"


def build_manifest(
    *,
    version: str,
    app_path: Path,
    updater_path: Path,
    download_base_url: str,
    release_notes: list[str],
    published_at: str | None = None,
    min_updater_version: str = "1.0.0",
    updater_version: str = "1.0.0",
    force_update: bool = False,
    history: list[dict] | None = None,
    release_url: str | None = None,
) -> dict:
    if not SEMVER_RE.match(version) or version.startswith("v"):
        raise ValueError(f"版本号不符合 SemVer：{version!r}")
    if not download_base_url.startswith("https://"):
        raise ValueError("下载基础地址必须使用 HTTPS")
    app_path = Path(app_path)
    updater_path = Path(updater_path)
    for p in (app_path, updater_path):
        if not p.is_file() or p.stat().st_size <= 0:
            raise ValueError(f"构建产物不存在或为空：{p}")
    base = download_base_url.rstrip("/")
    published = published_at or time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    manifest = {
        "schema_version": 1,
        "product": "director-lab",
        "channel": "stable",
        "version": version,
        "display_name": f"Director-Lab {version}",
        "published_at": published,
        "min_updater_version": min_updater_version,
        "force_update": bool(force_update),
        "release_notes": [str(n) for n in release_notes if str(n).strip()],
        "assets": {
            "windows-x64": {
                "app": {
                    "file_name": APP_FILE,
                    "download_url": f"{base}/v{version}/{APP_FILE}",
                    "size": app_path.stat().st_size,
                    "sha256": sha256_file(app_path),
                },
                "updater": {
                    "file_name": UPDATER_FILE,
                    "version": updater_version,
                    "download_url": f"{base}/v{version}/{UPDATER_FILE}",
                    "size": updater_path.stat().st_size,
                    "sha256": sha256_file(updater_path),
                },
            }
        },
    }
    if release_url:
        if not str(release_url).startswith("https://"):
            raise ValueError("release_url 必须使用 HTTPS")
        manifest["release_url"] = str(release_url)
    if history:
        manifest["history"] = history[:50]
    return manifest


def create_release(
    *,
    artifacts_dir: Path,
    output_dir: Path,
    version: str,
    download_base_url: str,
    release_notes: list[str],
    private_key_source: str | None = None,
    published_at: str | None = None,
    min_updater_version: str = "1.0.0",
    updater_version: str = "1.0.0",
    force_update: bool = False,
    history: list[dict] | None = None,
    release_url: str | None = None,
) -> dict:
    artifacts_dir = Path(artifacts_dir)
    output_dir = Path(output_dir)
    app_path = artifacts_dir / APP_FILE
    updater_path = artifacts_dir / UPDATER_FILE
    manifest = build_manifest(
        version=version,
        app_path=app_path,
        updater_path=updater_path,
        download_base_url=download_base_url,
        release_notes=release_notes,
        published_at=published_at,
        min_updater_version=min_updater_version,
        updater_version=updater_version,
        force_update=force_update,
        history=history,
        release_url=release_url,
    )
    raw = json.dumps(manifest, ensure_ascii=False, indent=2).encode("utf-8")
    private_key = load_private_key(private_key_source)
    signature = sign_bytes(raw, private_key)

    version_dir = output_dir / f"v{version}"
    version_dir.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(app_path, version_dir / APP_FILE)
    shutil.copyfile(updater_path, version_dir / UPDATER_FILE)
    output_dir.mkdir(parents=True, exist_ok=True)
    (output_dir / "latest.json").write_bytes(raw)
    (output_dir / "latest.json.sig").write_text(signature, encoding="ascii")
    return {
        "manifest_path": str(output_dir / "latest.json"),
        "signature_path": str(output_dir / "latest.json.sig"),
        "manifest": manifest,
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="生成并签名 Director-Lab 更新清单")
    parser.add_argument("--artifacts-dir", required=True, help="包含 DirectorLab.exe / DirectorLabUpdater.exe 的目录")
    parser.add_argument("--output-dir", required=True, help="发布输出目录（latest.json、签名、v<version>/ 资产）")
    parser.add_argument("--download-base-url", required=True, help="公开 HTTPS 下载基础地址")
    parser.add_argument("--version", default=None, help="版本号；默认读取仓库根目录 VERSION")
    parser.add_argument("--repo-root", default=str(Path(__file__).resolve().parents[1]))
    parser.add_argument("--notes-file", default=None, help="更新日志文本文件（每行一条）")
    parser.add_argument("--note", action="append", default=[], help="更新日志条目，可重复")
    parser.add_argument("--private-key-file", default=None, help="Ed25519 私钥 PEM/base64/hex 文件")
    parser.add_argument("--private-key-env", default=None, help="私钥所在环境变量名（默认 DLAB_UPDATE_SIGNING_KEY）")
    parser.add_argument("--published-at", default=None)
    parser.add_argument("--min-updater-version", default="1.0.0")
    parser.add_argument("--updater-version", default="1.0.0")
    parser.add_argument("--force-update", action="store_true")
    parser.add_argument("--history-file", default=None, help="历史版本 JSON 数组文件（可选）")
    parser.add_argument("--release-url", default=None, help="可选：完整 Release 说明的 HTTPS 链接")
    args = parser.parse_args(argv)

    version = args.version or read_version(Path(args.repo_root))
    notes = list(args.note)
    if args.notes_file:
        notes = [ln.strip() for ln in Path(args.notes_file).read_text(encoding="utf-8").splitlines() if ln.strip()]
    history = None
    if args.history_file and Path(args.history_file).is_file():
        history = json.loads(Path(args.history_file).read_text(encoding="utf-8"))
    key_source = args.private_key_file
    if key_source is None and args.private_key_env:
        key_source = os.environ.get(args.private_key_env)
    try:
        result = create_release(
            artifacts_dir=Path(args.artifacts_dir),
            output_dir=Path(args.output_dir),
            version=version,
            download_base_url=args.download_base_url,
            release_notes=notes,
            private_key_source=key_source,
            published_at=args.published_at,
            min_updater_version=args.min_updater_version,
            updater_version=args.updater_version,
            force_update=args.force_update,
            history=history,
            release_url=args.release_url,
        )
    except Exception as exc:  # noqa: BLE001
        print(f"发布清单生成失败：{exc}", file=sys.stderr)
        return 1
    manifest = result["manifest"]
    print(f"已生成 {result['manifest_path']} 与 {result['signature_path']}")
    print(f"版本 {manifest['version']} | app {manifest['assets']['windows-x64']['app']['size']} bytes "
          f"sha256={manifest['assets']['windows-x64']['app']['sha256']}")
    print(f"updater {manifest['assets']['windows-x64']['updater']['size']} bytes "
          f"sha256={manifest['assets']['windows-x64']['updater']['sha256']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
