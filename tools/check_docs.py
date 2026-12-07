#!/usr/bin/env python3
"""Check the repository's Markdown files: every relative link points at a file or directory that exists, and every
`#anchor` into a Markdown file names one of its headings (GitHub's anchor rules: lower case, punctuation dropped,
spaces to hyphens). Prints one line per broken link and exits 1 when there is any.

Usage: tools/check_docs.py [root]
"""

from __future__ import annotations

import pathlib
import re
import sys

LINK = re.compile(r"(?<!!)\[[^\]]*\]\(([^)\s]+)(?:\s+\"[^\"]*\")?\)")
SKIP_DIRS = {".git", ".cache", ".vm", ".venv", "node_modules", "target"}


def anchors(md: pathlib.Path) -> set[str]:
    out: set[str] = set()
    seen: dict[str, int] = {}
    fence = False
    for line in md.read_text(encoding="utf-8").splitlines():
        if line.lstrip().startswith("```"):
            fence = not fence
            continue
        if fence or not line.startswith("#"):
            continue
        text = line.lstrip("#").strip()
        text = re.sub(r"`([^`]*)`", r"\1", text)
        text = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", text)
        slug = re.sub(r"[^\w\- ]", "", text.lower()).replace(" ", "-")
        n = seen.get(slug, 0)
        seen[slug] = n + 1
        out.add(slug if n == 0 else f"{slug}-{n}")
    return out


def main() -> int:
    root = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else ".").resolve()
    files = [p for p in root.rglob("*.md") if not SKIP_DIRS & set(p.relative_to(root).parts)]
    cache: dict[pathlib.Path, set[str]] = {}
    bad = 0
    for md in sorted(files):
        fence = False
        for no, line in enumerate(md.read_text(encoding="utf-8").splitlines(), 1):
            if line.lstrip().startswith("```"):
                fence = not fence
            if fence:
                continue
            for target in LINK.findall(line):
                if re.match(r"^[a-z][a-z0-9+.-]*:", target) or target.startswith("//"):
                    continue                    # http(s), mailto and other schemes are not checked here
                path, _, frag = target.partition("#")
                dest = (md.parent / path).resolve() if path else md
                rel = md.relative_to(root)
                if path and not dest.exists():
                    print(f"{rel}:{no}: {target}: no such file")
                    bad += 1
                    continue
                if frag and dest.suffix == ".md" and dest.is_file():
                    if dest not in cache:
                        cache[dest] = anchors(dest)
                    if frag.lower() not in cache[dest]:
                        print(f"{rel}:{no}: {target}: no heading #{frag} in {dest.relative_to(root)}")
                        bad += 1
    print(f"{len(files)} Markdown files, {bad} broken links")
    return 1 if bad else 0


if __name__ == "__main__":
    raise SystemExit(main())
