#!/usr/bin/env python3
"""Check that the Markdown files' line citations of sandredu's own code (`sandredu/<path>.py:N` or `:N-M`) still
point at the lines they were written for.

For each citation the tool finds the commit that first had it in that file (`git log -S`), takes the cited lines of
the code at that commit, and follows them to the working tree with a line diff:
  same     the lines are where the citation says;
  moved    the same lines, now elsewhere (`--fix` rewrites the citation);
  changed  some of the lines were edited or removed since: a person has to look (listed with the old lines, and
           a guess from the cited lines that survived);
  unknown  the citation's commit or file was not found (for example a citation not yet committed).
Usage: tools/check_citations.py [--fix] [--verbose] [FILE.md ...]   (default: every tracked .md outside
docs/measurements and RUNLOG.md, which records history). Exit 1 when a citation is moved, changed or unknown.
Needs the repository's history (not a shallow clone).
"""
import argparse
import difflib
import pathlib
import re
import subprocess
import sys

ROOT = pathlib.Path(__file__).resolve().parents[1]
CITE = re.compile(r"(?<![\w/.-])(sandredu/[\w/]+\.py):(\d+)(?:-(\d+))?(?!\d)")
SKIP = ("docs/measurements/", "RUNLOG.md")


def git(*args: str) -> str:
    return subprocess.run(["git", *args], cwd=ROOT, check=True, capture_output=True, text=True).stdout


def first_commit(doc: str, text: str) -> str | None:
    """The oldest commit whose diff of `doc` has a line with the citation `text` as a whole (`git log -G` with a
    boundary, so that `x.py:190` does not match `x.py:190-232`)."""
    pattern = text.replace(".", r"\.") + "([^0-9-]|-[^0-9]|$)"
    try:
        out = git("log", "--format=%H", "--reverse", "-G", pattern, "--", doc).split()
    except subprocess.CalledProcessError:
        return None
    return out[0] if out else None


def lines_at(commit: str, path: str) -> list[str] | None:
    try:
        return git("show", f"{commit}:{path}").splitlines()
    except subprocess.CalledProcessError:
        return None


def mapping(old: list[str], new: list[str]) -> dict[int, int]:
    """1-based old line -> 1-based new line, for lines the diff keeps unchanged."""
    m: dict[int, int] = {}
    sm = difflib.SequenceMatcher(a=old, b=new, autojunk=False)
    for tag, i1, i2, j1, _ in sm.get_opcodes():
        if tag == "equal":
            for k in range(i2 - i1):
                m[i1 + k + 1] = j1 + k + 1
    return m


def check(doc: str, fix: bool, verbose: bool, cache: dict) -> tuple[list[tuple], str]:
    text = (ROOT / doc).read_text()
    results = []
    out_parts, last = [], 0
    for mo in CITE.finditer(text):
        path, a = mo.group(1), int(mo.group(2))
        b = int(mo.group(3)) if mo.group(3) else a
        lineno = text.count("\n", 0, mo.start()) + 1
        status, new = "unknown", None
        current = (ROOT / path).read_text().splitlines() if (ROOT / path).exists() else None
        commit = first_commit(doc, mo.group(0))
        old = lines_at(commit, path) if commit else None
        if current is not None and old is not None and b >= a and b <= len(old):
            key = (commit, path)
            if key not in cache:
                cache[key] = mapping(old, current)
            m = cache[key]
            mapped = [m.get(n) for n in range(a, b + 1)]
            if all(x is not None for x in mapped) and mapped == list(range(mapped[0], mapped[0] + len(mapped))):
                na, nb = mapped[0], mapped[-1]
                status = "same" if (na, nb) == (a, b) else "moved"
                new = f"{path}:{na}" + (f"-{nb}" if nb != na else "")
            else:
                status = "changed"
                # a guess for the person who looks: the range around the cited lines that survived
                kept = [(n, m[n]) for n in range(a, b + 1) if n in m]
                if kept:
                    na, nb = kept[0][1] - (kept[0][0] - a), kept[-1][1] + (b - kept[-1][0])
                    if 0 < na <= nb <= len(current) and nb - na <= 3 * (b - a) + 10:
                        new = f"{path}:{na}" + (f"-{nb}" if nb != na else "")
        results.append((doc, lineno, mo.group(0), status, new, commit, old[a - 1:b] if old else None))
        if fix and status == "moved":
            out_parts.append(text[last:mo.start()])
            out_parts.append(new)
            last = mo.end()
    out_parts.append(text[last:])
    return results, "".join(out_parts)


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("files", nargs="*")
    ap.add_argument("--fix", action="store_true", help="rewrite moved citations in place")
    ap.add_argument("--verbose", action="store_true", help="also list citations that are where they say")
    args = ap.parse_args(argv)
    docs = args.files or [f for f in git("ls-files", "*.md").split() if not f.startswith(SKIP)]
    cache: dict = {}
    counts: dict[str, int] = {}
    for doc in docs:
        results, fixed = check(doc, args.fix, args.verbose, cache)
        for d, ln, cit, status, new, commit, old in results:
            counts[status] = counts.get(status, 0) + 1
            if status == "same" and not args.verbose:
                continue
            msg = f"{d}:{ln}: {cit} {status}"
            if new and status == "moved":
                msg += f" -> {new}"
            if status == "changed" and old is not None:
                msg += f" (written at {commit[:7]}; then: {' | '.join(s.strip() for s in old)[:160]})"
                if new:
                    msg += f"; perhaps {new}"
            print(msg)
        if args.fix and fixed != (ROOT / doc).read_text():
            (ROOT / doc).write_text(fixed)
    print("citations: " + ", ".join(f"{k} {v}" for k, v in sorted(counts.items())), file=sys.stderr)
    return 1 if any(counts.get(k) for k in ("moved", "changed", "unknown")) else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
