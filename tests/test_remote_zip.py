"""Reading a remote zip by byte ranges, on invented zips served from memory (no network)."""

import io
import re
import stat
import zipfile

import pytest

from plainpairs import client as cl
from plainpairs import remote_zip as rz
from tests.test_client import Clock, FakeResponse

URL = "https://files.example.org/dm_spl_monthly_update_nov2026.zip"


def sid(n):
    return f"00000000-0000-4000-8000-{n:012d}"


def inner(n, size=200):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr(f"doc{n}.xml", "<document>" + "invented " * size + "</document>")
        z.writestr(f"image{n}.jpg", bytes(range(256)) * 4)
    return buf.getvalue()


def outer(n_labels=6, comment=b"", extra=True):
    """An invented monthly file: kind folders, one zip per label, and two non-label members."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_STORED) as z:
        z.writestr("prescription/", b"")
        for i in range(1, n_labels + 1):
            kind = "prescription" if i % 3 else "otc"
            z.writestr(f"{kind}/2026112{i % 8}_{sid(i)}.zip", inner(i))
        if extra:
            z.writestr(f"otc/20261128_{sid(2)}.zip", inner(99))  # a second version of set 2
            z.writestr("other/mapping.zip", inner(0, 10))
            z.writestr("readme.txt", "invented")
        z.comment = comment
    return buf.getvalue()


class RangeSession:
    """Serves one file from memory and honors ``Range`` as a web server does."""

    def __init__(self, data, honor=True):
        self.data, self.honor = data, honor
        self.calls = []

    def request(self, method, url, headers, timeout, stream):
        spec = headers.get("Range", "")
        self.calls.append(spec)
        total = len(self.data)
        if not self.honor or not spec:
            return FakeResponse(200, self.data, {"Content-Length": str(total)})
        m = re.fullmatch(r"bytes=(\d*)-(\d*)", spec)
        if m[1] == "":
            first, last = max(total - int(m[2]), 0), total - 1
        else:
            first = int(m[1])
            last = min(int(m[2]), total - 1) if m[2] else total - 1
        body = self.data[first : last + 1]
        return FakeResponse(
            206,
            body,
            {"Content-Range": f"bytes {first}-{last}/{total}", "Content-Length": str(len(body))},
        )


def client_for(tmp_path, data, honor=True, max_calls=120, max_bytes=10**9):
    clock = Clock()
    session = RangeSession(data, honor)
    c = cl.PoliteClient(
        log=cl.UsageLog(tmp_path / "usage_log.csv"),
        budget=cl.Budget(max_calls=max_calls, max_bytes=max_bytes),
        session=session,
        sleep=clock.sleep,
        monotonic=clock.monotonic,
        clock=lambda: "2026-12-09T00:00:00.000Z",
    )
    return c, session


def test_a_small_zip_directory_is_read_in_one_call(tmp_path):
    data = outer()
    c, session = client_for(tmp_path, data)
    z = rz.read_directory(c, URL)
    assert session.calls == [f"bytes=-{rz.TAIL_BYTES}"] and z.calls == 1
    assert z.size == len(data) and not z.zip64
    with zipfile.ZipFile(io.BytesIO(data)) as local:
        assert [m.name for m in z.members] == [i.filename for i in local.infolist()]
        assert [m.crc for m in z.members] == [i.CRC for i in local.infolist()]
    counts = rz.name_counts(z.members)
    assert counts["entries"] == 10 and counts["folders"] == 1
    assert counts["label_members"] == 7 and counts["set_ids"] == 6
    assert counts["set_ids_with_more_than_one_member"] == 1
    assert counts["label_members_by_kind"] == {"otc": 3, "prescription": 4}
    assert counts["other_members"] == 2 and counts["other_zip_members"] == 1
    assert counts["other_members_by_type"] == {"txt": 1, "zip": 1}
    assert counts["name_date_first"] == "20261121" and counts["methods"] == {0: 9}
    assert sid(1) not in repr(counts)  # counts only, never a name


def test_a_directory_beyond_the_last_bytes_takes_a_second_call(tmp_path):
    data = outer(n_labels=1500, comment=b"an invented comment")
    c, session = client_for(tmp_path, data)
    z = rz.read_directory(c, URL, tail=300)  # asks for the least zipfile needs, not 300 bytes
    tail = rz.MIN_TAIL_BYTES
    assert session.calls[0] == f"bytes=-{tail}" and z.directory_bytes > tail
    assert len(session.calls) == 2 and z.calls == 2
    assert session.calls[1] == f"bytes={z.directory_offset}-{len(data) - tail - 1}"
    assert len(z.members) == 1504 and z.bytes_read == len(data) - z.directory_offset
    with pytest.raises(rz.RemoteZipError, match="over the limit"):
        rz.read_directory(c, URL, max_bytes=100)


def test_zip64_end_records_are_read(tmp_path, monkeypatch):
    monkeypatch.setattr(zipfile, "ZIP_FILECOUNT_LIMIT", 2)  # forces the zip64 records
    data = outer(n_labels=3, extra=False)
    monkeypatch.undo()
    assert b"PK\x06\x06" in data[-200:]
    c, _session = client_for(tmp_path, data)
    z = rz.read_directory(c, URL)
    assert z.zip64 and len(z.members) == 4


def test_what_is_not_a_zip_or_not_served_by_ranges_stops(tmp_path):
    c, _s = client_for(tmp_path, b"not a zip at all" * 10)
    with pytest.raises(rz.RemoteZipError, match="not a zip"):
        rz.read_directory(c, URL)
    c, _s = client_for(tmp_path, outer(), honor=False)
    with pytest.raises(cl.RangeNotHonored):
        rz.read_directory(c, URL)


def test_ranges_join_the_closest_members_first():
    def m(i, start, end):
        return rz.Member(i, f"m{i}", 0, 0, 0, 0, start, end, False)

    wanted = [m(1, 0, 10), m(2, 10, 20), m(3, 25, 30), m(4, 100, 110), m(5, 1000, 1010)]
    assert [(r.start, r.end) for r in rz.plan_ranges(wanted, 10)] == [
        (0, 20),  # members that touch always share a range
        (25, 30),
        (100, 110),
        (1000, 1010),
    ]
    assert [(r.start, r.end) for r in rz.plan_ranges(wanted, 2)] == [(0, 110), (1000, 1010)]
    assert [len(r.members) for r in rz.plan_ranges(wanted, 1)] == [5]
    with pytest.raises(ValueError):
        rz.plan_ranges(wanted, 0)


def _wanted(z, *numbers):
    return [m for m in z.members if m.set_id in {sid(n) for n in numbers}]


def test_members_are_fetched_checked_and_written_once(tmp_path):
    data = outer()
    c, session = client_for(tmp_path / "c", data)
    z = rz.read_directory(c, URL)
    wanted = _wanted(z, 2, 5)  # set 2 has two members (two versions): both are read
    dest = tmp_path / "raw" / "dm_spl_monthly_update_nov2026.members.zip"
    got = rz.fetch_members(c, z, wanted, dest, max_ranges=40)
    assert got["members"] == 3 and got["ranges"] <= 3 and len(session.calls) == 1 + got["ranges"]
    assert got["bytes_fetched"] < len(data) and got["bytes"] == dest.stat().st_size
    with zipfile.ZipFile(dest) as back, zipfile.ZipFile(io.BytesIO(data)) as source:
        assert back.testzip() is None
        assert sorted(back.namelist()) == sorted(m.name for m in wanted)
        for name in back.namelist():
            assert back.read(name) == source.read(name)
    assert not dest.stat().st_mode & stat.S_IWUSR  # read-only
    with pytest.raises(FileExistsError):
        rz.fetch_members(c, z, wanted, dest, max_ranges=40)
    # one range when asked for one
    c2, s2 = client_for(tmp_path / "c2", data)
    z2 = rz.read_directory(c2, URL)
    one = rz.fetch_members(c2, z2, _wanted(z2, 1, 5), tmp_path / "one.zip", max_ranges=1)
    assert one["ranges"] == 1 and len(s2.calls) == 2


def test_a_member_that_fails_its_crc_check_stops_and_nothing_is_kept(tmp_path):
    data = bytearray(outer())
    c, _s = client_for(tmp_path, bytes(data))
    z = rz.read_directory(c, URL)
    target = _wanted(z, 4)[0]
    # change one byte inside the stored member's data: the directory's CRC-32 no longer holds
    with zipfile.ZipFile(io.BytesIO(bytes(data))) as local:
        info = local.getinfo(target.name)
        header = 30 + len(info.filename.encode()) + len(info.extra)
    data[target.header_offset + header + 50] ^= 0xFF
    c.session.data = bytes(data)
    dest = tmp_path / "members.zip"
    with pytest.raises(rz.MemberCheckFailed, match="CRC-32") as err:
        rz.fetch_members(c, z, _wanted(z, 1, 4), dest, max_ranges=40)
    assert sid(4) not in str(err.value) and "prescription" in str(err.value)
    assert not dest.exists()


def test_members_over_the_caps_are_never_asked_for(tmp_path):
    data = outer()
    c, session = client_for(tmp_path, data, max_bytes=len(data) + 100)
    z = rz.read_directory(c, URL)
    with pytest.raises(rz.RemoteZipError, match="Nothing was asked for"):
        rz.fetch_members(c, z, _wanted(z, 1, 2, 3), tmp_path / "m.zip", max_ranges=40)
    assert len(session.calls) == 1
    c, session = client_for(tmp_path / "x", data, max_calls=1)
    z = rz.read_directory(c, URL)
    with pytest.raises(rz.RemoteZipError, match="0 calls"):
        rz.fetch_members(c, z, _wanted(z, 1), tmp_path / "n.zip", max_ranges=40)


def test_the_cached_view_never_reads_what_was_not_fetched():
    f = rz.CachedFile(100)
    f.add(10, b"a" * 10)
    f.add(20, b"b" * 10)  # touches the first span: joined
    assert len(f.spans) == 1
    f.seek(15)
    assert f.read(10) == b"aaaaabbbbb" and f.tell() == 25
    f.seek(-5, 2)
    with pytest.raises(rz.RemoteZipError, match="not fetched"):
        f.read()
    f.seek(100)
    assert f.read(5) == b""
    with pytest.raises(OSError):
        f.seek(-1)
    buf = bytearray(3)
    f.seek(10)
    assert f.readinto(buf) == 3 and bytes(buf) == b"aaa"
    f.drop(0, 30)
    assert f.spans == []
