"""检查仓库内 Markdown 相对链接是否失效。

用法：
    python scripts/dev/check_md_links.py [--dirs docs README.md ...]

规则：
- 只检查本地相对链接（忽略 http(s)://、mailto:、#锚点、绝对路径）；
- 链接目标去掉 #anchor 后按所在文件目录解析；
- 目录链接检查目录是否存在，文件链接检查文件是否存在；
- 外链不联网校验。
"""
from __future__ import annotations

import argparse
from pathlib import Path
import re
import sys

LINK_RE = re.compile(r"!?\[[^\]]*\]\(([^)]+)\)")
INLINE_CODE_RE = re.compile(r"`[^`]*`")
SCHEME_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.-]*:")


def _iter_markdown(paths: list[Path]):
    for path in paths:
        if path.is_dir():
            yield from sorted(path.rglob("*.md"))
        elif path.suffix.lower() == ".md":
            yield path


def check_links(files: list[Path], root: Path) -> list[tuple[Path, int, str]]:
    broken: list[tuple[Path, int, str]] = []
    for file in files:
        try:
            text = file.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            text = file.read_text(encoding="utf-8", errors="ignore")
        in_fence = False
        for line_no, line in enumerate(text.splitlines(), 1):
            stripped = line.strip()
            if stripped.startswith("```") or stripped.startswith("~~~"):
                in_fence = not in_fence
                continue
            if in_fence:
                continue
            # 去掉行内代码（`...`），避免把正则示例当成链接
            line = INLINE_CODE_RE.sub("", line)
            for match in LINK_RE.finditer(line):
                target = match.group(1).strip()
                if not target or target.startswith("#") or SCHEME_RE.match(target):
                    continue
                path_part = target.split("#", 1)[0].strip()
                if not path_part or path_part.startswith("/"):
                    continue
                # 去掉 Markdown 标题/尖括号与 URL 编码常见前缀
                path_part = path_part.strip("<>")
                if not path_part:
                    continue
                resolved = (file.parent / path_part).resolve()
                if not resolved.exists():
                    broken.append((file.relative_to(root), line_no, target))
    return broken


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="检查 Markdown 相对链接")
    parser.add_argument("paths", nargs="*", default=["docs", "README.md"], help="目录或文件")
    args = parser.parse_args(argv)
    root = Path(__file__).resolve().parents[3]
    targets = [root / p for p in args.paths]
    files = list(_iter_markdown(targets))
    broken = check_links(files, root)
    if broken:
        print(f"[check_md_links] 发现 {len(broken)} 条失效相对链接：")
        for file, line_no, target in broken:
            print(f"  {file}:{line_no}: {target}")
        return 1
    print(f"[check_md_links] 通过：{len(files)} 个 Markdown 文件无失效相对链接")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
