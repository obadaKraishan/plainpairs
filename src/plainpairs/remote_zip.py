"""Parts of a zip file on a web server, read by byte ranges instead of downloading it whole.

DailyMed folds a month's weekly update files into one monthly file of two to three GB. The
weekly update needs only a few of its labels (the new versions it found in no weekly or daily
file), so it reads the monthly file's zip directory and then only the members it needs:

- :func:`read_directory` asks for the file's last bytes, finds the end record (and the zip64
  records, if any), asks for the rest of the central directory if those bytes do not hold it,
  and lets :mod:`zipfile` read the directory from memory;
- :func:`name_counts` says how the members are named, in counts only;
- :func:`plan_ranges` turns the members wanted into at most ``max_ranges`` byte ranges, joining
  the closest ones first;
- :func:`fetch_members` asks for those ranges one at a time, takes each member out, checks it
  against the directory's CRC-32 and size, and writes the members (stored, under their own
  names) to a new local zip, which is written once and read back.

Every request is one logged call of :meth:`plainpairs.client.PoliteClient.get_range`. Nothing
is ever read from the server behind the caller's back: :class:`CachedFile` serves only bytes
already fetched. The source's MD5 covers the whole file, so it cannot check a partial read; the
CRC-32 and size of each member, from the zip directory, do.
"""

from __future__ import annotations

import io
import itertools
import re
import statistics
import struct
import zipfile
import zlib
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from plainpairs import durable

#: How much of the file's end is asked for first: the end record, a comment of up to 64 KiB
#: and the zip64 records, with room for a small directory.
TAIL_BYTES = 128 * 1024
#: The least the first request asks for: zipfile itself reads up to 64 KiB and 22 bytes from
#: the end when the file carries a comment, and the zip64 records lie just before those.
MIN_TAIL_BYTES = 65_536 + 22 + 20 + 56
#: The largest central directory read (a few MB at most, as the prompt allows).
MAX_DIRECTORY_BYTES = 8 * 1024 * 1024

#: A label's own zip inside a DailyMed update file: ``<kind>/<YYYYMMDD>_<set id>.zip``.
LABEL_MEMBER = re.compile(
    r"^(?:(?P<kind>[^/]+)/)?(?P<date>\d{8})_"
    r"(?P<set_id>[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})"
    r"\.zip$"
)

_EOCD = b"PK\x05\x06"
_EOCD64_LOCATOR = b"PK\x06\x07"
_EOCD64 = b"PK\x06\x06"


class RemoteZipError(RuntimeError):
    """The remote file is not a zip this module can read by ranges. Stop and look."""


class MemberCheckFailed(RuntimeError):
    """A member taken from a range does not match the zip directory (CRC-32, size or name).
    The message names its position and kind only, never its name."""


class CachedFile(io.RawIOBase):
    """A read-only, seekable view of a remote file of known size, over the byte spans already
    fetched. A read that reaches outside them raises: no request is ever made from here."""

    def __init__(self, size: int) -> None:
        super().__init__()
        self.size = size
        self.spans: list[tuple[int, bytes]] = []
        self.pos = 0

    def add(self, start: int, data: bytes) -> None:
        """Keep ``data`` as the bytes from ``start``. Spans that touch it are joined to it, and
        where they overlap the newest bytes win (what was just fetched is what gets checked)."""
        end = start + len(data)
        touching = [(s, d) for s, d in self.spans if s <= end and start <= s + len(d)]
        rest = [(s, d) for s, d in self.spans if not (s <= end and start <= s + len(d))]
        lo = min([start] + [s for s, _ in touching])
        hi = max([end] + [s + len(d) for s, d in touching])
        merged = bytearray(hi - lo)
        for s, d in touching:
            merged[s - lo : s - lo + len(d)] = d
        merged[start - lo : end - lo] = data
        self.spans = sorted([*rest, (lo, bytes(merged))], key=lambda sd: sd[0])

    def drop(self, start: int, end: int) -> None:
        """Forget every span that lies within ``start`` to ``end`` (end not included)."""
        self.spans = [(s, d) for s, d in self.spans if not (start <= s and s + len(d) <= end)]

    def readable(self) -> bool:
        return True

    def seekable(self) -> bool:
        return True

    def seek(self, offset: int, whence: int = 0) -> int:
        base = {0: 0, 1: self.pos, 2: self.size}[whence]
        if base + offset < 0:
            raise OSError("seek before the start of the file")
        self.pos = base + offset
        return self.pos

    def tell(self) -> int:
        return self.pos

    def read(self, n: int | None = -1) -> bytes:
        end = self.size if n is None or n < 0 else min(self.pos + n, self.size)
        if end <= self.pos:
            return b""
        for s, d in self.spans:
            if s <= self.pos and end <= s + len(d):
                out = d[self.pos - s : end - s]
                self.pos = end
                return out
        raise RemoteZipError(
            f"bytes {self.pos:,} to {end - 1:,} were not fetched; nothing is read from the "
            "server behind the caller's back."
        )

    def readinto(self, b: Any) -> int:
        data = self.read(len(b))
        b[: len(data)] = data
        return len(data)


@dataclass(frozen=True)
class Member:
    """One entry of the zip directory: where it lies and what it must hold."""

    index: int  # its position in the directory, counted from 1
    name: str
    crc: int
    compress_size: int
    file_size: int
    compress_type: int
    header_offset: int
    end: int  # the first byte after its local record: the next entry's header, or the directory
    is_dir: bool

    @property
    def set_id(self) -> str | None:
        m = LABEL_MEMBER.match(self.name)
        return m["set_id"].lower() if m else None

    @property
    def kind(self) -> str:
        return self.name.split("/", 1)[0] if "/" in self.name else "(top)"


@dataclass
class RemoteZip:
    """A remote zip's directory, and the file view its members are read through."""

    url: str
    size: int
    directory_offset: int
    directory_bytes: int
    members: list[Member]
    calls: int
    bytes_read: int
    zip64: bool
    file: CachedFile = field(repr=False)
    zip: zipfile.ZipFile = field(repr=False)
    infos: dict[int, zipfile.ZipInfo] = field(repr=False, default_factory=dict)


def _end_records(tail: bytes, tail_start: int) -> tuple[int, int, int, bool]:
    """The directory's offset, its size, where it must end, and whether the file is zip64."""
    at = tail.rfind(_EOCD)
    while at >= 0:
        if len(tail) - at >= 22:
            comment = struct.unpack("<H", tail[at + 20 : at + 22])[0]
            if at + 22 + comment == len(tail):
                break
        at = tail.rfind(_EOCD, 0, at)
    if at < 0:
        raise RemoteZipError("no zip end record in the file's last bytes: not a zip file.")
    _sig, disk, disk_cd, _n_disk, n_total, cd_size, cd_offset, _c = struct.unpack(
        "<4s4H2LH", tail[at : at + 22]
    )
    if disk != 0 or disk_cd != 0:
        raise RemoteZipError("a zip split over several disks is not read.")
    ends_at = tail_start + at
    zip64 = False
    loc = at - 20  # a zip64 locator, if any, lies just before the end record (as zipfile reads it)
    if loc >= 0 and tail[loc : loc + 4] == _EOCD64_LOCATOR:
        _s, _d, rec_offset, _disks = struct.unpack("<4sLQL", tail[loc : loc + 20])
        rec = rec_offset - tail_start
        if rec < 0 or tail[rec : rec + 4] != _EOCD64:
            raise RemoteZipError("the zip64 end record is not in the file's last bytes.")
        (_s, _size, _vm, _vn, _d1, _d2, _n1, _n2, cd_size, cd_offset) = struct.unpack(
            "<4sQ2H2L4Q", tail[rec : rec + 56]
        )
        ends_at = rec_offset
        zip64 = True
    elif n_total == 0xFFFF or 0xFFFFFFFF in (cd_size, cd_offset):
        raise RemoteZipError("the end record asks for zip64 records the file does not hold.")
    start = ends_at - cd_size  # the directory lies just before the end records
    if start < 0:
        raise RemoteZipError("the zip directory would start before the file does.")
    return start, cd_size, ends_at, zip64


def read_directory(
    client: Any, url: str, max_bytes: int = MAX_DIRECTORY_BYTES, tail: int = TAIL_BYTES
) -> RemoteZip:
    """The zip directory of the file at ``url``, read with one or two range requests."""
    calls, nbytes = 0, 0
    tail = max(tail, MIN_TAIL_BYTES)
    data, total = client.get_range(url, suffix=tail, max_bytes=tail)
    calls, nbytes = calls + 1, nbytes + len(data)
    tail_start = total - len(data)
    cd_start, cd_size, _ends, zip64 = _end_records(data, tail_start)
    if cd_size > max_bytes:
        raise RemoteZipError(
            f"the zip directory is {cd_size:,} bytes, over the limit of {max_bytes:,}."
        )
    cached = CachedFile(total)
    cached.add(tail_start, data)
    if cd_start < tail_start:
        more, again = client.get_range(
            url, cd_start, tail_start - 1, max_bytes=tail_start - cd_start
        )
        calls, nbytes = calls + 1, nbytes + len(more)
        if again != total:
            raise RemoteZipError("the file changed size between two requests; read it again later.")
        cached.add(cd_start, more)
    try:
        zf = zipfile.ZipFile(cached)
    except zipfile.BadZipFile as exc:
        raise RemoteZipError(f"the zip directory cannot be read ({exc}).") from None
    infos = sorted(zf.infolist(), key=lambda i: i.header_offset)
    members, by_index = [], {}
    position = {id(i): n for n, i in enumerate(zf.infolist(), start=1)}
    for k, info in enumerate(infos):
        end = infos[k + 1].header_offset if k + 1 < len(infos) else cd_start
        n = position[id(info)]
        by_index[n] = info
        members.append(
            Member(
                n, info.filename, info.CRC, info.compress_size, info.file_size,
                info.compress_type, info.header_offset, end, info.is_dir(),
            )
        )  # fmt: skip
    members.sort(key=lambda m: m.index)
    return RemoteZip(
        url, total, cd_start, cd_size, members, calls, nbytes, zip64, cached, zf, by_index
    )


def name_counts(members: list[Member]) -> dict[str, Any]:
    """How the members are named, in counts and sizes only (no name is listed)."""
    labels = [m for m in members if not m.is_dir and m.set_id]
    other = [m for m in members if not m.is_dir and not m.set_id]
    dates = sorted({LABEL_MEMBER.match(m.name)["date"] for m in labels})  # type: ignore[index]
    per_set = Counter(m.set_id for m in labels)
    sizes = [m.compress_size for m in labels]
    return {
        "entries": len(members),
        "folders": sum(m.is_dir for m in members),
        "label_members": len(labels),
        "label_members_by_kind": dict(sorted(Counter(m.kind for m in labels).items())),
        "set_ids": len(per_set),
        "set_ids_with_more_than_one_member": sum(1 for v in per_set.values() if v > 1),
        "name_dates": len(dates),
        "name_date_first": dates[0] if dates else None,
        "name_date_last": dates[-1] if dates else None,
        "other_members": len(other),
        "other_members_by_type": dict(
            sorted(
                Counter(
                    m.name.rsplit(".", 1)[-1].lower() if "." in m.name.rsplit("/", 1)[-1] else "-"
                    for m in other
                ).items()
            )
        ),
        "other_zip_members": sum(1 for m in other if m.name.lower().endswith(".zip")),
        "other_zip_bytes": sum(m.compress_size for m in other if m.name.lower().endswith(".zip")),
        "methods": dict(sorted(Counter(m.compress_type for m in members if not m.is_dir).items())),
        "label_bytes": sum(sizes),
        "label_bytes_median": int(statistics.median(sizes)) if sizes else 0,
        "label_bytes_max": max(sizes, default=0),
    }


@dataclass(frozen=True)
class Range:
    start: int
    end: int  # not included
    members: tuple[Member, ...]

    @property
    def size(self) -> int:
        return self.end - self.start


def plan_ranges(wanted: list[Member], max_ranges: int) -> list[Range]:
    """At most ``max_ranges`` byte ranges that hold every wanted member whole. Members that
    touch share a range; then the two ranges with the smallest gap between them are joined, and
    again, until no more than ``max_ranges`` are left (the fewest extra bytes for that count)."""
    if max_ranges < 1:
        raise ValueError("max_ranges must be at least 1")
    groups = [
        Range(m.header_offset, m.end, (m,)) for m in sorted(wanted, key=lambda m: m.header_offset)
    ]
    while len(groups) > 1:
        gaps = [b.start - a.end for a, b in itertools.pairwise(groups)]
        i = min(range(len(gaps)), key=gaps.__getitem__)
        if gaps[i] > 0 and len(groups) <= max_ranges:
            break
        a, b = groups[i], groups[i + 1]
        groups[i : i + 2] = [Range(a.start, max(a.end, b.end), a.members + b.members)]
    return groups


def _member_bytes(rz: RemoteZip, m: Member, position: int, count: int) -> bytes:
    where = f"member {position} of {count} ({m.kind})"
    try:
        with rz.zip.open(rz.infos[m.index]) as fh:
            body = fh.read()
    except (zipfile.BadZipFile, RuntimeError, NotImplementedError, zlib.error, EOFError) as exc:
        reason = "CRC-32" if "CRC" in str(exc) else type(exc).__name__
        raise MemberCheckFailed(f"{where} could not be read whole ({reason}).") from None
    if len(body) != m.file_size:
        raise MemberCheckFailed(f"{where} is {len(body):,} bytes, not {m.file_size:,}.")
    if zlib.crc32(body) & 0xFFFFFFFF != m.crc:
        raise MemberCheckFailed(f"{where} does not match its CRC-32 in the zip directory.")
    return body


def fetch_members(
    client: Any, rz: RemoteZip, wanted: list[Member], dest: Path, max_ranges: int
) -> dict[str, Any]:
    """Read ``wanted`` from the remote zip by ranges and write them to a new zip at ``dest``.

    The ranges are planned first; if they need more calls or bytes than the caps have left,
    nothing is asked for. Each member is checked against the directory's CRC-32 and size before
    it is written; one that fails stops everything (:class:`MemberCheckFailed`) and nothing
    appears under ``dest``. The new zip is written once (stored members, the same names),
    flushed, read back with every member's CRC checked, made read-only, and its folder flushed.
    Returns counts, bytes and the new zip's SHA-256.
    """
    dest = Path(dest)
    if dest.exists():
        raise FileExistsError(f"{dest} exists. Raw files are written once and never replaced.")
    ranges = plan_ranges(wanted, max_ranges) if wanted else []
    planned = sum(r.size for r in ranges)
    calls_left = client.budget.max_calls - client.budget.calls
    if len(ranges) > calls_left or planned > client.budget.bytes_left:
        raise RemoteZipError(
            f"the members need {len(ranges)} calls and {planned:,} bytes; the caps leave "
            f"{calls_left} calls and {client.budget.bytes_left:,} bytes. Nothing was asked for."
        )
    dest.parent.mkdir(parents=True, exist_ok=True)
    partial = dest.with_name(f".{dest.name}.partial")
    count, position, fetched = len(wanted), 0, 0
    with zipfile.ZipFile(partial, "w", zipfile.ZIP_STORED) as out:
        for r in ranges:
            data, total = client.get_range(rz.url, r.start, r.end - 1, max_bytes=r.size)
            fetched += len(data)
            if total != rz.size:
                raise RemoteZipError("the file changed size since its directory was read.")
            rz.file.add(r.start, data)
            for m in sorted(r.members, key=lambda m: m.header_offset):
                position += 1
                body = _member_bytes(rz, m, position, count)
                info = zipfile.ZipInfo(m.name, date_time=rz.infos[m.index].date_time)
                info.compress_type = zipfile.ZIP_STORED
                out.writestr(info, body)
            rz.file.drop(r.start, r.end)
    with partial.open("rb+") as fh:
        durable.flush_file(fh)
    with zipfile.ZipFile(partial) as back:
        bad = back.testzip()
        held = len(back.infolist())
    if bad is not None or held != count:
        raise durable.WriteCheckFailed(
            f"{partial} did not read back whole ({held} of {count} members); stop and look."
        )
    partial.rename(dest)
    dest.chmod(0o444)
    durable.flush_folder(dest.parent)
    return {
        "members": count,
        "member_bytes": sum(m.file_size for m in wanted),
        "ranges": len(ranges),
        "bytes_fetched": fetched,
        "sha256": durable.sha256_file(dest),
        "bytes": dest.stat().st_size,
    }
