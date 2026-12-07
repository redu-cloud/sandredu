"""The per-sandbox event log: one ordered record of every crossing (proposal P2, docs/decisions.md).

Single writer (the sandbox's owner process), so the order is total. Each record is one JSON line:

    {"seq": 7, "t_ns": ..., "mono_ns": ..., "source": "api", "kind": "exec.request", "trust": "host",
     "data": {...}, "prev": "<sha256 of record 6>", "h": "<sha256 of this record without h>"}

`prev`/`h` form a hash chain: editing or dropping a record breaks verification from that point on. Records with
`trust: host` are stamped by the host (API and network crossings); `trust: guest` records come from inside the VM
and are advisory, since a guest with root can forge them.

Read in bounded parts (decision D20: a sandbox with no end has a log with no end): next to the log, `<log>.idx` holds
one line `<seq> <byte offset>` for the record that starts each INDEX_EVERY_BYTES of the log, so a read from `since_seq`
starts at most that far before its first record, never at the log's first line; and an owner process that opens the
log again (a restore after a host's maintenance) reads its index and its last line, never its whole history. The index
moves with the log (move_log) to the archive and the long retention; a summary has none.
"""

from __future__ import annotations

import bisect
import contextlib
import dataclasses
import errno
import hashlib
import json
import os
import pathlib
import shutil
import threading
import time
from typing import Any, Callable, Iterator, Optional

GENESIS = "0" * 64
INDEX_SUFFIX = ".idx"
INDEX_EVERY_BYTES = 1 << 20          # an index line per MiB of log: a read skips at most about this much
TAIL_CHUNK = 64 * 1024               # how much the reopen reads back from the end at a time
_SEQ_PREFIX = b'{"seq":'             # as append() writes every record (seq first, no spaces)


def _digest(rec: dict[str, Any]) -> str:
    body = {k: v for k, v in rec.items() if k != "h"}
    return hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _seq_of(line: bytes) -> Optional[int]:
    """A record's seq read from the start of its line without parsing the rest; None for a line not written so."""
    if not line.startswith(_SEQ_PREFIX):
        return None
    i = len(_SEQ_PREFIX)
    j = i
    while j < len(line) and 48 <= line[j] <= 57:
        j += 1
    if j == i or j >= len(line) or line[j] != 44:          # digits, then a comma
        return None
    return int(line[i:j])


def load_index(path: str, size: int) -> list[tuple[int, int]]:
    """The index of the log at `path` (`<path>.idx`) as far as it is sound: rising seqs and offsets, each offset inside
    the log's `size`. Empty when there is none."""
    try:
        with open(path + INDEX_SUFFIX, "rb") as f:
            data = f.read()
    except FileNotFoundError:
        return []
    out: list[tuple[int, int]] = []
    for line in data.split(b"\n"):
        parts = line.split()
        if len(parts) != 2 or not (parts[0].isdigit() and parts[1].isdigit()):
            break
        seq, off = int(parts[0]), int(parts[1])
        if seq < 1 or off >= size or (out and (seq <= out[-1][0] or off <= out[-1][1])):
            break
        out.append((seq, off))
    return out


def _start_for(index: list[tuple[int, int]], since_seq: int) -> int:
    """The byte offset to read from for records after `since_seq`: the last index line at or before since_seq + 1."""
    i = bisect.bisect_right(index, (since_seq + 1, float("inf"))) - 1
    return index[i][1] if i >= 0 else 0


def read_records(path, since_seq: int = 0, limit: int = 1000, start: int = 0,
                 end: Optional[int] = None) -> list[dict[str, Any]]:
    """Up to `limit` records after `since_seq`, read from byte `start` (a line's start) up to `end` (the bytes the
    writer had finished; None: the file as it is). A line not ended yet (one being written) ends the read; a line that
    does not parse is skipped. Records at or before since_seq are skipped by their seq alone. `path` may also be a file
    open for reading, which is left open: EventLog.read opens the live file with its snapshot, so a day's close after
    that (a rename) changes nothing it reads (review of a70adbf, finding 1)."""
    out: list[dict[str, Any]] = []
    if limit <= 0:
        return out
    with (contextlib.nullcontext(path) if hasattr(path, "read") else open(path, "rb")) as f:
        f.seek(start)
        pos = start
        for line in f:
            if end is not None and pos >= end:
                break
            pos += len(line)
            if not line.endswith(b"\n"):
                break
            if not line.strip():
                continue
            seq = _seq_of(line)
            if seq is not None and seq <= since_seq:
                continue
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            if isinstance(rec, dict) and isinstance(rec.get("seq"), int) and rec["seq"] > since_seq:
                out.append(rec)
                if len(out) >= limit:
                    break
    return out


KINDS_SCAN_MAX = 20000      # records one filtered read looks at, at most (read_kinds)
KINDS_PAGE = 1000


def kind_matches(kind: Any, kinds: list[str]) -> bool:
    """Whether a record's kind is one of `kinds`: a name, or a prefix ending in ".*" ("direct.*")."""
    if not isinstance(kind, str):
        return False
    return any(kind == k or (k.endswith(".*") and kind.startswith(k[:-1])) for k in kinds)


def read_kinds(read: Callable[[int, int], list[dict[str, Any]]], since_seq: int, limit: int, kinds: list[str],
               scan_max: int = KINDS_SCAN_MAX) -> tuple[list[dict[str, Any]], int]:
    """Up to `limit` records after `since_seq` whose kind is one of `kinds` (kind_matches), read through `read(since,
    n)` in pages, looking at most `scan_max` records (a log with few of them is never read whole in one request).
    Returns them and `scanned_to`, the seq of the last record looked at (`since_seq` when none was): a reader goes on
    from there. A summary record (a part's) is looked at as one record, its seq the last it stands for."""
    out: list[dict[str, Any]] = []
    at, looked = since_seq, 0
    while len(out) < limit and looked < scan_max:
        page = read(at, min(KINDS_PAGE, scan_max - looked))
        if not page:
            break
        for rec in page:
            looked += 1
            seq = rec.get("seq")
            if isinstance(seq, int) and seq > at:
                at = seq
            if kind_matches(rec.get("kind"), kinds):
                out.append(rec)
                if len(out) >= limit:
                    break
    return out, at


def read_log(path, since_seq: int = 0, limit: int = 1000, with_parts: bool = True) -> list[dict[str, Any]]:
    """read_records over a log that nobody writes (an archived one, a saved sandbox's, a summary), from where its
    index (if any) says since_seq's records begin; its closed parts first, when it has some (P39)."""
    out: list[dict[str, Any]] = []
    if with_parts:
        out = _read_parts(list_parts(parts_dir(path)), since_seq, limit)
        if len(out) >= limit:
            return out
        since_seq = out[-1]["seq"] if out else since_seq
    path = str(path)
    if not os.path.exists(path) and out:
        return out
    size = os.path.getsize(path)
    return out + read_records(path, since_seq, limit - len(out), start=_start_for(load_index(path, size), since_seq))


def _last_record(path: str, size: int) -> tuple[Optional[dict[str, Any]], int]:
    """The last whole record of the log (a line that parses and ends in a newline) and the offset just past the last
    newline; read back from the end in TAIL_CHUNK steps, so as far as the last record's line, never the whole log."""
    with open(path, "rb") as f:
        pos, buf, complete = size, b"", None
        while True:
            if complete is None:
                i = buf.rfind(b"\n")
                if i >= 0:
                    complete = pos + i + 1
            if complete is not None:
                lines = buf[:complete - pos].split(b"\n")[:-1]
                if pos > 0:
                    lines = lines[1:]                          # the first may have begun before what was read
                for line in reversed(lines):
                    if not line.strip():
                        continue
                    try:
                        rec = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(rec, dict) and isinstance(rec.get("seq"), int) and isinstance(rec.get("h"), str):
                        return rec, complete
            if pos == 0:
                return None, complete or 0
            step = min(TAIL_CHUNK, pos)
            pos -= step
            f.seek(pos)
            buf = f.read(step) + buf


def move_log(src, dest) -> None:
    """A log moved with its index and its closed parts (the archive, the long retention): the log first, then its
    parts, into any already beside `dest`. A log whose file is gone while its parts are not (a move a stop cut short
    after the log, or an owner process stopped between a day's close and its new file: EventLog._rotate_now) has its
    parts moved, and an empty log made at `dest` when none is there, so the pair is whole. The index only as best it
    can (a log without an index is read from its start). FileNotFoundError when there is neither log nor parts;
    OSError when the parts cannot be moved (review of a70adbf, finding 4: that error was dropped, and the parts then
    went with the sandbox's directory)."""
    src, dest = pathlib.Path(src), pathlib.Path(dest)
    parts = parts_dir(src)
    has_parts = parts.is_dir()
    if src.exists() or not has_parts:
        os.replace(src, dest)
        try:
            os.replace(f"{src}{INDEX_SUFFIX}", f"{dest}{INDEX_SUFFIX}")
        except OSError:
            pass
    elif not dest.exists():
        with open(dest, "ab"):
            pass
    if has_parts:
        _move_parts(parts, parts_dir(dest))


def _move_parts(src: pathlib.Path, dest: pathlib.Path) -> None:
    """A parts directory moved whole, or file by file into one already there (a move cut short before)."""
    try:
        os.rename(src, dest)
        return
    except OSError:
        if not dest.is_dir():
            raise
    for name in os.listdir(src):
        os.replace(src / name, dest / name)
    os.rmdir(src)


# -- a no-end sandbox's live log in parts (decision D21's default, proposal P39) ----------------------------------------
# With parts on (EventLog.enable_parts: a sandbox with no end), the owner process closes its live log at each UTC day
# and starts a new one; the closed parts go to <log without .jsonl>.parts/ (events.parts/ beside a live events.jsonl,
# <id>.events.parts/ beside an archived one), named by their first and last seq. A full part whose day ended more than
# the full days ago is replaced by ONE record, its summary (kind log.summarised, summary "part": hourly buckets of its
# records, as summarise's hour mode); the summaries older than the keep days are merged into ONE record (kind
# log.trimmed, summary "trimmed"), at most one, always first. Both keep the hash chain whole: such a record's `prev`
# is what the first record it stands for had, and its `data.head` the hash of the last one, which the record after it
# names as its `prev` (Chain). Its `seq` is the last seq it stands for, so reads by `since` stay in order. Its own hash
# is named by a later record: the `log.parts_aged` record the run that made it appended before it replaced anything,
# or, once that record's own day is summarised, that day's summary (`data.named`); a log with one that no record names
# fails the check (Chain.finish; review of a70adbf, finding 3).
PARTS_SUFFIX = ".parts"
PART_FULL, PART_SUMMARY, PART_TRIMMED = ".jsonl", ".summary.jsonl", ".trimmed.jsonl"


def parts_dir(log_path) -> pathlib.Path:
    p = str(log_path)
    return pathlib.Path((p[:-len(".jsonl")] if p.endswith(".jsonl") else p) + PARTS_SUFFIX)


@dataclasses.dataclass(frozen=True)
class Part:
    first: int
    last: int
    kind: str                       # full, summary or trimmed
    path: pathlib.Path


def _part_name(first: int, last: int, suffix: str) -> str:
    return f"{first:012d}-{last:012d}{suffix}"


def _part_of(directory, name: str) -> Optional[Part]:
    """The part a file name in a parts directory stands for; None for any other name (an index, a half-written one)."""
    for suffix, kind in ((PART_TRIMMED, "trimmed"), (PART_SUMMARY, "summary"), (PART_FULL, "full")):
        if name.endswith(suffix):
            stem = name[:-len(suffix)]
            break
    else:
        return None
    a, sep, b = stem.partition("-")
    if not (sep and a.isdigit() and b.isdigit()):
        return None
    return Part(int(a), int(b), kind, pathlib.Path(directory) / name)


def list_parts(directory) -> list[Part]:
    """The closed parts in `directory`, in seq order. A summary beside the full part it stands for (a summarising
    stopped before it removed that) and parts a trimmed record already covers (a trim stopped half way) are left out."""
    try:
        names = os.listdir(directory)
    except (FileNotFoundError, NotADirectoryError):
        return []
    rank = {"trimmed": 3, "summary": 2, "full": 1}
    by_range: dict[tuple[int, int], Part] = {}
    for name in names:
        part = _part_of(directory, name)
        if part is None:
            continue
        held = by_range.get((part.first, part.last))
        if held is None or rank[part.kind] > rank[held.kind]:
            by_range[(part.first, part.last)] = part
    parts = sorted(by_range.values(), key=lambda x: (x.first, -rank[x.kind]))
    trimmed = [x for x in parts if x.kind == "trimmed"]
    if trimmed:
        top = max(trimmed, key=lambda x: x.last)
        parts = [top] + [x for x in parts if x.first > top.last]
    return parts


def _leftover_parts(directory) -> list[pathlib.Path]:
    """What a stopped aging run left in `directory` that list_parts leaves out: a full part beside its summary (a
    summarising stopped before it removed it), parts and summaries a trimmed record covers whole (a trim stopped half
    way), an index whose part is gone or one of these, and a record half written (`.<name>.tmp`). What they hold is in
    what is listed, or was never part of it; retain_parts removes them (review of a70adbf, finding 5: the full part was
    kept, content and all, for the sandbox's life). A part a trimmed record covers only in part is not one."""
    try:
        names = os.listdir(directory)
    except (FileNotFoundError, NotADirectoryError):
        return []
    listed = {x.path.name for x in list_parts(directory)}
    covers = [x for x in list_parts(directory) if x.kind != "full"]
    out: list[pathlib.Path] = []
    gone: set[str] = set()
    for name in names:
        part = _part_of(directory, name)
        if part is None or name in listed:
            continue
        if any(c.first <= part.first and part.last <= c.last for c in covers):
            out.append(part.path)
            gone.add(name)
    for name in names:
        if name.startswith(".") and name.endswith(".tmp"):
            out.append(pathlib.Path(directory) / name)
        elif name.endswith(INDEX_SUFFIX):
            of = name[:-len(INDEX_SUFFIX)]
            if of in gone or of not in names:
                out.append(pathlib.Path(directory) / name)
    return out


def _first_line(path, missing_ok: bool = True) -> Optional[dict[str, Any]]:
    try:
        with open(path, "rb") as f:
            line = f.readline()
    except FileNotFoundError:
        if missing_ok:
            return None
        raise
    try:
        rec = json.loads(line) if line.endswith(b"\n") else None
    except ValueError:
        return None
    return rec if isinstance(rec, dict) else None


def _part_out(part: Part) -> tuple[int, str]:
    """(last seq, outgoing hash) of a closed part: what the record after it continues from."""
    if part.kind == "full":
        last, _ = _last_record(str(part.path), os.path.getsize(part.path))
        return (last["seq"], last["h"]) if last else (part.last, GENESIS)
    rec = _first_line(part.path) or {}
    return part.last, str((rec.get("data") or {}).get("head") or GENESIS)


def _read_parts(parts: list[Part], since_seq: int, limit: int) -> list[dict[str, Any]]:
    """Records after `since_seq` from `parts`. FileNotFoundError when one of them is gone (replaced while it was read:
    the caller lists them again; review of a70adbf, finding 7: a summary gone was skipped in silence)."""
    out: list[dict[str, Any]] = []
    for part in parts:
        if len(out) >= limit:
            break
        if part.last <= since_seq:
            continue
        if part.kind == "full":
            out += read_log(part.path, since_seq, limit - len(out), with_parts=False)
        else:
            rec = _first_line(part.path, missing_ok=False)
            if rec is not None and isinstance(rec.get("seq"), int) and rec["seq"] > since_seq:
                out.append(rec)
    return out


def _log_lines(path) -> Iterator[bytes]:
    """The lines of a log, its closed parts first (summarise, claim_project)."""
    for part in list_parts(parts_dir(path)):
        with open(part.path, "rb") as f:
            yield from f
    try:
        f = open(path, "rb")
    except FileNotFoundError:
        return
    with f:
        yield from f


def iter_log(path) -> Iterator[dict[str, Any]]:
    """Every record of a log, its closed parts first (verify, summarise, an export): whole-log work only."""
    for part in list_parts(parts_dir(path)):
        yield from iter_records(str(part.path))
    if os.path.exists(path):
        yield from iter_records(str(path))


class EventLog:
    def __init__(self, path: str, sandbox_id: str, fsync_every: int = 0):
        self.path = path
        self.sandbox_id = sandbox_id
        self.fsync_every = fsync_every
        self._lock = threading.Lock()
        self._seq = 0
        self._prev = GENESIS
        self._since_sync = 0
        self._size = 0                       # bytes of whole records written
        self._index: list[tuple[int, int]] = []
        self._indexed_at = 0                 # offset of the last index line (0: the start)
        self._dropped = 0                    # bytes of an unfinished last line the reopen cut off
        # closed parts (a sandbox with no end, P39): the directory, the parts in it, whether the log is closed at each
        # UTC day, and the current file's first seq and UTC day (None while it holds no record)
        self._parts_dir = parts_dir(path)
        self._parts: list[Part] = []
        self._rotate = False
        self._part_first: Optional[int] = None
        self._part_day: Optional[int] = None
        self._retain_lock = threading.Lock()  # one aging run at a time (retain_parts); close() waits for one
        self._closed = False
        self._now_ns = time.time_ns           # the clock records are stamped with (tests move it)
        self._recover()
        self._f = open(path, "ab")
        self._ix = None                      # opened at the first index line: a log under INDEX_EVERY_BYTES has none
        if self._dropped:
            self.append("engine", "log.tail_dropped", {"bytes": self._dropped})

    def _recover(self) -> None:
        """An existing log continued (an owner process that starts again): its last record's seq and hash from its last
        line, its index from `<path>.idx`, and its closed parts; a current file still empty continues from the last
        part. A last line never finished (its writer stopped in the middle of it) is cut off, so the next record starts
        a line of its own; that record is not in the chain, and log.tail_dropped says how many bytes went."""
        self._parts = list_parts(self._parts_dir)
        if self._parts:
            self._seq, self._prev = _part_out(self._parts[-1])
        if not os.path.exists(self.path):
            try:
                os.unlink(self.path + INDEX_SUFFIX)            # of an older log of the same name
            except FileNotFoundError:
                pass
            return
        size = os.path.getsize(self.path)
        last, end = _last_record(self.path, size)
        if end < size:
            os.truncate(self.path, end)
            self._dropped = size - end
        self._size = end
        if last is not None:
            self._seq = last["seq"]
            self._prev = last["h"]
            first = _first_line(self.path)
            if first is not None and isinstance(first.get("seq"), int) and isinstance(first.get("t_ns"), int):
                self._part_first, self._part_day = first["seq"], first["t_ns"] // DAY_NS
        self._index = load_index(self.path, end)
        self._indexed_at = self._index[-1][1] if self._index else 0
        kept = b"".join(f"{s} {o}\n".encode() for s, o in self._index)
        try:
            with open(self.path + INDEX_SUFFIX, "rb") as f:
                same = f.read() == kept
        except FileNotFoundError:
            same = not kept
        if not same:
            # only its sound part stays (a line past a cut tail, a half-written or bad line goes), so the lines appended
            # from now on follow it and the next reopen keeps them too
            if not kept:
                os.unlink(self.path + INDEX_SUFFIX)
            else:
                tmp = self.path + INDEX_SUFFIX + ".tmp"
                with open(tmp, "wb") as f:
                    f.write(kept)
                os.replace(tmp, self.path + INDEX_SUFFIX)

    @property
    def last_seq(self) -> int:
        return self._seq

    @property
    def parts_on(self) -> bool:
        return self._rotate

    def enable_parts(self) -> None:
        """From now on the log is closed at each UTC day into a part of its own (a sandbox with no end, P39)."""
        with self._lock:
            self._rotate = True

    def _rotate_now(self) -> None:
        """Under self._lock: the current file closed as a part, and a new one begun (the chain goes on)."""
        assert self._part_first is not None
        self._f.flush()
        self._f.close()
        if self._ix is not None:
            self._ix.close()
            self._ix = None
        self._parts_dir.mkdir(exist_ok=True)
        dest = self._parts_dir / _part_name(self._part_first, self._seq, PART_FULL)
        os.replace(self.path, dest)
        try:
            os.replace(self.path + INDEX_SUFFIX, f"{dest}{INDEX_SUFFIX}")
        except FileNotFoundError:
            pass
        self._parts.append(Part(self._part_first, self._seq, "full", dest))
        self._f = open(self.path, "ab")
        self._size, self._index, self._indexed_at = 0, [], 0
        self._part_first = self._part_day = None

    def append(self, source: str, kind: str, data: Optional[dict[str, Any]] = None, trust: str = "host",
               take: Optional[Callable[[], tuple[dict[str, Any], Callable[[dict[str, Any]], None]]]] = None
               ) -> dict[str, Any]:
        """The record, written and chained; raises when it could not be written, with nothing of it kept (its seq is
        the next record's, and a line it began is cut off, so the chain goes on unbroken).

        `take`: called under this log's lock before the record is made; it answers fields for the record's data (a
        number it takes, docs/direct-pause-resume.md section 9: a direct call's `n`) and a commit, called under the
        same lock once the record is written, with the record. A number taken that way is kept only when its record
        was written, so the numbers a log holds have no gap of their own making."""
        with self._lock:
            if self._closed:
                # a destroy or a save closed it (its file may be archived already): nothing is written, cut or opened
                # at its path again (release review of 5 Dec 2026, should-fix 1: a failed write reopened it)
                raise ValueError(f"the event log {self.path} is closed")
            t_ns = self._now_ns()
            if self._rotate and self._part_first is not None and t_ns // DAY_NS > (self._part_day or 0):
                self._rotate_now()
            commit: Optional[Callable[[dict[str, Any]], None]] = None
            if take is not None:
                extra, commit = take()
                data = {**(data or {}), **extra}
            self._seq += 1
            rec = {
                "seq": self._seq,
                "t_ns": t_ns,
                "mono_ns": time.monotonic_ns(),
                "sandbox_id": self.sandbox_id,
                "source": source,
                "kind": kind,
                "trust": trust,
                "data": data or {},
                "prev": self._prev,
            }
            rec["h"] = _digest(rec)
            line = (json.dumps(rec, separators=(",", ":")) + "\n").encode()
            if self._size - self._indexed_at >= INDEX_EVERY_BYTES:
                # before the record: an index line whose record never got written points at the end, and the reopen
                # drops it (load_index keeps offsets inside the log only)
                if self._ix is None:
                    self._ix = open(self.path + INDEX_SUFFIX, "ab")
                self._ix.write(f"{self._seq} {self._size}\n".encode())
                self._ix.flush()
                self._index.append((self._seq, self._size))
                self._indexed_at = self._size
            try:
                self._f.write(line)
                self._f.flush()
            except BaseException:
                # not written (a full disk, a closed file): its seq is the next record's, and what of its line reached
                # the file is cut off, so the chain the next record continues has no hole (verify() wants every seq)
                self._seq -= 1
                self._cut_to_size()
                raise
            self._size += len(line)
            self._prev = rec["h"]
            if self._part_first is None:
                self._part_first, self._part_day = self._seq, t_ns // DAY_NS
            if commit is not None:
                commit(rec)
            if self.fsync_every:
                self._since_sync += 1
                if self._since_sync >= self.fsync_every:
                    os.fsync(self._f.fileno())
                    self._since_sync = 0
            return rec

    def _cut_to_size(self) -> None:
        """Under self._lock, after a record that could not be written: the file back to its whole records (a line
        begun in the buffer or on disk dropped) and opened again for the next one. Best effort: a file that cannot be
        opened again leaves the log failing every append, as it would have anyway."""
        try:
            self._f.close()
        except Exception:  # noqa: BLE001 - its buffer held the unwritten line; the truncate below drops what landed
            pass
        try:
            os.truncate(self.path, self._size)
        except OSError:
            pass
        try:
            self._f = open(self.path, "ab")
        except OSError:
            pass

    READ_TRIES = 10

    def read(self, since_seq: int = 0, limit: int = 1000) -> list[dict[str, Any]]:
        """Up to `limit` records after `since_seq`: from the closed parts first (a part's summary or the trimmed record as
        one record), then the current file from the index line before them, at most INDEX_EVERY_BYTES and the records
        returned, never the log from its first line. The current file is opened with the snapshot of the parts, so a
        day's close meanwhile (a rename) changes nothing this read returns (review of a70adbf, finding 1: the records of
        the day just closed were skipped). A part replaced while it is read makes the read start again from the new
        list; one that keeps losing that race raises OSError rather than answer short (finding 7)."""
        if limit <= 0:
            return []
        for _ in range(self.READ_TRIES):
            with self._lock:
                parts = list(self._parts)
                index = list(self._index)
                end = self._size
                first = self._part_first
                f = open(self.path, "rb")
            try:
                out: list[dict[str, Any]] = []
                if parts and (first is None or since_seq + 1 < first):
                    out = _read_parts(parts, since_seq, limit)
                if len(out) >= limit:
                    return out
                after = out[-1]["seq"] if out else since_seq
                return out + read_records(f, after, limit - len(out), start=_start_for(index, after), end=end)
            except FileNotFoundError:
                continue                     # replaced under the writer's lock: the next snapshot lists what did
            finally:
                f.close()
        raise OSError(errno.EAGAIN, "the event log's parts changed while it was read; read it again")

    def retain_parts(self, full_s: float, keep_s: float, now: Optional[float] = None) -> dict[str, int]:
        """The closed parts aged (P39): a full part whose UTC day ended more than `full_s` ago replaced by its summary,
        then the summaries whose day ended more than `keep_s` ago (0: never) merged into the one trimmed record. Off the
        writer's path and one run at a time (review of a70adbf, finding 8): the new records are made from closed files,
        named by hash in one `log.parts_aged` record appended to this log and synced, and only then written, each
        replacing what it stands for under the writer's lock (so the chain commits to them, finding 3, and a reader
        lists the new record as soon as the old file is gone, finding 7). What a stopped run left goes first (finding
        5). Returns {"summarised", "trimmed"}: parts replaced by their summaries, summaries merged."""
        now = time.time() if now is None else now
        out = {"summarised": 0, "trimmed": 0}
        with self._retain_lock:
            if self._closed:
                return out
            for path in _leftover_parts(self._parts_dir):
                path.unlink(missing_ok=True)
            parts = list_parts(self._parts_dir)
            made: dict[pathlib.Path, dict[str, Any]] = {}
            for part in parts:
                if part.kind != "full":
                    continue
                # by its newest record: a part closed only once its sandbox was named to have no end can span many days
                last, _ = _last_record(str(part.path), os.path.getsize(part.path))
                day = (last or {}).get("t_ns", 0) // DAY_NS
                if (day + 1) * DAY_S + full_s > now:
                    break                                   # parts are in seq order: the rest are newer
                made[part.path] = _part_summary(part, self.sandbox_id)
            old: list[tuple[Part, dict[str, Any]]] = []
            if keep_s > 0:
                for part in parts:
                    rec = made.get(part.path)
                    if rec is None:
                        if part.kind == "full":
                            break
                        rec = _first_line(part.path) or {}
                    if (rec.get("data") or {}).get("day_end_ns", 0) / 1e9 + keep_s > now:
                        break
                    old.append((part, rec))
            trimmed = None
            if len(old) > 1 or (old and old[0][0].kind != "trimmed"):
                trimmed = _trimmed_record([r for _, r in old], self.sandbox_id)
                out["trimmed"] = sum(1 for p, _ in old if p.kind != "trimmed")
            out["summarised"] = len(made)
            if not made and trimmed is None:
                return out
            new = list(made.values()) + ([trimmed] if trimmed is not None else [])
            self.append("engine", "log.parts_aged", {
                **out, "records": [{"first_seq": r["data"]["first_seq"], "seq": r["seq"], "h": r["h"]} for r in new]})
            with self._lock:
                self._f.flush()
                os.fsync(self._f.fileno())           # the names on disk before anything they name replaces a part
            now_at: dict[tuple[int, int], pathlib.Path] = {}
            for part in parts:
                rec = made.get(part.path)
                if rec is None:
                    continue
                dest = part.path.with_name(_part_name(part.first, part.last, PART_SUMMARY))
                _write_whole(dest, rec)
                with self._lock:
                    part.path.unlink(missing_ok=True)
                    pathlib.Path(f"{part.path}{INDEX_SUFFIX}").unlink(missing_ok=True)
                    self._parts = [Part(x.first, x.last, "summary", dest) if x.path == part.path else x
                                   for x in self._parts]
                now_at[(part.first, part.last)] = dest
            if trimmed is not None:
                first, last = old[0][0].first, old[-1][0].last
                dest = self._parts_dir / _part_name(first, last, PART_TRIMMED)
                _write_whole(dest, trimmed)
                with self._lock:
                    for part, _ in old:
                        path = now_at.get((part.first, part.last), part.path)
                        if path != dest:
                            path.unlink(missing_ok=True)
                    self._parts = [Part(first, last, "trimmed", dest)] + [x for x in self._parts if x.first > last]
            with self._lock:
                self._parts = list_parts(self._parts_dir)
        return out

    def close(self) -> None:
        """Waits for an aging run under way (retain_parts); none starts after it. Closing again changes nothing."""
        with self._retain_lock:
            with self._lock:
                if self._closed:
                    return
                self._closed = True
                self._f.flush()
                os.fsync(self._f.fileno())
                self._f.close()
                if self._ix is not None:
                    self._ix.close()


def _write_whole(path: pathlib.Path, rec: dict[str, Any]) -> None:
    """One record as a file of its own, written whole and renamed into place, its name on disk before the caller
    removes what it replaces."""
    tmp = path.with_name(f".{path.name}.tmp")
    with open(tmp, "w") as f:
        f.write(json.dumps(rec, separators=(",", ":")) + "\n")
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)
    _fsync_dir(path.parent)


def _fsync_dir(path) -> None:
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def _is_claim(rec: dict[str, Any]) -> bool:
    """The host's claim record (the API's claim and a cold create's both write it); a guest event of that name is not."""
    return rec.get("kind") == "sandbox.claim" and rec.get("source") == "api" and rec.get("trust") == "host"


def _claim_owner(rec: dict[str, Any]) -> Optional[str]:
    """`owner.project_id` of a claim record's data."""
    data = rec.get("data")
    owner = data.get("owner") if isinstance(data, dict) else None
    project = owner.get("project_id") if isinstance(owner, dict) else None
    return str(project) if project else None


def _part_summary(part: Part, sandbox_id: str) -> dict[str, Any]:
    """The summary of a closed full part, one record: kind log.summarised, summary "part", seq the part's last, t_ns
    its first UTC day's start, data the hourly buckets of its records (summarise's hour mode: count, first and last
    seq, the sums of the sizes and durations the host measured; no content), how many records it had, whether its own
    chain verified from the seq its name begins with to the one it ends with (and the first bad seq), `head` (its last
    record's hash), `claim_project` when its sandbox's claim is in it (so claim_project, and with it the long retention,
    still finds the project: review of a70adbf, finding 2), and `named`, the hashes its `log.parts_aged` records named
    (their commitments go on in it). Its `prev` is what the part's first record had. The same part makes the same
    record, so a run stopped after it named this record's hash makes it again as named."""
    expect, prev_src, bad, n, unreadable = part.first, None, None, 0, 0
    first_prev, day, last_day, head, project = None, None, None, None, None
    named: set[str] = set()
    hours: dict[tuple, dict[str, Any]] = {}
    with open(part.path, "rb") as f:
        for line in f:
            if not line.strip():
                continue
            try:
                rec = json.loads(line)
            except ValueError:
                rec = None
            if not (isinstance(rec, dict) and _int(rec.get("seq")) and _int(rec.get("t_ns"))):
                unreadable += 1
                bad = expect if bad is None else bad
                continue
            n += 1
            if bad is None and (rec["seq"] != expect or (first_prev is not None and rec.get("prev") != prev_src)
                                or rec.get("h") != _digest(rec)):
                bad = rec["seq"]
            if first_prev is None:
                first_prev, day = rec.get("prev"), rec["t_ns"] // DAY_NS
            prev_src, expect = rec.get("h"), rec["seq"] + 1
            head = rec.get("h") if isinstance(rec.get("h"), str) else head
            last_day = rec["t_ns"] // DAY_NS
            if rec.get("kind") == "log.parts_aged" and rec.get("source") == "engine" and rec.get("trust") == "host":
                for item in (rec.get("data") or {}).get("records") or []:
                    if isinstance(item, dict) and isinstance(item.get("h"), str):
                        named.add(item["h"])
            if project is None and _is_claim(rec):
                project = _claim_owner(rec)
            source, kind, trust, data = _summary_fields(rec)
            _bucket(hours, HOUR_NS, rec["seq"], rec["t_ns"], source, kind, trust, data)
    if bad is None and expect != part.last + 1:
        bad = expect if expect <= part.last else part.last     # its last record is not the one its name says
    day = day if day is not None else 0
    last_day = last_day if last_day is not None else day
    buckets = sorted(hours.values(), key=lambda b: (b["t_ns"], b["data"]["first_seq"]))
    data: dict[str, Any] = {
        "mode": "hour", "first_seq": part.first, "last_seq": part.last, "records": n, "verified": bad is None,
        "first_bad_seq": bad, "unreadable_lines": unreadable, "head": head, "day_end_ns": (last_day + 1) * DAY_NS,
        "buckets": [{"t_ns": b["t_ns"], "source": b["source"], "kind": b["kind"], "trust": b["trust"], **b["data"]}
                    for b in buckets]}
    if project:
        data["claim_project"] = project
    if named:
        data["named"] = sorted(named)
    rec = {"seq": part.last, "t_ns": day * DAY_NS, "sandbox_id": sandbox_id, "source": "engine",
           "kind": "log.summarised", "trust": "host", "data": data, "summary": "part", "prev": first_prev or GENESIS}
    rec["h"] = _digest(rec)
    return rec


def _trimmed_record(recs: list[dict[str, Any]], sandbox_id: str) -> dict[str, Any]:
    """The oldest summaries (and the trimmed record before them, if any), in order, merged into one record: kind
    log.trimmed, summary "trimmed", seq the last they stood for, data their seq range, how many records and parts they
    stood for, `head` (the hash the next record names), `claim_project` when one of them had it, and whether they held
    together: each its own hash, each beginning where the one before ended and naming its `head` as its `prev`, none
    saying its own check failed (review of a70adbf, finding 3: a summary deleted before a trim was spanned in silence,
    and the gap no longer showed). Its `prev` is what the first of them had."""
    bad = None
    expect_first: Optional[int] = None
    expect_prev: Any = None
    records = parts = 0
    project = None
    own: set[str] = set()
    named: set[str] = set()
    for r in recs:
        d = r.get("data") if isinstance(r.get("data"), dict) else {}
        first, last = d.get("first_seq"), d.get("last_seq")
        shape = (r.get("summary") in ("part", "trimmed") and _int(first) and _int(last) and r.get("seq") == last
                 and r.get("h") == _digest(r))
        linked = expect_first is None or (first == expect_first and r.get("prev") == expect_prev)
        if bad is None and not (shape and linked and d.get("verified") is not False):
            fb = d.get("first_bad_seq")
            bad = fb if (shape and linked and _int(fb)) else (first if _int(first) else r.get("seq"))
        expect_first = last + 1 if _int(last) else expect_first
        expect_prev = d.get("head")
        records += d["records"] if _int(d.get("records")) else 0
        parts += d["parts"] if _int(d.get("parts")) else 1
        project = project or d.get("claim_project")
        if isinstance(r.get("h"), str):
            own.add(r["h"])
        named.update(x for x in d.get("named") or [] if isinstance(x, str))
    fd = recs[0].get("data") or {}
    ld = recs[-1].get("data") or {}
    data: dict[str, Any] = {
        "first_seq": fd.get("first_seq"), "last_seq": ld.get("last_seq"), "records": records, "parts": parts,
        "verified": bad is None, "first_bad_seq": bad, "head": ld.get("head"), "day_end_ns": ld.get("day_end_ns")}
    if project:
        data["claim_project"] = project
    if named - own:
        data["named"] = sorted(named - own)
    rec = {"seq": ld.get("last_seq"), "t_ns": int(recs[-1].get("t_ns") or 0), "sandbox_id": sandbox_id,
           "source": "engine", "kind": "log.trimmed", "trust": "host", "data": data, "summary": "trimmed",
           "prev": recs[0].get("prev") or GENESIS}
    rec["h"] = _digest(rec)
    return rec


def iter_records(path: str) -> Iterator[dict[str, Any]]:
    """Every record of a log file from its first line (verify, summarise): whole-log work only."""
    with open(path, "rb") as f:
        for line in f:
            if line.strip():
                yield json.loads(line)


class Chain:
    """The check of order and hash chain, one record at a time (verify(), and the CLI's export as records arrive), and
    finish() at the log's end.

    A summary (summarise(): every record has `summary`) has a chain of its own from GENESIS, over the records as
    summarised. In "event" mode its seqs are the full log's: they rise, and skip a line the full log could not give.
    Its last record, `log.summarised`, says what the full log's own check found when it was summarised.

    A part's summary or the trimmed record of a live log in parts (P39: `summary` "part" or "trimmed") stands for the
    records from its `data.first_seq` to its seq: it must come where the first of them would, its `prev` what that one
    had, and the record after it continues from its `data.head`. It fails when it says the records it stands for did
    not verify (`data.verified` false), and finish() fails a log in which no later record names its own hash (a
    `log.parts_aged` record, or a later summary's `data.named`): one edited and hashed again is named by nobody
    (review of a70adbf, finding 3). A pager that read some of the records such a record stands for before it was made
    gets it next: it is taken as standing for the rest of them (its `prev` cannot be checked against what was read),
    and `resumed` lists it (finding 7)."""

    def __init__(self) -> None:
        self.prev = GENESIS
        self.expect = 1
        self.last = 0
        self.bad: Optional[int] = None       # the first bad record's seq
        self.pending: dict[str, int] = {}    # a part's summary's or trimmed record's own hash -> its seq, until named
        self.resumed: list[int] = []

    def _fail(self, seq: Any) -> None:
        if self.bad is None:
            self.bad = seq

    def add(self, rec: dict[str, Any]) -> bool:
        seq = rec.get("seq")
        if rec.get("summary") in ("part", "trimmed"):
            d = rec.get("data") if isinstance(rec.get("data"), dict) else {}
            first, last = d.get("first_seq"), d.get("last_seq")
            shape = (_int(first) and _int(last) and _int(seq) and seq == last and first <= last
                     and rec.get("h") == _digest(rec))
            if shape and first < self.expect <= last and self.last >= first:
                linked = True                    # made while this log was paged: it stands for the rest
                self.resumed.append(seq)
            else:
                linked = first == self.expect and rec.get("prev") == self.prev
            ok = bool(shape and linked and d.get("verified") is not False)
            if not ok:
                fb = d.get("first_bad_seq")
                self._fail(fb if (shape and linked and _int(fb)) else (seq if _int(seq) else self.expect))
            if shape:
                self.pending[rec["h"]] = seq
            for x in d.get("named") or []:
                if isinstance(x, str):
                    self.pending.pop(x, None)
            self.prev = d.get("head")
            self.expect = (last if _int(last) else self.expect) + 1
            self.last = seq if _int(seq) else self.last
            return ok
        if "summary" in rec:
            in_order = isinstance(seq, int) and not isinstance(seq, bool) and seq > self.last
        else:
            in_order = seq == self.expect
        ok = in_order and rec.get("prev") == self.prev and rec.get("h") == _digest(rec)
        if not ok:
            self._fail(rec.get("seq", self.expect))
        elif rec.get("kind") == "log.parts_aged" and rec.get("source") == "engine" and rec.get("trust") == "host":
            for item in (rec.get("data") or {}).get("records") or []:
                if isinstance(item, dict) and isinstance(item.get("h"), str):
                    self.pending.pop(item["h"], None)
        self.prev, self.expect = rec.get("h"), self.expect + 1
        if isinstance(seq, int):
            self.last = seq
        return ok

    def finish(self) -> bool:
        """At the log's end: a part's summary or trimmed record that no later record named fails it. True when all held."""
        if self.pending:
            self._fail(min(self.pending.values()))
        return self.bad is None


def verify(path: str) -> tuple[bool, Optional[int], int]:
    """Check order and the hash chain (Chain), across a log's closed parts and the log. Returns (ok, first bad seq or
    None, records checked)."""
    chain = Chain()
    n = 0
    for rec in iter_log(path):
        n += 1
        if not chain.add(rec):
            return False, chain.bad, n
    if not chain.finish():
        return False, chain.bad, n
    return True, None, n


# -- archives of destroyed sandboxes -------------------------------------------------------------------------------
# A destroyed sandbox's log is kept for [agent] events_retention_hours under <sandboxes>/archive/<UTC day>/. They used
# to sit next to the live sandboxes' directories, so every scan the agent makes of that directory (dead() on each
# report, every 10 s) grew with each deleted sandbox: 6472 entries after 37 minutes of the 2026-11-07 soak, about
# 800,000 at that rate within the retention. One directory per day keeps those scans small and lets pruning drop
# whole days.
ARCHIVE_DIR = "archive"
# The long retention ([agent] long_retention_projects): such a sandbox's log moves to <sandboxes>/archive-long/<UTC
# day>/ at its destroy, is kept there in full for long_retention_full_days, then replaced by its summary
# (<id>.summary.jsonl, summarise()), which is deleted after long_retention_days. A root of its own: pruning stays
# whole-day in both, and prune_archives (events_retention_hours) never reaches these logs.
LONG_ARCHIVE_DIR = "archive-long"
FULL_SUFFIX = ".events.jsonl"
SUMMARY_SUFFIX = ".summary.jsonl"
LOG_PARTS_SUFFIX = FULL_SUFFIX[:-len(".jsonl")] + PARTS_SUFFIX       # <id>.events.parts, beside <id>.events.jsonl


def archive_path(sandboxes_dir, sandbox_id: str, when: Optional[float] = None):
    """Where to keep the log of `sandbox_id`, destroyed now (or at `when`); makes the day's directory."""
    import pathlib

    day = time.strftime("%Y-%m-%d", time.gmtime(time.time() if when is None else when))
    d = pathlib.Path(sandboxes_dir) / ARCHIVE_DIR / day
    d.mkdir(parents=True, exist_ok=True)
    return d / f"{sandbox_id}.events.jsonl"


def find_archive(sandboxes_dir, sandbox_id: str):
    """The archived log of `sandbox_id`: the flat layout written before 2026-11-07, then ARCHIVE_DIR, then
    LONG_ARCHIVE_DIR (the full log, else its summary), newest day first. None when there is none.

    A log moves from ARCHIVE_DIR to LONG_ARCHIVE_DIR, and a summary replaces a full log, while readers look: a path
    found here can be gone when it is opened (FileNotFoundError), and looking again finds where it went."""
    import pathlib

    root = pathlib.Path(sandboxes_dir)
    flat = root / f"{sandbox_id}{FULL_SUFFIX}"
    if flat.exists():
        return flat
    for base, suffixes in ((root / ARCHIVE_DIR, (FULL_SUFFIX,)),
                           (root / LONG_ARCHIVE_DIR, (FULL_SUFFIX, SUMMARY_SUFFIX))):
        try:
            days = sorted(os.listdir(base), reverse=True)
        except FileNotFoundError:
            continue
        for day in days:
            for suffix in suffixes:
                p = base / day / f"{sandbox_id}{suffix}"
                if p.exists():
                    return p
    return None


def prune_archives(sandboxes_dir, retention_s: float, now: Optional[float] = None) -> int:
    """Remove the archive days that ended more than `retention_s` ago (whole directories, no per-file scan); a log
    is kept at least `retention_s` and at most a day longer. Returns the number of logs removed."""
    import pathlib
    import shutil

    now = time.time() if now is None else now
    root = pathlib.Path(sandboxes_dir) / ARCHIVE_DIR
    try:
        days = os.listdir(root)
    except FileNotFoundError:
        return 0
    removed = 0
    for day in days:
        try:
            start = time.mktime(time.strptime(day, "%Y-%m-%d")) - time.timezone   # UTC midnight of that day
        except ValueError:
            continue                                                          # not ours
        if start + 86400 + retention_s < now:
            removed += sum(1 for x in os.listdir(root / day) if x.endswith(FULL_SUFFIX))
            shutil.rmtree(root / day, ignore_errors=True)
    return removed


# -- the long retention ----------------------------------------------------------------------------------------------
DAY_S = 86400
_CLAIM = b'"kind":"sandbox.claim"'          # as append() writes it (separators without spaces)
# A day directory changed this recently is scanned again at the next run, whatever its mtime then: a change in the
# same tick of the filesystem's clock as the scan's look leaves the mtime as it was (ext4 stamps with a coarse clock)
_SETTLED_S = 2.0


def _utc_day_start(day: str) -> Optional[float]:
    """UTC midnight of a <UTC day> directory's name; None for anything else (not ours)."""
    import calendar

    try:
        return float(calendar.timegm(time.strptime(day, "%Y-%m-%d")))
    except ValueError:
        return None


_CLAIM_KEPT = b'"claim_project":'          # a part's summary or the trimmed record that stands for the claim (P39)


def claim_project(path) -> Optional[str]:
    """The project the sandbox was claimed for: `owner.project_id` of its host-stamped `sandbox.claim` record (the
    API's claim and a cold create's both write it, before anything of the owner's runs), or, once the part that held it
    is summarised (a sandbox with no end, P39), the `claim_project` its summary or the trimmed record kept (review of
    a70adbf, finding 2). None for a VM never claimed (a warm VM), and for a log gone meanwhile; raises OSError when it
    cannot be read. A guest event that calls itself sandbox.claim is no host record."""
    if not os.path.exists(path):
        return None
    for line in _log_lines(path):                      # its closed parts first: the claim is in its first one
        if _CLAIM not in line and _CLAIM_KEPT not in line:
            continue
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if not isinstance(rec, dict):
            continue
        if _is_claim(rec):
            return _claim_owner(rec)
        if rec.get("summary") in ("part", "trimmed") and rec.get("source") == "engine" and rec.get("trust") == "host":
            project = (rec.get("data") or {}).get("claim_project")
            if project:
                return str(project)
    return None


def _move_long(root, path):
    """`path` (ARCHIVE_DIR/<day>/<id>.events.jsonl) to LONG_ARCHIVE_DIR/<day>/, the same UTC day: the new path, or
    None when it went meanwhile (pruned, or moved by another caller)."""
    dest = root / LONG_ARCHIVE_DIR / path.parent.name / path.name
    dest.parent.mkdir(parents=True, exist_ok=True)
    try:
        move_log(path, dest)
    except FileNotFoundError:
        return None
    return dest


def keep_long(sandboxes_dir, sandbox_id: str, projects) -> Optional[Any]:
    """At a sandbox's destroy (the agent's, once the log is archived): its log to LONG_ARCHIVE_DIR when it was
    claimed for one of `projects`. The new path, or None when it stays where it is."""
    import pathlib

    projects = {p for p in projects or () if p}
    if not projects:
        return None
    root = pathlib.Path(sandboxes_dir)
    base = root / ARCHIVE_DIR
    try:
        days = sorted(os.listdir(base), reverse=True)
    except FileNotFoundError:
        return None
    for day in days:
        p = base / day / f"{sandbox_id}{FULL_SUFFIX}"
        if p.exists():
            return _move_long(root, p) if claim_project(p) in projects else None
    return None


def route_long(sandboxes_dir, projects, seen: Optional[dict[str, int]] = None, now: Optional[float] = None,
               on_error=None) -> int:
    """keep_long for the logs of ARCHIVE_DIR's past UTC days (not today's, still being written): the agent's sweep
    at every run of the long retention. It moves what its destroy did not: the log of a sandbox its own rule or egress
    proxy ended (archived then, while its delete can come weeks later), logs archived before this release or before
    their project was listed, and any a stopped destroy left. Each log is read up to its claim (a VM never claimed:
    all of it).

    `seen` (the caller keeps it between runs): <day> -> the day directory's mtime when it was last read whole without
    an error; a day is read again only when it changed since (a file added or moved out). So each past day is read
    once after the agent starts and again after each change, within a run (600 s) of its end, long before
    events_retention_hours (168 h) prunes it; only a day already due for pruning when the agent starts can go
    before it is read. `on_error(path, exc)` is told of a log it could not read (that day is read again at the next
    run). Returns the number moved."""
    import pathlib

    projects = {p for p in projects or () if p}
    if not projects:
        return 0
    now = time.time() if now is None else now
    today = time.strftime("%Y-%m-%d", time.gmtime(now))
    root = pathlib.Path(sandboxes_dir)
    base = root / ARCHIVE_DIR
    try:
        days = sorted(os.listdir(base), reverse=True)
    except FileNotFoundError:
        return 0
    moved = 0
    for day in days:
        if day >= today or _utc_day_start(day) is None:
            continue
        d = base / day
        try:
            mtime = d.stat().st_mtime_ns
            if seen is not None and seen.get(day) == mtime:
                continue                                        # read whole since its last change
            names = os.listdir(d)
        except (FileNotFoundError, NotADirectoryError):
            continue                                            # pruned meanwhile
        failed = False
        for name in names:
            if name.endswith(LOG_PARTS_SUFFIX):
                # parts whose log went on to the long retention without them (a _move_long a stop cut short): to it
                # there (review of a70adbf, finding 4: they were pruned with this day)
                p = d / (name[:-len(LOG_PARTS_SUFFIX)] + FULL_SUFFIX)
                kept = root / LONG_ARCHIVE_DIR / day / p.name
                if not p.exists() and kept.exists():
                    try:
                        move_log(p, kept)
                    except OSError as e:
                        failed = True
                        if on_error is not None:
                            on_error(p, e)
                continue
            if not name.endswith(FULL_SUFFIX):
                continue
            p = d / name
            try:
                if claim_project(p) in projects and _move_long(root, p) is not None:
                    moved += 1
            except OSError as e:
                failed = True
                if on_error is not None:
                    on_error(p, e)
        if seen is not None:
            if failed or now - mtime / 1e9 < _SETTLED_S:
                seen.pop(day, None)
            else:
                seen[day] = mtime
    if seen is not None:
        for day in [k for k in seen if k not in days]:
            del seen[day]                                       # pruned
    return moved


# What a summary keeps of a host record's `data`: finite numbers (never strings, lists, objects or booleans) of at most
# SUMMARY_NUMBER_MAX under these keys only. Byte sizes and durations, as the records name them (sandredu/shim/core.py,
# sandredu/shim/egress.py), and the seq of the record a record answers (an exec.result's exec.request, an
# egress.close's egress.connect). Everything else goes: argv and command lines, output, paths, host names, addresses,
# ports, headers, owners, rules, reasons, errors, hashes. Not kept either, though named as sizes and durations: the
# numbers the guest itself reports (an exec's guest_duration_us, a grown disk's to_bytes), since a guest with root can
# write any number there, and a number of thousands of digits holds as much text. A guest record (trust guest) keeps
# no data at all.
SUMMARY_SIZE_KEYS = frozenset({"bytes", "bytes_up", "bytes_down", "in_bytes", "out_bytes", "stdout_bytes",
                               "stderr_bytes", "from_bytes", "want_bytes", "memory_mb"})
SUMMARY_DURATION_KEYS = frozenset({"duration_ms", "took_ms", "ms", "host_round_trip_ms", "waited_s", "idle_s"})
SUMMARY_REF_KEYS = frozenset({"seq", "request_seq"})
SUMMARY_NUMBER_MAX = 2**53          # far above any size or duration the host measures (8 PiB; 285,000 years in ms)
# The kinds the guest agent sends (guest/src/events.rs). Any other kind of a guest record is text the guest chose,
# kept as "guest.other". Host kinds are the engine's own names.
GUEST_KINDS = frozenset({"proc.exec", "proc.exit"})
# A summary has at most this many records and its last one: one per record of the full log ("event" mode, about 315
# bytes a record) while the full log has no more, else one per UTC hour, source and kind ("hour") while those are no
# more, else one per UTC day, source and kind ("day": a count, the first and last seq, the sums of the sizes and
# durations). So what is kept for two years stays within about 3.5 MB a sandbox.
SUMMARY_MAX_EVENTS = 10000
HOUR_NS = 3600 * 10**9
DAY_NS = 24 * HOUR_NS


def _number(v: Any) -> bool:
    """A finite int or float of at most SUMMARY_NUMBER_MAX: not a boolean, NaN or an infinity (a guest's answer can
    carry those, and strict JSON readers refuse them), and no number long enough to hold text."""
    import math

    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return False
    if isinstance(v, float) and not math.isfinite(v):
        return False
    return abs(v) <= SUMMARY_NUMBER_MAX


def _int(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def _summary_fields(rec: dict[str, Any]) -> tuple[str, str, str, dict[str, Any]]:
    """(source, kind, trust, data) of a record as a summary keeps them."""
    if rec.get("trust") != "host":
        kind = rec.get("kind")
        return "guest", (kind if kind in GUEST_KINDS else "guest.other"), "guest", {}
    data = rec.get("data")
    kept = {k: v for k, v in data.items()
            if k in SUMMARY_SIZE_KEYS or k in SUMMARY_DURATION_KEYS or k in SUMMARY_REF_KEYS
            if _number(v)} if isinstance(data, dict) else {}
    return str(rec.get("source"))[:16], str(rec.get("kind"))[:64], "host", kept


def _bucket(buckets: dict, width_ns: int, seq: int, t_ns: int, source: str, kind: str, trust: str,
            data: dict[str, Any]) -> None:
    """Count one record into its (UTC hour or day, source, kind) bucket: the count, the first and last seq, and the
    sums of its sizes and durations (not of its seq references)."""
    start = t_ns // width_ns * width_ns
    b = buckets.get((start, source, kind, trust))
    if b is None:
        b = buckets[(start, source, kind, trust)] = {"t_ns": start, "source": source, "kind": kind, "trust": trust,
                                                     "data": {"count": 0, "first_seq": seq}}
    b["data"]["count"] += 1
    b["data"]["last_seq"] = seq
    for k, v in data.items():
        if k not in SUMMARY_REF_KEYS:
            b["data"][k] = round(b["data"].get(k, 0) + v, 3)


def _merge_bucket(buckets: dict, width_ns: int, b: Any) -> None:
    """A bucket of a part's summary (an hour's count, seqs and sums) counted into its UTC hour or day bucket."""
    if not (isinstance(b, dict) and _int(b.get("t_ns")) and _int(b.get("count"))):
        return
    start = b["t_ns"] // width_ns * width_ns
    key = (start, str(b.get("source"))[:16], str(b.get("kind"))[:64], "guest" if b.get("trust") == "guest" else "host")
    t = buckets.get(key)
    if t is None:
        t = buckets[key] = {"t_ns": start, "source": key[1], "kind": key[2], "trust": key[3],
                            "data": {"count": 0, "first_seq": b.get("first_seq")}}
    t["data"]["count"] += b["count"]
    t["data"]["last_seq"] = b.get("last_seq")
    for k, v in b.items():
        if (k in SUMMARY_SIZE_KEYS or k in SUMMARY_DURATION_KEYS) and _number(v):
            t["data"][k] = round(t["data"].get(k, 0) + v, 3)


def summarise(path, now: Optional[float] = None, max_events: int = SUMMARY_MAX_EVENTS):
    """Replace the full log at `path` (<id>.events.jsonl) by its summary (<id>.summary.jsonl), written whole and then
    renamed into place before the full log is removed. Returns the summary's path.

    "event" mode, while the full log has at most `max_events` records: each record keeps its seq, time (t_ns),
    sandbox id, source, kind and trust, and of its data only the byte sizes, durations and seq references above. Else
    "hour" mode, while that makes at most `max_events` records: one per UTC hour, source and kind (t_ns the hour's
    start, data the count, first and last seq and the sums); else "day" mode, the same per UTC day. `summary` on each
    record names the mode. The summary's records form a hash chain of their own (verify() checks it). Its last record,
    `log.summarised`, says how many records the full log had, whether its own chain verified then (and the first bad
    seq), how many of its lines could not be read (skipped), and its last record's hash: whoever kept that hash from a
    read of the full log can tell this summary came from it."""
    import pathlib

    path = pathlib.Path(path)
    name = path.name
    sandbox_id = name[:-len(FULL_SUFFIX)] if name.endswith(FULL_SUFFIX) else name
    dest = path.with_name(f"{sandbox_id}{SUMMARY_SUFFIX}")
    tmp = path.with_name(f".{sandbox_id}{SUMMARY_SUFFIX}.tmp")

    bad, n, unreadable, head = None, 0, 0, None
    chain = Chain()
    events: list[dict[str, Any]] = []
    hours: dict[tuple, dict[str, Any]] = {}
    days: dict[tuple, dict[str, Any]] = {}
    aged = False                                   # records only a part's summary or the trimmed record stands for
    for line in _log_lines(path):                  # a live log in parts (P39): its parts first
        if not line.strip():
            continue
        try:
            rec = json.loads(line)
        except ValueError:
            rec = None
        if not (isinstance(rec, dict) and _int(rec.get("seq")) and _int(rec.get("t_ns"))):
            unreadable += 1
            bad = chain.expect if bad is None else bad
            continue
        if not chain.add(rec) and bad is None:
            bad = chain.bad
        head = chain.prev if isinstance(chain.prev, str) else None
        if rec.get("summary") in ("part", "trimmed"):
            # what it stands for, not itself (review of a70adbf, finding 2: each was counted as one record, and its
            # buckets dropped): a part's hourly buckets, the trimmed record's count
            aged = True
            d = rec.get("data") if isinstance(rec.get("data"), dict) else {}
            n += d["records"] if _int(d.get("records")) else 0
            if rec["summary"] == "part":
                stood = d.get("buckets") or []
            else:
                stood = [{"t_ns": rec["t_ns"], "source": "engine", "kind": "log.trimmed", "trust": "host",
                          "count": d.get("records"), "first_seq": d.get("first_seq"), "last_seq": d.get("last_seq")}]
            for b in stood:
                _merge_bucket(hours, HOUR_NS, b)
                _merge_bucket(days, DAY_NS, b)
            continue
        n += 1
        seq, t_ns = int(rec["seq"]), int(rec["t_ns"])
        source, kind, trust, data = _summary_fields(rec)
        if len(events) < max_events:
            events.append({"seq": seq, "t_ns": t_ns, "source": source, "kind": kind, "trust": trust,
                           "data": data})
        _bucket(hours, HOUR_NS, seq, t_ns, source, kind, trust, data)
        _bucket(days, DAY_NS, seq, t_ns, source, kind, trust, data)
    if not chain.finish() and bad is None:
        bad = chain.bad
    if n <= max_events and not aged:
        mode, out = "event", events
    else:
        mode, chosen = ("hour", hours) if len(hours) <= max_events else ("day", days)
        out = sorted(chosen.values(), key=lambda b: (b["t_ns"], b["data"]["first_seq"]))
        for i, b in enumerate(out, 1):
            b["seq"] = i
    t_now = int((time.time() if now is None else now) * 10**9)
    out.append({"seq": (out[-1]["seq"] if out else 0) + 1, "t_ns": t_now, "source": "engine",
                "kind": "log.summarised", "trust": "host",
                "data": {"mode": mode, "records": n, "verified": bad is None, "first_bad_seq": bad,
                         "unreadable_lines": unreadable, "head": head}})
    prev = GENESIS
    with open(tmp, "w") as f:
        for r in out:
            rec = {"seq": r["seq"], "t_ns": r["t_ns"], "sandbox_id": sandbox_id, "source": r["source"],
                   "kind": r["kind"], "trust": r["trust"], "data": r["data"], "summary": mode, "prev": prev}
            rec["h"] = prev = _digest(rec)
            f.write(json.dumps(rec, separators=(",", ":")) + "\n")
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, dest)
    try:
        fd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(fd)                     # the summary's name on disk before the full log goes
        finally:
            os.close(fd)
    except OSError:
        pass
    path.unlink(missing_ok=True)
    pathlib.Path(f"{path}{INDEX_SUFFIX}").unlink(missing_ok=True)       # a summary is read whole: no index
    shutil.rmtree(parts_dir(path), ignore_errors=True)                 # what it summarised of its parts, too
    return dest


def summary_info(path) -> Optional[dict[str, Any]]:
    """The `log.summarised` record's data when the file at `path` is a summary; None for a full log."""
    last = None
    for rec in iter_records(str(path)):
        last = rec
    if isinstance(last, dict) and "summary" in last and last.get("kind") == "log.summarised" \
            and last.get("summary") not in ("part", "trimmed"):
        data = last.get("data")
        return data if isinstance(data, dict) else {}
    return None


def retain_long(sandboxes_dir, full_s: float, keep_s: float, now: Optional[float] = None,
                on_error=None) -> dict[str, int]:
    """The long retention's schedule over LONG_ARCHIVE_DIR, a whole UTC day at a time (as prune_archives): days that
    ended more than `keep_s` ago are deleted, then the full logs of days that ended more than `full_s` ago are
    summarised. So a log is kept in full at least `full_s` after its sandbox's end and at most a day longer, its
    summary until `keep_s` after the end and at most a day longer; with keep_s <= full_s it goes in full at keep_s.
    A log that cannot be summarised (a full disk) stays and is tried again at the next run; `on_error(path, exc)` is
    told. Lists only the days due (each of the summaries' days: a log can still arrive there, moved late by
    route_long). Returns {"summarised", "deleted"} (logs)."""
    import pathlib
    import shutil

    now = time.time() if now is None else now
    base = pathlib.Path(sandboxes_dir) / LONG_ARCHIVE_DIR
    out = {"summarised": 0, "deleted": 0}
    try:
        days = sorted(os.listdir(base))
    except FileNotFoundError:
        return out
    for day in days:
        start = _utc_day_start(day)
        if start is None:
            continue                                           # not ours
        ended = start + DAY_S
        if ended + full_s >= now and ended + keep_s >= now:
            continue                                           # in full still: nothing to list
        try:
            names = os.listdir(base / day)
        except (FileNotFoundError, NotADirectoryError):
            continue
        if ended + keep_s < now:
            out["deleted"] += sum(1 for x in names if x.endswith((FULL_SUFFIX, SUMMARY_SUFFIX)))
            shutil.rmtree(base / day, ignore_errors=True)
            continue
        for name in names:
            if name.endswith(LOG_PARTS_SUFFIX):
                # a summarise stopped after it removed the full log, before its parts: its summary holds them
                sid = name[:-len(LOG_PARTS_SUFFIX)]
                if not (base / day / f"{sid}{FULL_SUFFIX}").exists() \
                        and (base / day / f"{sid}{SUMMARY_SUFFIX}").exists():
                    shutil.rmtree(base / day / name, ignore_errors=True)
                continue
            if not name.endswith(FULL_SUFFIX):
                continue
            try:
                summarise(base / day / name, now=now)
                out["summarised"] += 1
            except FileNotFoundError:
                continue                                       # gone meanwhile
            except Exception as e:  # noqa: BLE001 - the others go on; this one is tried again at the next run
                if on_error is not None:
                    on_error(base / day / name, e)
    return out
