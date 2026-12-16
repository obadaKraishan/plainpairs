"""The look-back: versions DailyMed published before openFDA's export had them (no network).

The real online sources run against an invented DailyMed: its page, its label list, and update
files that hold invented label XML, served from memory with byte ranges."""

import copy
import hashlib
import io
import json
import zipfile

import pyarrow.parquet as pq
import pytest

from plainpairs import client as cl
from plainpairs import codes, listed, pack, spl_release, tables, update, weekly
from tests.label_samples import PLR_WITH_GUIDE
from tests.test_client import Clock, FakeResponse
from tests.test_listed import HEADER, dailymed_zip
from tests.test_release import _nci_tables, write_structure
from tests.test_spl import GUIDE, doc, section
from tests.test_structure import GUIDE_TEXT, inner
from tests.test_tables import records, write_export
from tests.test_update import Site, _item, _listing

NOV = "dm_spl_monthly_update_nov2026.zip"
WEEK_1130 = "dm_spl_weekly_update_113026_120426.zip"
WEEK_1207 = "dm_spl_weekly_update_120726_121126.zip"
DAY_1214 = "dm_spl_daily_update_12142026.zip"
OTHER_GUIDE = section("42231-1", "MEDICATION GUIDE", "<paragraph>Entirely new words.</paragraph>")


def sid(n):
    return f"00000000-0000-4000-8000-{n:012d}"


def label(n, version):
    """An invented openFDA label whose guide holds the words of the invented XML."""
    rec = copy.deepcopy(PLR_WITH_GUIDE)
    rec.update(id=f"doc-{n}-{version}", set_id=sid(n), version=str(version))
    rec["spl_medguide"] = [GUIDE_TEXT]
    return rec


def update_file(*held):
    """An invented DailyMed update file: one member per (label, version[, body])."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_STORED) as z:
        z.writestr("prescription/", b"")
        for n, version, *body in held:
            xml = doc(body[0] if body else GUIDE, set_id=sid(n), version=version)
            z.writestr(f"prescription/20261122_{sid(n)}.zip", inner(xml))
        z.writestr("readme.txt", "invented")
    return buf.getvalue()


class DailyMed(update.OnlineSources):
    """openFDA's export from disk; DailyMed's page, list and files through the real code."""

    def listing(self):
        return _listing(self.export, 2)

    def label_parts(self, listing):
        return tables.parts_from_manifest(self.bulk_root, self.export)

    def listings(self, listing):
        lines = [HEADER] + [f"{sid(n)}|x.zip|{day}|{v}|T" for n, (v, day) in self.rows.items()]
        path = self.listed_root / "dailymed" / self.day / "dm_spl_zip_files_meta_data.zip"
        return None, dailymed_zip(path, lines)


def online(tmp_path, root, export, files, rows, max_calls=200):
    """The sources on ``export``'s day: ``files`` by name, ``rows`` of the label list by label
    (the version served and its upload date)."""
    page = "".join(
        _item(name, "7", "1MB", hashlib.md5(data).hexdigest()) for name, data in files.items()
    )
    site = Site(f"<ul>{page}</ul>", {spl_release.FILE_HOST + k: v for k, v in files.items()})
    clock = Clock()
    c = cl.PoliteClient(
        log=cl.UsageLog(tmp_path / f"usage-{export}.csv"),
        budget=cl.Budget(max_calls=max_calls, max_bytes=10**9),
        session=site,
        sleep=clock.sleep,
        monotonic=clock.monotonic,
        clock=lambda: f"{export}T20:00:00.000Z",
    )
    src = DailyMed(
        c, root, tmp_path / "listed", tmp_path / "pages", tmp_path / f"updates-{export}", export,
        log=lambda s: None,
    )  # fmt: skip
    src.export, src.rows, src.site = export, rows, site
    return src


def ranges_asked(src, name):
    return src.site.files[spl_release.FILE_HOST + name].calls


def export(root, day, versions):
    """An export on ``day`` of the samples' labels and the invented ones (label -> version)."""
    parts = records()
    parts[1] = parts[1] + [label(n, v) for n, v in versions.items()]
    write_export(root, day, parts)


def last_version(tmp_path, versions, through="2026-12-08"):
    """The last build: every invented label ``current``, DailyMed read through ``through``."""
    root = tmp_path / "bulk"
    export(root, "2026-12-09", versions)
    parts = tables.parts_from_manifest(root, "2026-12-09")
    bare = tmp_path / "bare"
    tables.Builder(parts, bare, "2026-12-09", log=lambda s: None).run()
    labels = pq.read_table(bare / "labels.parquet").to_pylist()
    st = write_structure(tmp_path / "last-structure", labels, unlisted={"set-iiii"})
    (st / "structure_summary.json").write_text(json.dumps({"release_date": through}))
    last = tmp_path / "last"
    tables.Builder(parts, last, "2026-12-09", log=lambda s: None, structure_dir=st).run()
    built = json.loads((last / "build_summary.json").read_text())
    built["dailymed"] = {"full_release": "2026-11-13", "updates_through": through}
    (last / "build_summary.json").write_text(json.dumps(built))
    return root, last, st


def configurations(folder):
    rows = pq.read_table(
        folder / "labels.parquet", columns=["set_id", "configuration", "unlisted_reason"]
    ).to_pylist()
    return {r["set_id"]: (r["configuration"], r["unlisted_reason"]) for r in rows}


def test_a_version_dailymed_had_before_openfda_is_read_back(tmp_path):
    root, last, st = last_version(tmp_path, {1: 1, 2: 4})
    export(root, "2026-12-15", {1: 2, 2: 4})
    files = {NOV: update_file((1, 2), (3, 1)), WEEK_1207: update_file(), DAY_1214: update_file()}
    src = online(tmp_path, root, "2026-12-15", files, {1: (2, "11/23/2026"), 2: (4, "01/05/2026")})
    s = update.run(last, st, tmp_path / "work", src, log=lambda s: None)
    assert s["status"] == "ready" and s["release_check"] == "passed"
    got = configurations(tmp_path / "work" / "tables")
    assert got[sid(1)] == ("current", None) and got[sid(2)] == ("current", None)
    assert s["moved"] == {} and s["fell_although_served"] == {"labels": 0, "by_reason": {}}
    back = s["look_back"]
    assert (back["after"], back["through"]) == ("2026-11-13", "2026-12-08")
    assert back["looked_for"] == back["same_version_served"] == back["found"] == 1
    assert back["kept_unlisted"] == {} and back["ranges"] == 1
    assert list(back["files"]) == [NOV] and back["files"][NOV]["members"] == 1
    assert all(r.startswith("bytes=") for r in ranges_asked(src, NOV))  # never read whole
    assert s["dailymed_updates_through"] == "2026-12-14"  # the look-back moves no date
    built = json.loads((tmp_path / "work" / "tables" / "build_summary.json").read_text())
    assert built["dailymed"]["look_back_files"] == [NOV]
    assert built["dailymed"]["update_files"] == [WEEK_1207, DAY_1214]
    assert sid(1) not in json.dumps(s)  # counts only
    text = weekly.report(s)
    assert "1 labels looked for, 1 found; 1 file read (dm_spl_monthly_update_nov2026.zip)" in text
    assert "kept `unlisted`: 0\n" in text
    assert "- fell from `current` although DailyMed serves their version: 0\n" in text


def test_a_file_no_longer_listed_leaves_its_labels_unlisted_and_counted(tmp_path):
    root, last, st = last_version(tmp_path, {1: 1})
    export(root, "2026-12-15", {1: 2})
    files = {WEEK_1207: update_file(), DAY_1214: update_file()}
    src = online(tmp_path, root, "2026-12-15", files, {1: (2, "11/23/2026")})
    s = update.run(last, st, tmp_path / "work", src, log=lambda s: None)
    assert s["status"] == "ready" and s["moved"] == {"current_to_unlisted": 1}
    assert configurations(tmp_path / "work" / "tables")[sid(1)] == ("unlisted", "other_version")
    assert s["look_back"]["looked_for"] == 1 and s["look_back"]["found"] == 0
    assert s["look_back"]["kept_unlisted"] == {"no_listed_file": 1}
    assert s["fell_although_served"] == {"labels": 1, "by_reason": {"no_listed_file": 1}}
    text = weekly.report(s)
    assert "no file read; kept `unlisted`: 1 (1 whose file is no longer listed)" in text
    assert "serves their version: 1 (1 whose file is no longer listed)" in text


def test_a_file_taken_away_during_the_run_counts_as_no_longer_listed(tmp_path):
    root, last, st = last_version(tmp_path, {1: 1, 2: 1})
    export(root, "2026-12-15", {1: 2, 2: 2})
    files = {NOV: update_file((1, 2)), WEEK_1130: update_file((2, 2))}
    files |= {WEEK_1207: update_file(), DAY_1214: update_file()}
    rows = {1: (2, "11/23/2026"), 2: (2, "12/01/2026")}
    src = online(tmp_path, root, "2026-12-15", files, rows)
    gone = src.site.files[spl_release.FILE_HOST + NOV]
    gone.request = lambda *a: FakeResponse(404, b"")
    s = update.run(last, st, tmp_path / "work", src, log=lambda s: None)
    assert s["status"] == "ready" and s["moved"] == {"current_to_unlisted": 1}
    assert s["look_back"]["found"] == 1 and list(s["look_back"]["files"]) == [WEEK_1130]
    assert s["look_back"]["kept_unlisted"] == {"no_listed_file": 1}
    built = json.loads((tmp_path / "work" / "tables" / "build_summary.json").read_text())
    assert built["dailymed"]["look_back_files"] == [WEEK_1130]
    # any other refusal still ends the run: a 403 means the source blocks this client
    gone.request = lambda *a: FakeResponse(403, b"")
    src.updates_root = tmp_path / "updates-again"
    with pytest.raises(cl.SourceBlocked):
        update.run(last, st, tmp_path / "work2", src, log=lambda s: None)


def test_a_member_of_the_look_back_that_fails_its_crc_stops_the_update(tmp_path):
    root, last, st = last_version(tmp_path, {1: 1})
    export(root, "2026-12-15", {1: 2})
    data = bytearray(update_file((1, 2)))
    with zipfile.ZipFile(io.BytesIO(bytes(data))) as z:
        info = next(i for i in z.infolist() if sid(1) in i.filename)
    data[info.header_offset + 30 + len(info.filename) + 40] ^= 0xFF  # the directory says otherwise
    files = {NOV: bytes(data), WEEK_1207: update_file(), DAY_1214: update_file()}
    src = online(tmp_path, root, "2026-12-15", files, {1: (2, "11/23/2026")})
    s = update.run(last, st, tmp_path / "work", src, log=lambda s: None)
    assert s["status"] == "stopped" and s["stopped_because"] == "dailymed_member_check_failed"
    assert "CRC-32" in s["dailymed_member_check"]
    assert not (tmp_path / "work" / "tables").exists()  # nothing built
    assert "the check of DailyMed's members: member 1 of 1" in weekly.report(s)


def test_a_listed_file_that_cannot_be_read_by_ranges_stops_the_update(tmp_path):
    root, last, st = last_version(tmp_path, {1: 1})
    export(root, "2026-12-15", {1: 2})
    files = {NOV: update_file((1, 2)), WEEK_1207: update_file(), DAY_1214: update_file()}
    src = online(tmp_path, root, "2026-12-15", files, {1: (2, "11/23/2026")})
    src.site.files[spl_release.FILE_HOST + NOV].honor = False
    s = update.run(last, st, tmp_path / "work", src, log=lambda s: None)
    assert s["status"] == "stopped" and s["stopped_because"] == "dailymed_look_back_unreadable"
    assert "the look-back was not read: " in weekly.report(s)


def test_nothing_to_look_back_for_makes_no_request(tmp_path):
    root, last, st = last_version(tmp_path, {1: 1, 2: 4})
    export(root, "2026-12-15", {1: 2, 2: 4})  # label 1's new version is in the day's own file
    files = {NOV: update_file((1, 1)), WEEK_1207: update_file(), DAY_1214: update_file((1, 2))}
    src = online(tmp_path, root, "2026-12-15", files, {1: (2, "12/14/2026"), 2: (4, "01/05/2026")})
    s = update.run(last, st, tmp_path / "work", src, log=lambda s: None)
    assert s["status"] == "ready" and s["moved"] == {}
    assert s["look_back"]["looked_for"] == 0 and s["look_back"]["files"] == {}
    assert ranges_asked(src, NOV) == []
    assert src.client.budget.calls == 3  # the page and the two files of the days since
    assert "0 labels looked for, 0 found; no file read; kept `unlisted`: 0" in weekly.report(s)


def test_every_label_looked_for_and_not_found_has_its_reason(tmp_path):
    numbers = range(1, 10)
    root, last, st = last_version(tmp_path, dict.fromkeys(numbers, 1))
    export(root, "2026-12-15", dict.fromkeys(numbers, 2))
    files = {
        # label 2's version came on 11-30: the month's file and the week's both hold it
        NOV: update_file((1, 2), (2, 2), (3, 2, OTHER_GUIDE)),
        WEEK_1130: update_file((2, 2)),
        WEEK_1207: update_file((8, 1)),
        DAY_1214: update_file((2, 3), (4, 3)),
    }
    rows = {
        1: (2, "11/23/2026"),  # found
        2: (3, "12/14/2026"),  # replaced since, its version found
        3: (2, "11/23/2026"),  # found, and its guide has other words
        4: (3, "12/14/2026"),  # replaced since, its version in no file
        5: (2, "12/01/2026"),  # the week's file does not hold it
        6: (2, "2026-11-23"),  # a date in another form
        # 7: no longer on DailyMed's list
        8: (2, "12/08/2026"),  # in a week this update reads whole, which does not hold it
        9: (2, "12/15/2026"),  # no file for that day yet
    }
    src = online(tmp_path, root, "2026-12-15", files, rows)
    s = update.run(last, st, tmp_path / "work", src, log=lambda s: None)
    got = configurations(tmp_path / "work" / "tables")
    assert [n for n in numbers if got[sid(n)][0] == "current"] == [1, 2]
    assert got[sid(3)][1] == "patient_text_differs" and got[sid(4)][1] == "other_version"
    back = s["look_back"]
    assert back["looked_for"] == 8 and back["found"] == 3  # 9 is the next update's to read
    assert back["kept_unlisted"] == {
        "no_upload_date": 1,
        "not_in_the_file": 2,
        "not_on_dailymeds_list": 1,
        "patient_text_differs": 1,
        "replaced_on_dailymed": 1,
    }
    assert set(back["files"]) == {NOV, WEEK_1130}  # the week read whole is not opened again
    assert s["fell_although_served"] == {
        "labels": 5,
        "by_reason": {
            "no_upload_date": 1,
            "not_in_the_file": 2,
            "patient_text_differs": 1,
            "uploaded_after_the_last_file": 1,
        },
    }
    rows = pq.read_table(tmp_path / "work" / "structure" / "structure.parquet").to_pylist()
    twice = [r["section"] for r in rows if r["set_id"] == sid(2) and r["version"] == 2]
    assert len(twice) == len(set(twice)) > 0  # a version two files hold is taken once
    text = weekly.report(s)
    assert "8 labels looked for, 3 found; 2 files read" in text
    assert "1 replaced on DailyMed by a newer version" in text and "_" not in text.split("(1 ")[-1]
    assert "1 uploaded after the last file DailyMed has posted" in text


def test_the_next_version_brings_back_the_labels_0_2_3_dropped(tmp_path, monkeypatch):
    """0.2.3 in miniature. DailyMed published two new versions on 2026-11-23, openFDA's export
    had them only weeks later, and the update of that day, without a look-back, dropped both
    labels. One has been replaced on DailyMed since."""
    root, last, st = last_version(tmp_path, {1: 1, 2: 1, 5: 1})
    export(root, "2026-12-15", {1: 2, 2: 2, 5: 1})
    nov = update_file((1, 2), (2, 2))
    files = {NOV: nov, WEEK_1207: update_file(), DAY_1214: update_file((2, 3))}
    rows = {1: (2, "11/23/2026"), 2: (3, "12/14/2026"), 5: (1, "01/05/2026")}
    src = online(tmp_path, root, "2026-12-15", files, rows)
    with monkeypatch.context() as m:
        m.setattr(update, "plan_look_back", lambda *a: update.LookBack([], {}, {}))
        s = update.run(last, st, tmp_path / "work", src, log=lambda s: None)
    assert s["status"] == "ready" and s["moved"] == {"current_to_unlisted": 2}
    assert s["fell_although_served"] == {"labels": 1, "by_reason": {"other_version": 1}}
    # it is published, and the next run starts from the published pack
    built = tmp_path / "work" / "tables"
    _nci_tables(built, tmp_path)
    codes.build(built, log=lambda s: None)
    pack.build_pack(built, tmp_path / "pack", "0.2.3", today=lambda: "2026-12-15")
    prev_tables, prev_structure = update.previous_from_pack(tmp_path / "pack", tmp_path / "prev")
    export(root, "2026-12-21", {1: 2, 2: 2, 5: 1})
    files = {
        NOV: nov,
        WEEK_1207: update_file(),
        "dm_spl_weekly_update_121426_121826.zip": update_file((2, 3)),
    }
    src = online(tmp_path, root, "2026-12-21", files, rows)
    s = update.run(prev_tables, prev_structure, tmp_path / "next", src, log=lambda s: None)
    assert s["status"] == "ready" and s["moved"] == {"unlisted_to_current": 2}
    got = configurations(tmp_path / "next" / "tables")
    assert {got[sid(n)] for n in (1, 2, 5)} == {("current", None)}
    back = s["look_back"]
    assert (back["after"], back["through"]) == ("2026-11-13", "2026-12-14")
    assert (back["looked_for"], back["same_version_served"], back["found"]) == (2, 1, 2)
    assert back["kept_unlisted"] == {} and s["fell_although_served"]["labels"] == 0


def test_the_days_the_look_back_covers():
    f = {u.name: u for u in update.daily_updates(_item(NOV, "7", "1MB", "0" * 32))}
    lst = listed.Listings(
        dailymed_versions=dict.fromkeys("abcde", 2),
        dailymed_uploaded={
            "a": "2026-11-13",  # the full release's own day: the release holds it
            "b": "2026-11-16",
            "c": "2026-11-26",
            "d": "2026-11-27",  # after the last day read: an update file of this run holds it
        },
    )
    labels = [{"set_id": x.upper(), "version": 2} for x in "abcd"]
    labels += [{"set_id": "e", "version": None}, {"set_id": "x", "version": 2}]

    def plan(need="abcdex", other=(), read=()):
        return update.plan_look_back(
            labels, set(need), set(other), lst, list(f.values()), list(read), "2026-11-13",
            "2026-11-26",
        )  # fmt: skip

    assert plan().wanted == {NOV: {"b", "c"}} and plan().same_version_served == 2
    assert plan(need="b").wanted == {NOV: {"b"}}  # a label with structure is never looked for
    assert plan(other="x").labels["x"] == "not_on_dailymeds_list"
    assert "x" not in plan().labels  # DailyMed never held it: nothing to look back for
    again = plan(read=f.values())
    assert again.files == [] and again.labels == dict.fromkeys("bc", "not_in_the_file")


@pytest.mark.parametrize(("max_calls", "expected"), [(200, (1, 12)), (34, (1, 10)), (21, (1, 1))])
def test_the_calls_left_are_shared_between_the_files(tmp_path, max_calls, expected):
    # 12 wanted members in the month's file, each beside one not wanted; one in the week's
    nov = update_file(*[(n, 2) for n in range(1, 25)])
    src = online(
        tmp_path, tmp_path, "2026-12-15", {NOV: nov, WEEK_1130: update_file((30, 2))}, {}, max_calls
    )
    files = src.dailymed_choice("2026-12-04", "2026-12-04").listed
    back = update.LookBack(
        files, {NOV: {sid(n) for n in range(1, 25, 2)}, WEEK_1130: {sid(30)}}, {}
    )
    _paths, counts = src.dailymed_look_back(back)
    assert (counts[WEEK_1130]["ranges"], counts[NOV]["ranges"]) == expected
    assert counts[NOV]["members"] == 12 and list(counts) == [WEEK_1130, NOV]  # the smallest first
