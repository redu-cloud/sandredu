#!/usr/bin/env python3
"""Print a release notes file with its relative links pointing at the repository at a tag, for the body of a GitHub
release: GitHub does not resolve a release body's relative links against the repository.

Usage: tools/release_body.py docs/release-notes/0.1.0.md 0.1.0 [owner/repo] > body.md
(owner/repo defaults to redu-cloud/sandredu). Links with a scheme (https:, mailto:) and in-page anchors stay.
"""
import pathlib
import posixpath
import re
import sys

ROOT = pathlib.Path(__file__).resolve().parents[1]
LINK = re.compile(r"\[([^\]]+)\]\(([^)\s]+)\)")


def absolute(text: str, notes_path: str, tag: str, repo: str) -> str:
    """`text` with each relative link made absolute: resolved against `notes_path` (relative to the repository's
    root), then https://github.com/<repo>/blob/<tag>/<path>, keeping a #fragment."""
    base = posixpath.dirname(notes_path)

    def fix(m: re.Match) -> str:
        label, target = m.group(1), m.group(2)
        if re.match(r"^[A-Za-z][A-Za-z0-9+.-]*:", target) or target.startswith("#"):
            return m.group(0)
        file, _, frag = target.partition("#")
        path = posixpath.normpath(posixpath.join(base, file))
        if path.startswith(".."):
            raise ValueError(f"link {target!r} leaves the repository")
        url = f"https://github.com/{repo}/blob/{tag}/{path}" + (f"#{frag}" if frag else "")
        return f"[{label}]({url})"

    return LINK.sub(fix, text)


def main(argv: list[str]) -> int:
    if len(argv) < 3:
        print(__doc__, file=sys.stderr)
        return 2
    notes = pathlib.Path(argv[1]).resolve()
    rel = notes.relative_to(ROOT).as_posix()
    repo = argv[3] if len(argv) > 3 else "redu-cloud/sandredu"
    sys.stdout.write(absolute(notes.read_text(), rel, argv[2], repo))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
