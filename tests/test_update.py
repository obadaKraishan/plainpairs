"""The weekly update, on invented exports only (no network)."""

import copy
import json

import pyarrow.parquet as pq
import pytest

from plainpairs import tables, update
from tests.label_samples import PLR_WITH_GUIDE
from tests.test_pack import made  # noqa: F401  (the fixture)
from tests.test_release import built, write_structure  # noqa: F401
from tests.test_tables import records, write_export

H = "https://dailymed-data.nlm.nih.gov/public-release-files/"
PAGE = (
    "<html><body><ul>"
    f'<li>dm_spl_daily_update_11132026.zip [ <a href="{H}dm_spl_daily_update_11132026.zip">'
    "HTTPS</a> / FTP ] Number of labels: 377 File size: 167.70MB MD5 checksum: "
    "54d898d11f243fa10852c60e869200c5</li>"
    f'<li>dm_spl_daily_update_11142026.zip [ <a href="{H}dm_spl_daily_update_11142026.zip">'
    "HTTPS</a> / FTP ] Number of labels: 154 File size: 72.15MB MD5 checksum: "
    "61321cc4a6d6849c94783e174ac787ba</li>"
    "<li>dm_spl_weekly_update_110226_110626.zip [ HTTPS / FTP ] Number of labels: 1,590</li>"
    "</ul></body></html>"
)


def _item(name, n, size, md5):
    return (
        f'<li>{name} [ <a href="{H}{name}">HTTPS</a> / FTP ] Number of labels: {n} '
        f"File size: {size} MD5 checksum: {md5}</li>"
    )


#: The page as it looked on 2026-11-26 (invented checksums): three weekly files, then the
#: current week day by day.
PAGE_WEEKS = (
    "<html><body><ul>"
    + _item("dm_spl_weekly_update_111626_112026.zip", "1,263", "466.69MB", "a" * 32)
    + _item("dm_spl_weekly_update_110926_111326.zip", "1,201", "491.41MB", "b" * 32)
    + _item("dm_spl_weekly_update_110226_110626.zip", "1,590", "679.93MB", "c" * 32)
    + _item("dm_spl_daily_update_11252026.zip", "187", "78.18MB", "d" * 32)
    + _item("dm_spl_daily_update_11242026.zip", "0", "25.18MB", "e" * 32)
    + _item("dm_spl_daily_update_11232026.zip", "955", "432.28MB", "f" * 32)
    + "<li>dm_spl_weekly_update_103026_110326.zip [ HTTPS / FTP ] Number of labels: 9</li>"
    + "</ul></body></html>"
)


def test_daily_updates_are_read_and_chosen_by_day():
    files = update.daily_updates(PAGE)
    assert [(f.day, f.labels, f.size_text) for f in files] == [
        ("2026-11-13", 377, "167.70MB"),
        ("2026-11-14", 154, "72.15MB"),
    ]
    assert [f.day for f in update.choose(files, "2026-11-13", "2026-11-20")] == ["2026-11-14"]
    assert files[1].size_bytes_upper == int(72.15 * 2**20)
    assert files[0].kind == "daily" and files[0].days == ["2026-11-13"]


def test_weekly_files_are_read_and_fill_the_weeks_no_longer_listed_by_day():
    files = update.daily_updates(PAGE_WEEKS)
    weekly = [f for f in files if f.kind == "weekly"]
    assert [(f.first_day, f.day, f.labels) for f in weekly] == [
        ("2026-11-02", "2026-11-06", 1590),
        ("2026-11-09", "2026-11-13", 1201),
        ("2026-11-16", "2026-11-20", 1263),
    ]  # the unlinked one is left out
    chosen = update.choose(files, "2026-11-13", "2026-11-26")
    assert [f.name for f in chosen] == [
        "dm_spl_weekly_update_111626_112026.zip",
        "dm_spl_daily_update_11232026.zip",
        "dm_spl_daily_update_11242026.zip",
        "dm_spl_daily_update_11252026.zip",
    ]
    c = update.coverage(files, chosen, "2026-11-13", "2026-11-26")
    assert c["weekdays"] == 9 and c["weekdays_covered"] == 8
    assert c["weekdays_missing"] == [] and c["weekdays_without_file"] == ["2026-11-26"]


def _week(first, last, name="w"):
    return update.UpdateFile(name, "u", last, 1, "1MB", "0" * 32, first, "weekly")


def _day(day, name=None):
    return update.UpdateFile(name or f"d{day}", "u", day, 1, "1MB", "0" * 32)


def test_a_week_listed_both_ways_is_read_once_from_its_weekly_file():
    # DailyMed posts the new weekly file while it still lists the week's daily files: the week
    # is read once, from the weekly file, and no day of it is left uncovered.
    files = [_week("2026-11-16", "2026-11-20", "w1"), _week("2026-11-23", "2026-11-27", "w2")]
    files += [_day("2026-11-23"), _day("2026-11-24"), _day("2026-11-25")]
    chosen = update.choose(files, "2026-11-20", "2026-11-27")
    assert [f.name for f in chosen] == ["w2"]
    c = update.coverage(files, chosen, "2026-11-20", "2026-11-27")
    assert c["weekdays_missing"] == [] and c["weekdays_covered"] == 5


def test_thanksgiving_with_no_file_never_stops_a_run():
    """A holiday with no DailyMed file (invented: DailyMed did list one for 2026-11-26, a day
    later). None of the pages the next runs may meet stops them."""
    weeks = [_week("2026-11-09", "2026-11-13"), _week("2026-11-16", "2026-11-20", "w1120")]
    # 2026-11-27: the week is listed day by day, with no file for 11-26 (and none yet for 11-27).
    page = [*weeks, _day("2026-11-23"), _day("2026-11-24"), _day("2026-11-25")]
    chosen = update.choose(page, "2026-11-25", "2026-11-27")
    c = update.coverage(page, chosen, "2026-11-25", "2026-11-27")
    assert chosen == [] and c["weekdays_missing"] == []
    assert c["weekdays_without_file"] == ["2026-11-26", "2026-11-27"]
    # 2026-11-30: the week has become one weekly file, which covers 11-26 within its range.
    page = [*weeks, _week("2026-11-23", "2026-11-27", "w1127")]
    chosen = update.choose(page, "2026-11-25", "2026-11-30")
    c = update.coverage(page, chosen, "2026-11-25", "2026-11-30")
    assert [f.name for f in chosen] == ["w1127"] and c["weekdays_missing"] == []
    assert c["weekdays_without_file"] == ["2026-11-30"]
    # In between: the weekly file and the week's daily files listed together.
    page = [*page, _day("2026-11-23"), _day("2026-11-24"), _day("2026-11-25")]
    chosen = update.choose(page, "2026-11-25", "2026-11-30")
    c = update.coverage(page, chosen, "2026-11-25", "2026-11-30")
    assert [f.name for f in chosen] == ["w1127"] and c["weekdays_missing"] == []
    # A later run that starts after the holiday (11-27 read from a daily file) never meets it.
    page = [*weeks, _day("2026-11-23"), _day("2026-11-24"), _day("2026-11-25"), _day("2026-11-27")]
    chosen = update.choose(page, "2026-11-25", "2026-11-27")
    c = update.coverage(page, chosen, "2026-11-25", "2026-11-27")
    assert [f.day for f in chosen] == ["2026-11-27"] and c["weekdays_without_file"] == [
        "2026-11-26"
    ]


def test_a_week_no_longer_listed_stops_the_update():
    files = update.daily_updates(PAGE_WEEKS)
    chosen = update.choose(files, "2026-10-28", "2026-11-26")
    c = update.coverage(files, chosen, "2026-10-28", "2026-11-26")
    assert c["weekdays_missing"] == ["2026-10-29", "2026-10-30"]
    assert update.coverage([], [], "2026-11-13", "2026-11-16")["weekdays_missing"] == ["2026-11-16"]


def _listing(date, n_parts):
    return {
        "results": {
            "drug": {
                "label": {
                    "export_date": date,
                    "partitions": [
                        {
                            "display_name": f"Drug Label (part {i} of {n_parts})",
                            "file": f"x{i}",
                            "size_mb": 0,
                            "records": 0,
                        }
                        for i in range(1, n_parts + 1)
                    ],
                }
            }
        }
    }


class FakeSources:
    def __init__(self, root, date, n_parts):
        self.root, self.date, self.n = root, date, n_parts
        self.asked = []
        # one daily file for each weekday of the span (none downloaded): the days are covered
        self.files = [
            update.UpdateFile(f"d{i}", "u", f"2026-11-{i:02d}", 0, "1MB", "0" * 32)
            for i in range(14, 28)
        ]

    def listing(self):
        return _listing(self.date, self.n)

    def label_parts(self, listing):
        return tables.parts_from_manifest(self.root, self.date)

    def listings(self, listing):
        return None, None

    def dailymed_choice(self, after, until):
        self.asked.append((after, until))
        return update.UpdateChoice([], update.coverage(self.files, [], after, until))

    def dailymed_download(self, choice):
        return []

    def dailymed_members(self, choice, need):
        self.need = need
        return [], {}


def _previous(tmp_path):
    root = write_export(tmp_path / "bulk")
    parts = tables.parts_from_manifest(root, "2026-11-13")
    bare = tmp_path / "bare"
    tables.Builder(parts, bare, "2026-11-13", log=lambda s: None).run()
    labels = pq.read_table(bare / "labels.parquet").to_pylist()
    st = write_structure(tmp_path / "prev-structure", labels, unlisted={labels[-1]["set_id"]})
    prev = tmp_path / "prev"
    tables.Builder(parts, prev, "2026-11-13", log=lambda s: None, structure_dir=st).run()
    return root, prev, st, labels


def test_an_update_with_no_newer_export_does_nothing(tmp_path):
    root, prev, st, _labels = _previous(tmp_path)
    s = update.run(prev, st, tmp_path / "work", FakeSources(root, "2026-11-13", 2))
    assert s["status"] == "no_new_export"
    assert json.loads((tmp_path / "work" / "summary.json").read_text())["status"] == "no_new_export"


def test_an_update_to_a_newer_invented_export(tmp_path):
    root, prev, st, _labels = _previous(tmp_path)
    parts = records()
    changed = copy.deepcopy(PLR_WITH_GUIDE)
    changed["version"] = str(int(changed["version"]) + 1)
    changed["spl_medguide"] = [changed["spl_medguide"][0] + " An invented new sentence."]
    fresh = copy.deepcopy(PLR_WITH_GUIDE)
    fresh.update(id="doc-new", set_id="set-newx")
    parts[0][0] = changed
    parts[1] = [r for r in parts[1] if r["set_id"] != "set-iiii"] + [fresh]  # set-iiii withdrawn
    write_export(root, "2026-11-20", parts)
    src = FakeSources(root, "2026-11-20", 2)
    s = update.run(prev, st, tmp_path / "work", src, timer=iter(range(100)).__next__)
    assert src.asked == [("2026-11-13", "2026-11-20")]
    assert s["status"] == "ready" and s["release_check"] == "passed"
    assert s["new_export"] == "2026-11-20"
    assert s["changes"].get("new_label") == 1
    assert s["changes"].get("withdrawn") == 1
    assert s["changes"].get("texts_changed", 0) + s["changes"].get("new_version_same_texts", 0) >= 1
    assert s["moved"].get("current_to_unlisted") == 1
    assert s["structure_rows_new"] == 0 and s["structure_rows_carried"] > 0
    assert s["dailymed_coverage"]["weekdays_missing"] == []
    assert (tmp_path / "work" / "changes.parquet").exists()
    assert (tmp_path / "work" / "tables" / "codes.parquet").exists()
    text = json.dumps(s)
    assert "invented new sentence" not in text  # counts only


def test_an_update_stops_before_any_download_when_a_week_is_missing(tmp_path):
    root, prev, st, _labels = _previous(tmp_path)
    write_export(root, "2026-11-20", records())
    src = FakeSources(root, "2026-11-20", 2)
    src.files = []
    src.label_parts = None  # would fail if called
    s = update.run(prev, st, tmp_path / "work", src)
    assert s["status"] == "stopped" and s["stopped_because"] == "dailymed_update_files_missing"
    assert s["dailymed_coverage"]["weekdays_missing"] == [
        "2026-11-16",
        "2026-11-17",
        "2026-11-18",
        "2026-11-19",
        "2026-11-20",
    ]


class FilesSources(FakeSources):
    """DailyMed lists a weekly file and two daily ones; none is downloaded (no zip to read)."""

    def dailymed_choice(self, after, until):
        listed = [
            update.UpdateFile("w", "u", "2026-11-20", 0, "1MB", "0" * 32, "2026-11-16", "weekly"),
            update.UpdateFile("d1", "u", "2026-11-23", 0, "1MB", "0" * 32),
            update.UpdateFile("d2", "u", "2026-11-24", 0, "1MB", "0" * 32),
        ]
        chosen = update.choose(listed, after, until)
        return update.UpdateChoice(chosen, update.coverage(listed, chosen, after, until))


def test_the_update_records_the_full_release_and_the_last_day_read(tmp_path):
    root, prev, st, _labels = _previous(tmp_path)
    write_export(root, "2026-11-26", records())
    s = update.run(prev, st, tmp_path / "work", FilesSources(root, "2026-11-26", 2))
    assert s["status"] == "ready"
    assert s["dailymed_full_release"] == "2026-11-13"
    assert s["dailymed_updates_through"] == "2026-11-24"  # not the export day: no file for it
    written = json.loads((tmp_path / "work" / "tables" / "build_summary.json").read_text())
    assert written["structure"]["release_date"] == "2026-11-24"
    assert written["dailymed"] == {
        "full_release": "2026-11-13",
        "updates_through": "2026-11-24",
        "update_files": ["w", "d1", "d2"],
        "look_back_files": [],
    }


def test_the_card_names_the_full_release_and_the_update_files():
    from plainpairs import pack

    src = {
        "dailymed_release": "2026-11-24",
        "dailymed_full_release": "2026-11-13",
        "dailymed_updates_through": "2026-11-24",
    }
    assert pack.dailymed_words(src) == "2026-11-13, with its update files through 2026-11-24"
    assert pack.dailymed_words({"dailymed_release": "2026-11-13"}) == "2026-11-13"


def test_previous_from_a_pack(tmp_path):
    from plainpairs import codes, pack

    _root, prev, _st, _labels = _previous(tmp_path)
    from tests.test_release import _nci_tables

    _nci_tables(prev, tmp_path)
    codes.build(prev, log=lambda s: None)
    p = tmp_path / "pack"
    pack.build_pack(prev, p, "0.1.0", today=lambda: "2026-11-15")
    tdir, sdir = update.previous_from_pack(p, tmp_path / "from-pack")
    t = pq.read_table(tdir / "labels.parquet")
    assert t.num_rows == pq.read_table(prev / "labels.parquet").num_rows
    rows = pq.read_table(sdir / "structure.parquet").to_pylist()
    assert rows and all(r["structured"]["xml_match"] == "exact" for r in rows)
    assert json.loads((tdir / "build_summary.json").read_text())["export_date"] == "2026-11-13"
    assert (tdir / "nci_text.parquet").exists() and (tdir / "nci_summaries.parquet").exists()


def _active(path):
    from pathlib import Path

    text = Path(path).read_text(encoding="utf-8")
    return "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))


def test_the_weekly_workflow_is_one_job_with_the_token_in_one_step():
    import re

    wf = _active(".github/workflows/weekly-update.yml")
    # every action pinned to a full commit SHA (the stop issue's workflow is local)
    for uses in re.findall(r"uses: (\S+)", wf):
        assert uses.startswith("./.github/workflows/") or re.fullmatch(
            r"[\w./-]+@[0-9a-f]{40}", uses
        ), uses
    assert "\npermissions: {}\n" in wf and "pull_request" not in wf.split("\njobs:")[0]
    assert "upload-artifact" not in wf and wf.count("environment: release") == 1
    # HF_TOKEN is read in exactly one place: the delivery step's own env
    assert wf.count("secrets.HF_TOKEN") == 1
    steps = re.split(r"\n      - ", wf.split("\n  report:")[0])
    holder = [st for st in steps if "secrets.HF_TOKEN" in st]
    assert len(holder) == 1 and holder[0].startswith("name: Deliver as a draft pull request")
    assert "--create-pr" in holder[0]
    check = next(st for st in steps if st.startswith("name: Check the pull request signed out"))
    assert "HF_TOKEN" not in check and "pr-check" in check
    # switched on and off as one: the schedule exactly when delivery is on
    on = re.search(r'^  DELIVERY_ENABLED: "(true|false)"$', wf, re.M).group(1)
    assert ("schedule:" in wf.split("\npermissions:")[0]) == (on == "true")
    # early on Monday, clear of openFDA's overnight publication even when GitHub starts it late
    assert re.findall(r'cron: "([^"]+)"', wf) == (["23 2 * * 1"] if on == "true" else [])
    # room for two attempts (two full exports), DailyMed's files and the look-back's ranges, and
    # time for the wait
    assert "--max-calls 200 --max-bytes 7000000000" in wf
    assert (
        int(re.search(r"timeout-minutes: (\d+)", wf).group(1)) * 60 >= update.RETRY_WAIT + 3 * 3600
    )
    issue = _active(".github/workflows/failure-issue.yml")
    assert "\npermissions: {}\n" in issue and "issues: write" in issue
    assert "contents: write" not in issue and "secrets." not in issue


def test_the_card_says_how_to_load_a_weekly_version(made):  # noqa: F811
    from plainpairs import access

    _out, p, m = made
    card = (p / "README.md").read_text(encoding="utf-8")
    assert "**Which version.**" in card and 'revision="COMMIT"' in card
    assert "**Which version.**" not in access.start_here_section(m, kaggle=True)


# --- a month's end: DailyMed folds a month's weekly files into one monthly file ---------------

#: The page as it looked on 2026-12-09 (invented checksums): monthly files for October and
#: November, the week that runs into December, and the current week day by day.
PAGE_DEC = (
    "<html><body><ul>"
    + _item("dm_spl_monthly_update_nov2026.zip", "5,993", "2.41GB", "1" * 32)
    + _item("dm_spl_monthly_update_oct2026.zip", "4,131", "1.67GB", "2" * 32)
    + _item("dm_spl_weekly_update_113026_120426.zip", "1,158", "559.92MB", "3" * 32)
    + _item("dm_spl_daily_update_12072026.zip", "570", "216.91MB", "4" * 32)
    + _item("dm_spl_daily_update_12082026.zip", "315", "117.51MB", "5" * 32)
    + "<li>dm_spl_monthly_update_sep2026.zip [ HTTPS / FTP ] Number of labels: 9</li>"
    + "</ul></body></html>"
)


def _month(name, first, last):
    return update.UpdateFile(name, "u", last, 1, "1GB", "0" * 32, first, "monthly")


def test_monthly_files_are_read_from_the_page():
    files = update.daily_updates(PAGE_DEC)
    monthly = [f for f in files if f.kind == "monthly"]
    assert [(f.name, f.first_day, f.day, f.labels, f.size_text) for f in monthly] == [
        ("dm_spl_monthly_update_oct2026.zip", "2026-10-01", "2026-10-31", 4131, "1.67GB"),
        ("dm_spl_monthly_update_nov2026.zip", "2026-11-01", "2026-11-30", 5993, "2.41GB"),
    ]  # the unlinked one is left out
    assert monthly[1].size_bytes_upper == int(2.41 * 2**30) and len(monthly[1].days) == 30
    assert update._month("xyz2026") is None


def test_a_gap_day_covered_only_by_a_monthly_file():
    # 0.2.1 read DailyMed through 2026-11-26; on 2026-12-09 the week of 11-23 is gone from the
    # page, folded into November's monthly file, which covers 11-27.
    files = update.daily_updates(PAGE_DEC)
    chosen = update.choose(files, "2026-11-26", "2026-12-09")
    assert [f.name for f in chosen] == [
        "dm_spl_monthly_update_nov2026.zip",
        "dm_spl_weekly_update_113026_120426.zip",
        "dm_spl_daily_update_12072026.zip",
        "dm_spl_daily_update_12082026.zip",
    ]
    c = update.coverage(files, chosen, "2026-11-26", "2026-12-09")
    assert c["weekdays"] == 9 and c["weekdays_covered"] == 8
    assert c["weekdays_by_kind"] == {"weekly": 5, "daily": 2, "monthly": 1}
    assert c["weekdays_missing"] == [] and c["weekdays_without_file"] == ["2026-12-09"]
    assert {f["kind"] for f in c["files"]} == {"monthly", "weekly", "daily"}


def test_a_gap_day_no_file_covers_still_stops():
    files = [
        f for f in update.daily_updates(PAGE_DEC) if f.name != "dm_spl_monthly_update_nov2026.zip"
    ]
    chosen = update.choose(files, "2026-11-26", "2026-12-09")
    assert all(f.kind != "monthly" for f in chosen)  # October's file holds none of those days
    c = update.coverage(files, chosen, "2026-11-26", "2026-12-09")
    assert c["weekdays_missing"] == ["2026-11-27"]
    assert c["weekdays_by_kind"] == {"weekly": 5, "daily": 2, "monthly": 0}


def test_a_month_still_listed_week_by_week_is_read_from_its_weekly_files():
    # Early in December: November's monthly file is up, its weekly files are still listed.
    files = [
        _month("nov", "2026-11-01", "2026-11-30"),
        _week("2026-11-16", "2026-11-20", "w1120"),
        _week("2026-11-23", "2026-11-27", "w1127"),
        _week("2026-11-30", "2026-12-04", "w1204"),
    ]
    chosen = update.choose(files, "2026-11-20", "2026-12-04")
    assert [f.name for f in chosen] == ["w1127", "w1204"]  # nothing is read twice
    c = update.coverage(files, chosen, "2026-11-20", "2026-12-04")
    assert c["weekdays_by_kind"] == {"weekly": 10, "daily": 0, "monthly": 0}
    assert c["weekdays_missing"] == []


def test_a_monthly_file_covers_only_the_days_no_other_file_covers():
    files = [_month("oct", "2026-10-01", "2026-10-31"), _month("nov", "2026-11-01", "2026-11-30")]
    files += [_week("2026-11-30", "2026-12-04", "w1204"), _day("2026-12-07")]
    chosen = update.choose(files, "2026-10-29", "2026-12-07")
    assert [f.name for f in chosen] == ["oct", "nov", "w1204", "d2026-12-07"]
    c = update.coverage(files, chosen, "2026-10-29", "2026-12-07")
    # 10-30, then November's 20 weekdays but 11-30 (in the weekly file), then 12-01 to 12-07
    assert c["weekdays_by_kind"] == {"weekly": 5, "daily": 1, "monthly": 21}
    assert c["weekdays_missing"] == []


def test_the_members_a_monthly_file_must_give():
    from plainpairs import remote_zip as rz

    def m(i, name, size=10, is_dir=False):
        return rz.Member(i, name, 0, size, size, 0, i * 100, i * 100 + 50, is_dir)

    a, b = "00000000-0000-4000-8000-000000000001", "00000000-0000-4000-8000-000000000002"
    members = [
        m(1, "prescription/", is_dir=True),
        m(2, f"prescription/20261127_{a}.zip"),
        m(3, f"otc/20261127_{b}.zip"),
        m(4, "other/mapping.zip"),
        m(5, "readme.txt"),
        m(6, f"prescription/20261128_{a.upper()}.zip", size=10**9),  # over the reader's limit
    ]
    assert [x.index for x in update.members_needed(members, {a})] == [2, 4]
    assert [x.index for x in update.members_needed(members, set())] == [4]


def test_the_set_ids_still_needed(tmp_path):
    import pyarrow as pa

    from plainpairs import structure

    def index(folder, rows):
        folder.mkdir()
        pq.write_table(pa.Table.from_pylist(rows, structure.INDEX_SCHEMA), folder / "index.parquet")

    index(tmp_path / "prev", [{"set_id": "a", "version": 1, "version_match": True}])
    index(
        tmp_path / "new",
        [
            {"set_id": "b", "version": 3, "version_match": True},
            {"set_id": "c", "version": 1, "version_match": False},  # another version than wanted
        ],
    )
    labels = [
        {"set_id": "A", "version": 1},  # carried
        {"set_id": "b", "version": 3},  # found in a weekly or daily file
        {"set_id": "c", "version": 2},
        {"set_id": "d", "version": 1},
        {"set_id": "a2", "version": 1},
    ]
    got = update.needed_set_ids(tmp_path / "prev", [tmp_path / "new", tmp_path / "none"], labels)
    assert got == {"c", "d", "a2"}


class MonthlySources(FakeSources):
    """DailyMed lists November's monthly file for the gap; its members are asked for."""

    error = None

    def dailymed_choice(self, after, until):
        self.asked.append((after, until))
        listed = [_month("dm_spl_monthly_update_nov2026.zip", "2026-11-01", "2026-11-30")]
        chosen = update.choose(listed, after, until)
        return update.UpdateChoice(chosen, update.coverage(listed, chosen, after, until))

    def dailymed_members(self, choice, need):
        self.need = need
        if self.error:
            raise self.error
        return [], {"dm_spl_monthly_update_nov2026.zip": {"members": 0, "ranges": 0}}


def test_an_update_asks_the_monthly_file_only_for_the_versions_still_needed(tmp_path):
    root, prev, st, labels = _previous(tmp_path)
    parts = records()
    changed = copy.deepcopy(PLR_WITH_GUIDE)
    changed["version"] = str(int(changed["version"]) + 1)
    parts[0][0] = changed
    write_export(root, "2026-11-27", parts)
    src = MonthlySources(root, "2026-11-27", 2)
    s = update.run(prev, st, tmp_path / "work", src)
    assert s["status"] == "ready" and s["release_check"] == "passed"
    assert s["dailymed_coverage"]["weekdays_by_kind"]["monthly"] == 10  # 11-16 to 11-27
    assert s["dailymed_monthly"] == {
        "dm_spl_monthly_update_nov2026.zip": {"members": 0, "ranges": 0}
    }
    unlisted = labels[-1]["set_id"].lower()  # not in the last build's structure
    assert changed["set_id"].lower() in src.need and unlisted in src.need
    carried = {r["set_id"].lower() for r in labels} - {changed["set_id"].lower(), unlisted}
    assert carried and not carried & src.need


def test_a_member_that_fails_its_check_stops_the_update(tmp_path):
    from plainpairs import remote_zip as rz

    root, prev, st, _labels = _previous(tmp_path)
    write_export(root, "2026-11-27", records())
    src = MonthlySources(root, "2026-11-27", 2)
    src.error = rz.MemberCheckFailed(
        "member 2 of 3 (prescription) could not be read whole (CRC-32)."
    )
    s = update.run(prev, st, tmp_path / "work", src)
    assert s["status"] == "stopped" and s["stopped_because"] == "dailymed_member_check_failed"
    assert "CRC-32" in s["dailymed_member_check"]
    assert json.loads((tmp_path / "work" / "summary.json").read_text())["status"] == "stopped"
    assert not (tmp_path / "work" / "tables").exists()  # nothing built, nothing dropped silently
    src.error = rz.RemoteZipError("the file changed size since its directory was read.")
    s = update.run(prev, st, tmp_path / "work2", src)
    assert s["stopped_because"] == "dailymed_monthly_unreadable"


def test_a_stop_names_the_last_versions_dailymed_days(tmp_path):
    root, prev, st, _labels = _previous(tmp_path)
    write_export(root, "2026-11-20", records())
    src = FakeSources(root, "2026-11-20", 2)
    src.files = []
    s = update.run(prev, st, tmp_path / "work", src)
    assert s["stopped_because"] == "dailymed_update_files_missing"
    assert (
        s["dailymed_full_release"] == "2026-11-13" and s["dailymed_updates_through"] == "2026-11-13"
    )


# --- the online sources, on an invented site (no network) -------------------------------------


class Site:
    """DailyMed's page and one monthly file, served from memory (ranges honored or not)."""

    def __init__(self, page, files, honor=True):
        from tests.test_remote_zip import RangeSession

        self.page = page
        self.files = {url: RangeSession(data, honor) for url, data in files.items()}

    def request(self, method, url, headers, timeout, stream):
        from plainpairs import spl_release
        from tests.test_client import FakeResponse

        if url == spl_release.PAGE_URL:
            return FakeResponse(200, self.page.encode())
        return self.files[url].request(method, url, headers, timeout, stream)


def _online(tmp_path, data, honor=True):
    from plainpairs import client as cl
    from plainpairs import spl_release
    from tests.test_client import Clock

    name = "dm_spl_monthly_update_nov2026.zip"
    page = "<html><body><ul>" + _item(name, "7", "1MB", "9" * 32) + "</ul></body></html>"
    site = Site(page, {spl_release.FILE_HOST + name: data}, honor)
    clock = Clock()
    c = cl.PoliteClient(
        log=cl.UsageLog(tmp_path / "usage_log.csv"),
        budget=cl.Budget(max_calls=120, max_bytes=10**9),
        session=site,
        sleep=clock.sleep,
        monotonic=clock.monotonic,
        clock=lambda: "2026-12-09T00:00:00.000Z",
    )
    return update.OnlineSources(
        c, tmp_path / "bulk", tmp_path / "listed", tmp_path / "pages", tmp_path / "updates",
        "2026-12-09", log=lambda s: None,
    )  # fmt: skip


def test_the_online_sources_read_a_monthly_files_members_by_ranges(tmp_path):
    import zipfile

    from tests.test_remote_zip import outer, sid

    src = _online(tmp_path, outer())
    choice = src.dailymed_choice("2026-11-26", "2026-11-27")
    assert not choice.stop and choice.coverage["weekdays_by_kind"]["monthly"] == 1
    assert len(choice.directories["dm_spl_monthly_update_nov2026.zip"].members) == 10
    assert src.dailymed_download(choice) == []  # never downloaded whole
    paths, counts = src.dailymed_members(choice, {sid(2), sid(5)})
    got = counts["dm_spl_monthly_update_nov2026.zip"]
    assert got["members"] == 4  # set 2's two members, set 5's, and the non-label zip
    assert got["route"] == "members by byte ranges" and "not checked" in got["md5"]
    assert got["label_members"] == 7 and got["ranges"] >= 1
    with zipfile.ZipFile(paths[0]) as z:
        assert len(z.namelist()) == 4 and z.testzip() is None
    note = json.loads(paths[0].with_name(paths[0].name + ".json").read_text())
    assert note["sha256"] == got["sha256"] and sid(2) not in json.dumps(note)
    assert paths[0].parent.name == "2026-11-30"
    # nothing needed (and no zip member that is not a label's): nothing read, no file written
    src = _online(tmp_path / "none", outer(extra=False))
    choice = src.dailymed_choice("2026-11-26", "2026-11-27")
    calls = src.client.budget.calls
    paths, counts = src.dailymed_members(choice, set())
    assert paths == [] and counts["dm_spl_monthly_update_nov2026.zip"]["members"] == 0
    assert src.client.budget.calls == calls


def test_a_monthly_file_with_a_bad_member_stops_and_one_not_served_by_ranges_too(tmp_path):
    import io
    import zipfile

    from plainpairs import remote_zip as rz
    from tests.test_remote_zip import outer, sid

    data = bytearray(outer())
    with zipfile.ZipFile(io.BytesIO(bytes(data))) as z:
        info = next(i for i in z.infolist() if sid(3) in i.filename)
    data[info.header_offset + 30 + len(info.filename) + 40] ^= (
        0xFF  # the directory still says otherwise
    )
    src = _online(tmp_path / "a", bytes(data))
    choice = src.dailymed_choice("2026-11-26", "2026-11-27")
    with pytest.raises(rz.MemberCheckFailed):
        src.dailymed_members(choice, {sid(3)})
    assert not list((tmp_path / "a" / "updates").glob("*/*.members-*.zip"))
    src = _online(tmp_path / "b", outer(), honor=False)
    choice = src.dailymed_choice("2026-11-26", "2026-11-27")
    assert choice.stop == "dailymed_monthly_unreadable" and not choice.directories


# --- an export published during a run ----------------------------------------------------------


class PublishingSite:
    """openFDA while it publishes: each reading of the listing moves the site to its next state,
    a listing and the parts then served under the same addresses (as openFDA's are)."""

    def __init__(self, *states):
        self.states = list(states)
        self.listings_read = 0
        self.parts_asked = []

    def request(self, method, url, headers, timeout, stream):
        from plainpairs import bulk
        from tests.test_client import FakeResponse

        if url == bulk.DOWNLOAD_JSON:
            self.listings_read += 1
            return FakeResponse(200, json.dumps(self.states[self.listings_read - 1][0]).encode())
        name = url.rsplit("/", 1)[1]
        self.parts_asked.append((self.listings_read, name))
        return FakeResponse(200, self.states[self.listings_read - 1][1][name])


class PublishingSources(update.OnlineSources):
    """The real listing, parts and checks against a :class:`PublishingSite`; DailyMed lists a
    daily file for each weekday asked about, and none is downloaded."""

    def listings(self, listing):
        return None, None

    def dailymed_choice(self, after, until):
        self.asked = [*getattr(self, "asked", []), (after, until)]
        files = [
            update.UpdateFile(d, "u", d, 0, "1MB", "0" * 32) for d in update._span(after, until)
        ]
        return update.UpdateChoice([], update.coverage(files, [], after, until))

    def dailymed_download(self, choice):
        return []


def _export(tmp_path, day, parts=None):
    """An invented export: its listing, and its parts by file name."""
    from tests.test_bulk import listing

    parts = parts or records()
    folder = write_export(tmp_path / "site", day, parts) / day
    return (
        listing([len(p) for p in parts], sum(len(p) for p in parts), day),
        {p.name: p.read_bytes() for p in folder.glob("*.zip")},
    )


def _publishing(tmp_path, *states):
    from plainpairs import client as cl
    from tests.test_client import Clock

    site, clock = PublishingSite(*states), Clock()
    c = cl.PoliteClient(
        log=cl.UsageLog(tmp_path / "usage_log.csv"),
        budget=cl.Budget(max_calls=120, max_bytes=10**9),
        session=site,
        sleep=clock.sleep,
        monotonic=clock.monotonic,
        clock=lambda: "2026-11-24T00:00:00.000Z",
    )
    src = PublishingSources(
        c, tmp_path / "bulk-online", tmp_path / "listed", tmp_path / "pages", tmp_path / "updates",
        "2026-11-24", log=lambda s: None,
    )  # fmt: skip
    return site, src


def _with_one_more_label():
    parts = records()
    fresh = copy.deepcopy(PLR_WITH_GUIDE)
    fresh.update(id="doc-new", set_id="set-newx")
    parts[1] = [*parts[1], fresh]
    return parts


P1, P2 = "drug-label-0001-of-0002.json.zip", "drug-label-0002-of-0002.json.zip"


def test_an_export_published_during_a_run_is_read_after_a_wait(tmp_path):
    _root, prev, st, labels = _previous(tmp_path)
    old = _export(tmp_path, "2026-11-19")
    named = _export(tmp_path, "2026-11-20", _with_one_more_label())
    newer = _export(tmp_path, "2026-11-23", _with_one_more_label())
    # the listing names the export of 11-20 while every part is still that of 11-19
    site, src = _publishing(tmp_path, (named[0], old[1]), newer)
    waits, said = [], []
    s = update.run(
        prev, st, tmp_path / "work", src, log=said.append, retry_wait=0, sleep=waits.append
    )
    assert s["status"] == "ready" and s["release_check"] == "passed"
    assert s["listed_export"] == s["new_export"] == "2026-11-23"
    assert s["changes"].get("new_label") == 1
    n = sum(len(p) for p in records())
    retry = s["export_retry"]
    assert retry["first_listing"] == {"export_date": "2026-11-20", "total_records": n + 1}
    assert retry["second_listing"] == {"export_date": "2026-11-23", "total_records": n + 1}
    assert retry["waited_seconds"] == 0 and waits == [0]  # one wait, one retry
    assert f"{P1} does not belong to the export of 2026-11-20" in retry["because"]
    assert f"counts a total of {n}, not {n + 1}" in retry["because"]
    assert json.loads((tmp_path / "work" / "summary.json").read_text()) == s
    # everything was chosen again from the second listing: the version check, DailyMed, the parts
    assert src.asked == [("2026-11-13", "2026-11-20"), ("2026-11-13", "2026-11-23")]
    assert site.parts_asked == [(1, P1), (2, P1), (2, P2)] and site.listings_read == 2
    assert any("reading the listing once more" in line for line in said)
    new = pq.read_table(tmp_path / "work" / "tables" / "labels.parquet")
    assert set(new["export_date"].to_pylist()) == {"2026-11-23"}
    assert new.num_rows == len(labels) + 1


def test_parts_still_stale_after_the_wait_stop_the_run(tmp_path):
    from plainpairs import bulk

    _root, prev, st, _labels = _previous(tmp_path)
    old, named = _export(tmp_path, "2026-11-19"), _export(tmp_path, "2026-11-20")
    stale = (named[0], old[1])
    site, src = _publishing(tmp_path, stale, stale, named)
    waits = []
    with pytest.raises(bulk.ExportChanged) as stop:
        update.run(
            prev, st, tmp_path / "work", src, log=lambda s: None, retry_wait=0, sleep=waits.append
        )
    assert str(stop.value) == (
        f"{P1} does not belong to the export of 2026-11-20: last updated '2026-11-19', not "
        "'2026-11-20'. Stop, read the listing again once, and start over from it."
    )
    assert site.listings_read == 2 and waits == [0]  # never a third reading
    s = json.loads((tmp_path / "work" / "summary.json").read_text())
    assert s["status"] == "failed" and s["failed_because"] == str(stop.value)
    assert s["export_retry"]["second_listing"]["export_date"] == "2026-11-20"
    assert not (tmp_path / "work" / "tables").exists()  # nothing was built
    assert not (tmp_path / "work" / "pass1").exists()


def test_a_second_attempt_over_the_call_cap_leaves_the_retry_on_record(tmp_path):
    from plainpairs import client as cl

    _root, prev, st, _labels = _previous(tmp_path)
    old, named = _export(tmp_path, "2026-11-19"), _export(tmp_path, "2026-11-20")
    _site, src = _publishing(tmp_path, (named[0], old[1]), named)
    src.client.budget.max_calls = 4  # the listing, a part, the listing, a part: one part short
    with pytest.raises(cl.CapReached):
        update.run(prev, st, tmp_path / "work", src, log=lambda s: None, retry_wait=0)
    s = json.loads((tmp_path / "work" / "summary.json").read_text())
    assert s["status"] == "failed" and "failed_because" not in s
    assert s["export_retry"]["second_listing"]["export_date"] == "2026-11-20"


def test_a_second_listing_that_is_not_newer_is_no_new_export(tmp_path):
    _root, prev, st, _labels = _previous(tmp_path)
    old, named = _export(tmp_path, "2026-11-19"), _export(tmp_path, "2026-11-20")
    last = _export(tmp_path, "2026-11-13")  # the last version's own export
    site, src = _publishing(tmp_path, (named[0], old[1]), last)
    s = update.run(prev, st, tmp_path / "work", src, log=lambda s: None, retry_wait=0)
    assert s["status"] == "no_new_export" and s["listed_export"] == "2026-11-13"
    assert s["export_retry"]["first_listing"]["export_date"] == "2026-11-20"
    assert s["export_retry"]["second_listing"]["export_date"] == "2026-11-13"
    assert json.loads((tmp_path / "work" / "summary.json").read_text()) == s
    assert site.parts_asked == [(1, P1)]  # no part was asked for after the second listing


def test_parts_of_the_first_attempt_never_mix_into_the_second(tmp_path):
    from plainpairs import bulk

    _root, prev, st, _labels = _previous(tmp_path)
    old = _export(tmp_path, "2026-11-19")
    named = _export(tmp_path, "2026-11-20")
    newer = _export(tmp_path, "2026-11-23", _with_one_more_label())
    # part 1 is already the new one and passes its check; part 2 is not
    half = (named[0], {P1: named[1][P1], P2: old[1][P2]})
    site, src = _publishing(tmp_path, half, newer)
    s = update.run(prev, st, tmp_path / "work", src, log=lambda s: None, retry_wait=0)
    assert s["status"] == "ready" and P2 in s["export_retry"]["because"]
    assert site.parts_asked == [(1, P1), (1, P2), (2, P1), (2, P2)]
    root = tmp_path / "bulk-online"
    assert sorted(p.name for p in root.iterdir()) == ["2026-11-20.set-aside-1", "2026-11-23"]
    rows = bulk.read_manifest(bulk.manifest_path(root, "2026-11-23"))
    assert set(rows) == {P1, P2}
    assert {r["meta_last_updated"] for r in rows.values()} == {"2026-11-23"}
    for name in (P1, P2):
        assert (root / "2026-11-23" / name).read_bytes() == newer[1][name]
    # the first attempt is kept as it was: its good part on its manifest, the stale one beside it
    aside = bulk.read_manifest(root / "2026-11-20.set-aside-1" / "manifest.csv")
    assert set(aside) == {P1}
    assert (root / "2026-11-20.set-aside-1" / P2).read_bytes() == old[1][P2]


def test_the_same_export_is_read_again_once_its_parts_have_caught_up(tmp_path):
    # As on 2026-12-15: the listing already names the new export, its files follow. The second
    # listing may name the same export, so the stale part must not be found on disk again.
    _root, prev, st, _labels = _previous(tmp_path)
    old, named = _export(tmp_path, "2026-11-19"), _export(tmp_path, "2026-11-20")
    half = (named[0], {P1: named[1][P1], P2: old[1][P2]})
    site, src = _publishing(tmp_path, half, named)
    s = update.run(prev, st, tmp_path / "work", src, log=lambda s: None, retry_wait=0)
    assert s["status"] == "ready" and s["new_export"] == "2026-11-20"
    assert s["export_retry"]["first_listing"] == s["export_retry"]["second_listing"]
    assert site.parts_asked == [(1, P1), (1, P2), (2, P1), (2, P2)]
    assert (tmp_path / "bulk-online" / "2026-11-20" / P2).read_bytes() == named[1][P2]


def test_an_ordinary_update_neither_waits_nor_records_a_retry(tmp_path):
    _root, prev, st, _labels = _previous(tmp_path)
    site, src = _publishing(tmp_path, _export(tmp_path, "2026-11-20"))
    s = update.run(prev, st, tmp_path / "work", src, log=lambda s: None, sleep=None)
    assert s["status"] == "ready" and "export_retry" not in s and site.listings_read == 1


@pytest.mark.parametrize(("given", "seconds"), [([], 3600), (["--retry-wait", "2.5"], 150)])
def test_the_command_line_sets_the_wait(tmp_path, monkeypatch, given, seconds):
    from plainpairs import cli

    got = {}

    def fake_run(*args, **kw):
        got.update(kw)
        return {"status": "no_new_export"}

    monkeypatch.chdir(tmp_path)
    (tmp_path / "data" / "raw").mkdir(parents=True)
    monkeypatch.setattr(cli.update, "run", fake_run)
    assert cli.main(["update", "--work", "w", "--since", "2026-11-24T00:00:00Z", *given]) == 0
    assert got["retry_wait"] == seconds
    assert update.RETRY_WAIT == 3600
