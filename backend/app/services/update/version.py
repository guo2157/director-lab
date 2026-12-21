"""SemVer 2.0 解析与比较（禁止字符串字典序比较版本号）。"""
from __future__ import annotations

import re
from dataclasses import dataclass

from app.services.update.errors import UpdateError

# SemVer 2.0.0 官方正则的标识符部分（禁止数字标识符前导零）
_IDENT = r"(?:0|[1-9]\d*|\d*[A-Za-z-][0-9A-Za-z-]*)"
_SEMVER_RE = re.compile(
    r"^(?P<major>0|[1-9]\d*)\.(?P<minor>0|[1-9]\d*)\.(?P<patch>0|[1-9]\d*)"
    r"(?:-(?P<prerelease>" + _IDENT + r"(?:\." + _IDENT + r")*))?"
    r"(?:\+(?P<build>[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?$"
)


@dataclass(frozen=True)
class SemVer:
    major: int
    minor: int
    patch: int
    prerelease: tuple[str, ...] = ()
    build: str | None = None

    def __str__(self) -> str:
        text = f"{self.major}.{self.minor}.{self.patch}"
        if self.prerelease:
            text += "-" + ".".join(self.prerelease)
        if self.build:
            text += "+" + self.build
        return text


def parse_version(value: str) -> SemVer:
    """严格解析 SemVer；非法格式抛 UpdateError(invalid_version)。"""
    if not isinstance(value, str):
        raise UpdateError("invalid_version", f"版本号必须是字符串: {value!r}", 422)
    raw = value.strip()
    m = _SEMVER_RE.match(raw)
    if not m:
        raise UpdateError(
            "invalid_version",
            f"版本号不符合 SemVer 规范: {value!r}（示例 1.2.0，不允许 v 前缀或 latest）",
            422,
        )
    pre = tuple(m.group("prerelease").split(".")) if m.group("prerelease") else ()
    return SemVer(
        major=int(m.group("major")),
        minor=int(m.group("minor")),
        patch=int(m.group("patch")),
        prerelease=pre,
        build=m.group("build"),
    )


def is_valid_version(value: str) -> bool:
    try:
        parse_version(value)
        return True
    except UpdateError:
        return False


def compare_versions(a: str, b: str) -> int:
    """返回 -1/0/1，语义遵循 SemVer 2.0（忽略 build 元数据）。"""
    va = parse_version(a)
    vb = parse_version(b)

    core_a = (va.major, va.minor, va.patch)
    core_b = (vb.major, vb.minor, vb.patch)
    if core_a != core_b:
        return -1 if core_a < core_b else 1

    # 无预发布标识 > 有预发布标识
    if not va.prerelease and not vb.prerelease:
        return 0
    if not va.prerelease:
        return 1
    if not vb.prerelease:
        return -1

    for left, right in zip(va.prerelease, vb.prerelease):
        if left == right:
            continue
        left_num = left.isdigit()
        right_num = right.isdigit()
        if left_num and right_num:
            return -1 if int(left) < int(right) else 1
        if left_num != right_num:
            # 数字标识符优先级低于字母数字标识符
            return -1 if left_num else 1
        return -1 if left < right else 1
    if len(va.prerelease) == len(vb.prerelease):
        return 0
    return -1 if len(va.prerelease) < len(vb.prerelease) else 1


def is_newer(latest: str, current: str) -> bool:
    return compare_versions(latest, current) > 0


def version_at_least(version: str, minimum: str) -> bool:
    return compare_versions(version, minimum) >= 0
