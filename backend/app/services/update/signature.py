"""Ed25519 更新清单签名验证。

清单签名覆盖 latest.json 的**原始字节**：先验签，再解析 JSON，避免重新序列化
带来的规范化歧义。公钥可配置为 base64/hex 的 32 字节原始公钥、PEM 或 DER。
"""
from __future__ import annotations

import binascii
import base64
import re

from app.services.update.errors import UpdateError

_HEX_RE = re.compile(r"^[0-9a-fA-F]+$")


def _decode_key_text(value: str) -> bytes:
    text = value.strip()
    for prefix in ("base64:", "hex:"):
        if text.lower().startswith(prefix):
            text = text[len(prefix):].strip()
            if prefix == "hex:":
                if not _HEX_RE.match(text) or len(text) % 2:
                    raise UpdateError("update_public_key_invalid", "更新签名公钥不是合法 hex", 500)
                return bytes.fromhex(text)
            break
    compact = "".join(text.split())
    try:
        return base64.b64decode(compact, validate=True)
    except (binascii.Error, ValueError):
        pass
    if _HEX_RE.match(compact) and len(compact) % 2 == 0:
        return bytes.fromhex(compact)
    raise UpdateError("update_public_key_invalid", "更新签名公钥格式无法识别（需 Ed25519 公钥 base64/hex/PEM）", 500)


def parse_public_key(value: str | bytes):
    """把配置的公钥解析成 Ed25519PublicKey。"""
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
    from cryptography.hazmat.primitives.serialization import load_der_public_key, load_pem_public_key

    if isinstance(value, bytes):
        if len(value) == 32:
            return Ed25519PublicKey.from_public_bytes(value)
        try:
            text = value.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise UpdateError("update_public_key_invalid", "更新签名公钥无法解码", 500) from exc
    else:
        text = value

    stripped = text.strip()
    if not stripped:
        raise UpdateError("update_public_key_not_configured", "尚未配置更新签名公钥", 409)
    try:
        if "BEGIN PUBLIC KEY" in stripped:
            key = load_pem_public_key(stripped.encode("utf-8"))
        else:
            raw = _decode_key_text(stripped)
            if len(raw) == 32:
                key = Ed25519PublicKey.from_public_bytes(raw)
            else:
                # 兼容 DER SPKI（302a300506032b6570032100 + 32 字节）
                key = load_der_public_key(raw)
    except UpdateError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise UpdateError("update_public_key_invalid", f"更新签名公钥无效: {exc}", 500) from exc
    if not isinstance(key, Ed25519PublicKey):
        raise UpdateError("update_public_key_invalid", "更新签名公钥不是 Ed25519 密钥", 500)
    return key


def parse_signature(value: bytes | str) -> bytes:
    """解析 latest.json.sig：支持原始 64 字节、base64 文本或 hex 文本。"""
    if isinstance(value, str):
        raw_value = value.encode("utf-8")
    else:
        raw_value = value
    if len(raw_value) == 64:
        return raw_value
    text = raw_value.strip()
    if not text:
        raise UpdateError("update_signature_invalid", "更新清单签名为空", 502)
    if _HEX_RE.match(text.decode("ascii", errors="ignore")) and len(text) == 128:
        try:
            return bytes.fromhex(text.decode("ascii"))
        except ValueError:
            pass
    compact = b"".join(text.split())
    try:
        decoded = base64.b64decode(compact, validate=True)
        if len(decoded) == 64:
            return decoded
    except (binascii.Error, ValueError):
        pass
    raise UpdateError("update_signature_invalid", "更新清单签名格式无效", 502)


def verify_signature(data: bytes, signature: bytes, public_key) -> None:
    """验证 Ed25519 签名，失败抛 UpdateError(update_signature_invalid)。"""
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

    key = parse_public_key(public_key) if not isinstance(public_key, Ed25519PublicKey) else public_key
    sig = signature if isinstance(signature, bytes) and len(signature) == 64 else parse_signature(signature)
    try:
        key.verify(sig, data)
    except InvalidSignature as exc:
        raise UpdateError("update_signature_invalid", "更新清单签名校验失败，已拒绝该更新", 502) from exc
    except Exception as exc:  # noqa: BLE001
        raise UpdateError("update_signature_invalid", f"更新清单签名校验失败: {exc}", 502) from exc
