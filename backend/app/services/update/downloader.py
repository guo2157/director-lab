"""更新清单获取与文件下载。

安全约束：
- 只允许 HTTPS；下载域名必须在可信主机列表内
- 清单与更新器/主程序资产均在内存/磁盘上有大小上限
- 资产先写 .part，校验大小与 SHA-256 通过后才原子改名
- 下载可取消，取消或失败会清理 .part
"""
from __future__ import annotations

import hashlib
import os
import re
import ssl
import time
from pathlib import Path
from urllib.parse import urlsplit

import httpx

from app.services.update.errors import UpdateError
from app.services.update.signature import verify_signature

_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_ALLOWED_SCHEMES = ("https",)
# GitHub Release 资产下载会从 github.com 302 到 GitHub 自己的 CDN 域名。
# 只有初始 URL 本身是可信 github.com 时才允许跳到这些 CDN 主机（仍需 HTTPS）。
_GITHUB_CDN_HOSTS = {
    "objects.githubusercontent.com",
    "release-assets.githubusercontent.com",
    "github-releases.githubusercontent.com",
}


def validate_https_url(url: str, allowed_hosts: set[str] | None = None, label: str = "下载地址") -> str:
    if not isinstance(url, str) or not url.strip():
        raise UpdateError("update_invalid_url", f"{label}为空", 502)
    parts = urlsplit(url.strip())
    if parts.scheme.lower() not in _ALLOWED_SCHEMES:
        raise UpdateError("update_insecure_url", f"{label}必须使用 HTTPS：{url}", 502)
    if not parts.hostname:
        raise UpdateError("update_invalid_url", f"{label}缺少主机名", 502)
    if parts.username or parts.password:
        raise UpdateError("update_invalid_url", f"{label}不允许携带凭据", 502)
    if allowed_hosts is not None and parts.hostname.lower() not in allowed_hosts:
        raise UpdateError(
            "update_untrusted_host",
            f"{label}域名不在可信列表内：{parts.hostname.lower()}",
            502,
            host=parts.hostname.lower(),
        )
    return url.strip()


def _validate_final_url(final_url: str, allowed_hosts: set[str] | None, initial_url: str, label: str) -> None:
    if allowed_hosts is None:
        validate_https_url(final_url, None, label)
        return
    parts = urlsplit(final_url)
    if parts.scheme.lower() not in _ALLOWED_SCHEMES:
        raise UpdateError("update_insecure_url", f"{label}必须使用 HTTPS：{final_url}", 502)
    if not parts.hostname:
        raise UpdateError("update_invalid_url", f"{label}缺少主机名", 502)
    if parts.username or parts.password:
        raise UpdateError("update_invalid_url", f"{label}不允许携带凭据", 502)
    host = parts.hostname.lower()
    if host in allowed_hosts:
        return
    initial_host = (urlsplit(initial_url).hostname or "").lower()
    if initial_host in ("github.com", "www.github.com") and host in _GITHUB_CDN_HOSTS:
        return
    raise UpdateError(
        "update_untrusted_host",
        f"{label}域名不在可信列表内：{host}",
        502,
        host=host,
    )


def _map_httpx_error(exc: Exception) -> UpdateError:
    if isinstance(exc, UpdateError):
        return exc
    if isinstance(exc, httpx.TimeoutException):
        return UpdateError("update_network_timeout", "连接更新服务器超时，请检查网络后重试", 504)
    if isinstance(exc, httpx.HTTPStatusError):
        status = exc.response.status_code if exc.response is not None else 0
        raise UpdateError("update_http_error", f"更新服务器返回 HTTP {status}", 502, upstream_status=status)
    if isinstance(exc, (httpx.HTTPError, OSError)):
        return UpdateError("update_network_error", "无法连接更新服务器，请检查网络后重试", 502)
    return UpdateError("update_download_failed", f"更新下载失败：{exc}", 502)


def build_ssl_context(ca_certificate: str | None) -> ssl.SSLContext | None:
    """构建更新源 HTTPS 校验上下文。

    配置了随包 CA（``update_ca_certificate`` / release_config.json 的 ``ca_certificate``）时，
    **只信任该 CA** 签发的证书（用于 IP 直连 + 自签证书、无域名/无备案场景），不再信任系统 CA；
    留空时返回 None，让 httpx 使用系统默认 CA 校验。
    """
    text = str(ca_certificate or "").strip()
    if not text:
        return None
    if "BEGIN CERTIFICATE" not in text:
        raise UpdateError("update_ca_certificate_invalid", "内置更新源 CA 证书不是 PEM 格式", 500)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.verify_mode = ssl.CERT_REQUIRED
    ctx.check_hostname = True
    try:
        ctx.load_verify_locations(cadata=text + "\n" if not text.endswith("\n") else text)
    except (ssl.SSLError, ValueError) as exc:
        raise UpdateError("update_ca_certificate_invalid", f"内置更新源 CA 证书无效：{exc}", 500) from exc
    return ctx


def make_http_client(timeout: float, ca_certificate: str | None = None) -> httpx.Client:
    """按更新源配置创建 httpx 客户端（有随包 CA 时走证书钉扎）。

    ``trust_env=False``：更新源是固定的可信主机，不沿用进程的 HTTP(S)_PROXY / ALL_PROXY
    环境变量——既避免国内代理把 IP 直连流量绕走，也避免 ``ALL_PROXY=socks5://`` 在未装
    socksio 时直接炸 ImportError（服务器/用户环境里很常见）。
    """
    ctx = build_ssl_context(ca_certificate)
    if ctx is not None:
        return httpx.Client(timeout=timeout, follow_redirects=True, verify=ctx, trust_env=False)
    return httpx.Client(timeout=timeout, follow_redirects=True, trust_env=False)


def fetch_bytes(
    url: str,
    *,
    client: httpx.Client | None = None,
    timeout: float = 15.0,
    max_bytes: int = 2 * 1024 * 1024,
    allowed_hosts: set[str] | None = None,
    ca_certificate: str | None = None,
) -> bytes:
    """HTTPS 读取小文件（清单/签名），带大小上限。"""
    validate_https_url(url, allowed_hosts, "更新清单地址")
    own_client = client is None
    if client is None:
        client = make_http_client(timeout, ca_certificate)
    try:
        with client.stream("GET", url, follow_redirects=True) as resp:
            final_url = str(resp.url)
            _validate_final_url(final_url, allowed_hosts, url, "更新文件重定向地址")
            if resp.status_code >= 400:
                raise UpdateError(
                    "update_http_error",
                    f"更新服务器返回 HTTP {resp.status_code}",
                    502,
                    upstream_status=resp.status_code,
                )
            content_length = resp.headers.get("content-length")
            if content_length and content_length.isdigit() and int(content_length) > max_bytes:
                raise UpdateError("update_manifest_too_large", "更新清单文件过大", 502)
            chunks: list[bytes] = []
            total = 0
            for chunk in resp.iter_bytes():
                if not chunk:
                    continue
                total += len(chunk)
                if total > max_bytes:
                    raise UpdateError("update_manifest_too_large", "更新清单文件过大", 502)
                chunks.append(chunk)
            return b"".join(chunks)
    except UpdateError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise _map_httpx_error(exc) from exc
    finally:
        if own_client and client is not None:
            client.close()


def fetch_and_verify_manifest(
    manifest_url: str,
    public_key: str,
    *,
    current_version: str,
    updater_version: str,
    trusted_hosts: tuple[str, ...] = (),
    timeout: float = 15.0,
    max_manifest_bytes: int = 2 * 1024 * 1024,
    max_asset_size: int = 1_000_000_000,
    client: httpx.Client | None = None,
    ca_certificate: str | None = None,
) -> dict:
    """下载 latest.json 与 latest.json.sig，先验签再解析并校验字段。"""
    import json

    from app.services.update.manifest import validate_manifest

    manifest_url = manifest_url.strip()
    validate_https_url(manifest_url, None, "更新清单地址")
    host = urlsplit(manifest_url).hostname
    allowed_hosts = {host.lower(), *[h.lower() for h in trusted_hosts]} if host else set()
    sig_url = manifest_url if manifest_url.endswith(".sig") else manifest_url + ".sig"

    own_client = client is None
    if client is None:
        client = make_http_client(timeout, ca_certificate)
    try:
        raw_manifest = fetch_bytes(
            manifest_url,
            client=client,
            timeout=timeout,
            max_bytes=max_manifest_bytes,
            allowed_hosts=allowed_hosts,
        )
        raw_sig = fetch_bytes(
            sig_url,
            client=client,
            timeout=timeout,
            max_bytes=16 * 1024,
            allowed_hosts=allowed_hosts,
        )
    finally:
        if own_client and client is not None:
            client.close()

    # 先验签原始字节，再解析 JSON
    verify_signature(raw_manifest, raw_sig, public_key)
    try:
        data = json.loads(raw_manifest.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise UpdateError("invalid_manifest", f"更新清单不是合法 JSON: {exc}", 502) from exc
    return validate_manifest(
        data,
        current_version=current_version,
        manifest_url=manifest_url,
        trusted_hosts=trusted_hosts,
        updater_version=updater_version,
        max_asset_size=max_asset_size,
    )


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def verify_file(path: Path, *, expected_size: int, expected_sha256: str) -> None:
    if not path.is_file():
        raise UpdateError("update_file_missing", f"更新文件不存在：{path.name}", 409)
    size = path.stat().st_size
    if size != expected_size:
        raise UpdateError(
            "update_size_mismatch",
            f"更新文件大小不符：期望 {expected_size}，实际 {size}",
            502,
            expected_size=expected_size,
            actual_size=size,
        )
    digest = sha256_file(path)
    if digest.lower() != expected_sha256.lower():
        raise UpdateError(
            "update_checksum_mismatch",
            "更新文件 SHA-256 校验失败，已拒绝安装",
            502,
            expected_sha256=expected_sha256.lower(),
            actual_sha256=digest,
        )


def download_file(
    url: str,
    dest_path: Path,
    *,
    expected_size: int,
    expected_sha256: str,
    max_bytes: int = 1_000_000_000,
    timeout: float = 30.0,
    allowed_hosts: set[str] | None = None,
    cancel_event=None,
    progress_cb=None,
    client: httpx.Client | None = None,
    chunk_size: int = 64 * 1024,
    ca_certificate: str | None = None,
) -> Path:
    """分块流式下载到 .part；大小与 SHA-256 校验通过后原子改名。

    progress_cb(downloaded_bytes) 每写入一块调用一次（可由调用方限频）。
    """
    if not _SHA256_RE.match(str(expected_sha256).lower()):
        raise UpdateError("invalid_manifest", "期望的 SHA-256 格式无效", 502)
    if expected_size <= 0 or expected_size > max_bytes:
        raise UpdateError("update_asset_too_large", f"更新文件过大或大小无效：{expected_size}", 502)
    url = validate_https_url(url, allowed_hosts, "更新文件地址")
    dest_path = Path(dest_path)
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    part_path = dest_path.with_name(dest_path.name + ".part")
    try:
        if part_path.exists():
            part_path.unlink()
    except OSError:
        pass

    own_client = client is None
    if client is None:
        client = make_http_client(timeout, ca_certificate)
    downloaded = 0
    hasher = hashlib.sha256()
    try:
        with client.stream("GET", url, follow_redirects=True) as resp:
            _validate_final_url(str(resp.url), allowed_hosts, url, "更新文件重定向地址")
            if resp.status_code >= 400:
                raise UpdateError(
                    "update_http_error",
                    f"下载更新文件失败：HTTP {resp.status_code}",
                    502,
                    upstream_status=resp.status_code,
                )
            content_length = resp.headers.get("content-length")
            if content_length and content_length.isdigit() and int(content_length) != expected_size:
                raise UpdateError(
                    "update_size_mismatch",
                    f"更新文件大小不符：清单 {expected_size}，服务器 {content_length}",
                    502,
                    expected_size=expected_size,
                    actual_size=int(content_length),
                )
            with open(part_path, "wb") as fh:
                for chunk in resp.iter_bytes(chunk_size=chunk_size):
                    if cancel_event is not None and cancel_event.is_set():
                        raise UpdateError("update_canceled", "下载已取消", 409)
                    if not chunk:
                        continue
                    downloaded += len(chunk)
                    if downloaded > expected_size or downloaded > max_bytes:
                        raise UpdateError(
                            "update_size_mismatch",
                            f"更新文件超过清单声明大小（{downloaded} > {expected_size}）",
                            502,
                            expected_size=expected_size,
                            actual_size=downloaded,
                        )
                    fh.write(chunk)
                    hasher.update(chunk)
                    if progress_cb is not None:
                        progress_cb(downloaded)
                fh.flush()
                try:
                    os.fsync(fh.fileno())
                except OSError:
                    pass
        if cancel_event is not None and cancel_event.is_set():
            raise UpdateError("update_canceled", "下载已取消", 409)
        if downloaded != expected_size:
            raise UpdateError(
                "update_size_mismatch",
                f"更新文件大小不符：期望 {expected_size}，实际 {downloaded}",
                502,
                expected_size=expected_size,
                actual_size=downloaded,
            )
        digest = hasher.hexdigest()
        if digest.lower() != expected_sha256.lower():
            raise UpdateError(
                "update_checksum_mismatch",
                "更新文件 SHA-256 校验失败，已删除临时文件",
                502,
                expected_sha256=expected_sha256.lower(),
                actual_sha256=digest,
            )
        os.replace(part_path, dest_path)
        return dest_path
    except UpdateError:
        try:
            if part_path.exists():
                part_path.unlink()
        except OSError:
            pass
        raise
    except Exception as exc:  # noqa: BLE001
        try:
            if part_path.exists():
                part_path.unlink()
        except OSError:
            pass
        raise _map_httpx_error(exc) from exc
    finally:
        if own_client and client is not None:
            client.close()
