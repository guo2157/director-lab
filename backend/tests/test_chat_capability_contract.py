"""P1-2：领域能力契约完整性自检门禁（Talking/Sing 试点先行）。

把「handler 写了但没人注册 / 开关字段改了没进 _PERSISTED_FIELDS / DOMAINS 有域
但能力表漏登记」这类静默失效，变成 CI 红灯。纯只读断言，不改运行时行为。
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest

from app.services.chat.capabilities import (
    CAPABILITIES,
    capability_domains,
    capability_for,
    to_card_dict,
)
from app.services.chat.domain_router import DOMAINS

BACKEND = Path(__file__).resolve().parent.parent
CHAT_DIR = BACKEND / "app" / "services" / "chat"


def _read(rel: str) -> str:
    return (BACKEND / rel).read_text(encoding="utf-8")


# ── 一、能力表与 DOMAINS 双向对齐 ──────────────────────────────────────────────
class TestCapabilityCoversDomains:
    def test_每个域都有能力声明(self):
        missing = [d for d in DOMAINS if capability_for(d) is None]
        assert missing == [], f"DOMAINS 中这些域未在 CAPABILITIES 登记：{missing}"

    def test_能力表没有多余域(self):
        extra = [d for d in capability_domains() if d not in DOMAINS]
        assert extra == [], f"CAPABILITIES 含 DOMAINS 之外的域：{extra}"

    def test_域不重复(self):
        assert len(capability_domains()) == len(set(capability_domains()))

    def test_display_name非空且唯一(self):
        names = [c.display_name for c in CAPABILITIES]
        assert all(names), "存在空 display_name"
        assert len(names) == len(set(names)), f"display_name 重复：{names}"


# ── 二、handler_name 必须真实存在于注册表或模块（防“写了没接”）────────────────
class TestHandlerNamesResolve:
    def test_声明了handler的域名字能在源码中找到(self):
        """handler_name 必须能在 chat/ 下某个文件的 `name = \"...\"` 声明处找到，
        或该域由 sync 动态注册（music/mv/talking/sing 通过 sync_*）。这能挡住
        “改了 handler.name 却忘了改能力表 / 能力表写了不存在的名字”。"""
        src = "\n".join(
            p.read_text(encoding="utf-8") for p in CHAT_DIR.glob("*.py")
        )
        declared = set(re.findall(r'name\s*=\s*"([\w.\-]+)"', src))
        # sync 动态注册的 handler 名字同样写在其模块里，故 declared 已覆盖；
        # 这里额外放行“由模块级 register 注册”的类名映射（如 drama.video_workflow）。
        for cap in CAPABILITIES:
            if cap.handler_name is None:
                continue
            assert cap.handler_name in declared, (
                f"{cap.domain} 的 handler_name='{cap.handler_name}' 在 chat/ 源码中"
                f"找不到对应 `name = \"...\"` 声明（是否改名未同步？）"
            )

    def test_无handler的域确有理由(self):
        """handler_name=None 的域必须是被 v2 层直接处理或无独立 handler 的域，
        防止“本应有 handler 却填了 None”逃避注册。"""
        allowed_none = {"clarify"}  # 澄清由 v2 直接返回
        for cap in CAPABILITIES:
            if cap.handler_name is None:
                assert cap.domain in allowed_none, (
                    f"{cap.domain} 声明无 handler，但不在已知无 handler 名单 {allowed_none}"
                )


# ── 三、feature_flag 必须是真实存在的配置字段，并进入持久化白名单 ──────────────
class TestFeatureFlagsExist:
    def _cfg(self) -> str:
        return _read("app/core/config.py")

    def test_开关字段真实存在(self):
        cfg = self._cfg()
        for cap in CAPABILITIES:
            if cap.feature_flag is None:
                continue
            # 形如 agent_xxx_chat_enabled: bool = ...
            assert re.search(
                rf"^\s*{re.escape(cap.feature_flag)}\s*:\s*bool", cfg, re.MULTILINE
            ), f"{cap.domain} 的 feature_flag='{cap.feature_flag}' 在 config.py 中不存在"

    def test_开关进入_PERSISTED_FIELDS(self):
        cfg = self._cfg()
        m = re.search(r"_PERSISTED_FIELDS\s*=\s*\[(.*?)\]", cfg, re.DOTALL)
        assert m, "找不到 _PERSISTED_FIELDS"
        block = m.group(1)
        for cap in CAPABILITIES:
            if cap.feature_flag is None:
                continue
            assert cap.feature_flag in block, (
                f"{cap.domain} 的 feature_flag='{cap.feature_flag}' 未进 _PERSISTED_FIELDS，"
                f"运行时改设置不会落盘（改了没用）"
            )


# ── 四、display_name 与 review_confirmation 的 _DOMAIN_LABELS 语义一致 ──────────
class TestDisplayNameConsistency:
    def test_标签语义一致(self):
        """能力表的 display_name 应是 _DOMAIN_LABELS 中文标签去掉 emoji 后的子串，
        避免同一域在两处叫法不一致（前端卡片与能力表对不上）。"""
        src = _read("app/services/review_confirmation.py")
        m = re.search(r"_DOMAIN_LABELS\s*=\s*\{(.*?)\}", src, re.DOTALL)
        assert m, "找不到 _DOMAIN_LABELS"
        labels: dict[str, str] = {}
        for key, val in re.findall(r"'([\w]+)':\s*'([^']+)'", m.group(1)):
            labels[key] = val
        for cap in CAPABILITIES:
            label = labels.get(cap.domain)
            if label is None:
                # series/clarify 可能不在卡片标签表，跳过（不强制）
                continue
            assert cap.display_name in label, (
                f"{cap.domain}: 能力表 display_name='{cap.display_name}' 与卡片标签"
                f"'{label}' 语义不一致"
            )


# ── 五、试点域（Talking/Sing）的关键契约字段必须正确 ────────────────────────────
class TestTalkingSingPilot:
    @pytest.mark.parametrize(
        "domain,task_type,flag",
        [
            ("talking", "digital", "agent_talking_chat_enabled"),
            ("sing", "sing", "agent_singing_chat_enabled"),
        ],
    )
    def test_试点域契约(self, domain, task_type, flag):
        cap = capability_for(domain)
        assert cap is not None, f"{domain} 未登记能力"
        assert cap.task_type == task_type
        assert cap.feature_flag == flag
        assert cap.requires_audio is True, f"{domain} 应声明依赖音频"
        assert cap.handler_name in ("talking.chat", "sing.chat")

    def test_to_card_dict可序列化(self):
        import json

        for cap in CAPABILITIES:
            json.dumps(to_card_dict(cap))  # 不应抛错（前端/调试接口依赖）
