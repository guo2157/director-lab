"""更新源默认配置（随 EXE 打包的 ``release_config.json``）。

优先级：环境变量 / runtime_settings.json（``Settings.update_*``）> 随包
``release_config.json`` > 空。发布构建时由 ``scripts/configure_update_source.py``
把公开清单地址与 Ed25519 **公钥**写入 release_config.json；私钥与任何长期访问
令牌都不得出现在这里，也不得进入客户端。
"""
from __future__ import annotations

import json
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from app.core.config import get_settings

RELEASE_CONFIG_FILE = "release_config.json"
SUPPORTED_CHANNELS = ("stable",)
DEFAULT_CHANNEL = "stable"


@dataclass(frozen=True)
class UpdateConfig:
    """生效的更新源配置。"""

    manifest_url: str = ""
    public_key: str = ""
    channel: str = DEFAULT_CHANNEL
    trusted_hosts: tuple[str, ...] = ()
    ca_certificate: str = ""

    @property
    def source_configured(self) -> bool:
        return bool(self.manifest_url)

    @property
    def signature_configured(self) -> bool:
        return bool(self.public_key)

    @property
    def custom_ca_configured(self) -> bool:
        return bool(self.ca_certificate)

    @property
    def configured(self) -> bool:
        return self.source_configured and self.signature_configured


def _config_candidates() -> list[Path]:
    candidates: list[Path] = []
    bundle = getattr(sys, "_MEIPASS", None)
    if bundle:
        candidates.append(Path(bundle) / "app" / "services" / "update" / RELEASE_CONFIG_FILE)
        candidates.append(Path(bundle) / RELEASE_CONFIG_FILE)
    candidates.append(Path(__file__).resolve().with_name(RELEASE_CONFIG_FILE))
    return candidates


def load_bundled_release_config() -> dict[str, Any]:
    """读取随包 release_config.json；缺失或损坏时返回空 dict（不阻断启动）。"""
    for path in _config_candidates():
        try:
            if not path.is_file():
                continue
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(data, dict):
            return data
    return {}


def split_hosts(value: Any) -> tuple[str, ...]:
    """把逗号分隔字符串 / 列表规范化为小写主机元组。"""
    if isinstance(value, (list, tuple, set)):
        items = [str(v).strip().lower() for v in value]
    elif isinstance(value, str):
        items = [v.strip().lower() for v in value.split(",")]
    else:
        items = []
    return tuple(v for v in items if v)


def resolve_update_config(settings=None) -> UpdateConfig:
    """解析生效配置：环境变量/运行时设置优先，其次随包 release_config.json。"""
    settings = settings or get_settings()
    bundled = load_bundled_release_config()

    def _pick(settings_value: Any, bundled_value: Any) -> str:
        text = str(settings_value or "").strip()
        if text:
            return text
        return str(bundled_value or "").strip()

    manifest_url = _pick(getattr(settings, "update_manifest_url", ""), bundled.get("manifest_url"))
    public_key = _pick(getattr(settings, "update_public_key", ""), bundled.get("public_key"))
    ca_certificate = _pick(getattr(settings, "update_ca_certificate", ""), bundled.get("ca_certificate"))
    env_hosts = str(getattr(settings, "update_trusted_hosts", "") or "").strip()
    if env_hosts:
        trusted_hosts = split_hosts(env_hosts)
    else:
        trusted_hosts = split_hosts(bundled.get("trusted_hosts"))
    channel = str(bundled.get("channel") or DEFAULT_CHANNEL).strip().lower()
    if channel not in SUPPORTED_CHANNELS:
        channel = DEFAULT_CHANNEL
    return UpdateConfig(
        manifest_url=manifest_url,
        public_key=public_key,
        trusted_hosts=trusted_hosts,
        channel=channel,
        ca_certificate=ca_certificate,
    )
