"""Two passes of the hand sheet compared. Synthetic sheets with invented text only."""

import csv
import json
import os
import zipfile
from datetime import datetime, timezone

import pytest

from plainpairs import sheet, tables, xlsx
from plainpairs.cli import main

NOTE = "an invented note whose words are never read"
HEADINGS = ("storage", "what_is")
SECTIONS = {"storage": "how_supplied_storage", "what_is": "indications_and_usage"}


def picks(per_key=5):
    out = []
    for h in HEADINGS:
        for i in range(per_key):
            out.append(
                {
                    "set_id": f"set-{h}-{i}",
                    "version": 1,
                    "kind": "medication_guide",
                    "segment_index": i,
                    "heading_key": h,
                    "section": SECTIONS[h],
                    "patient_text_id": f"medication_guide:{h}{i}",
                    "seed": 1,
                    "seg_start": 0,
                    "seg_end": 30,
                }
            )
    return [{**p, "row": n} for n, p in enumerate(out, start=1)]


def ident(p):
    return (p["set_id"], str(p["version"]), p["kind"], int(p["segment_index"]))


def make(tmp_path, name, rows, answers, notes=(), saved=None):
    """Write a blind sheet for ``rows`` with its key, then fill it: ``answers`` and ``notes``
    by pair. ``saved`` adds core properties with that saved time, as Excel writes them."""
    patient = {(p["set_id"], p["kind"]): "What is Zorvan? An invented medicine." for p in rows}
    prescriber = {(p["set_id"], p["section"]): "1 INDICATIONS AND USAGE Invented." for p in rows}
    x, k = tmp_path / f"{name}.xlsx", tmp_path / f"{name}-key.csv"
    sheet.write(rows, patient, prescriber, x, k)
    read = next(s for s in xlsx.read_workbook(x) if not s.hidden).rows
    plain = xlsx.Style()
    filled = [[(c, plain) for c in read[0][1]]]
    for p, (_, cells) in zip(rows, read[1:], strict=True):
        cells = (list(cells) + [""] * 6)[:6]
        cells[4] = answers[ident(p)]
        cells[5] = NOTE if ident(p) in notes else ""
        filled.append([(c, plain) for c in cells])
    xlsx.write_workbook(x, xlsx.Sheet(name="Topic check", rows=filled))
    if saved:
        core = (
            '<cp:coreProperties xmlns:cp="http://schemas.openxmlformats.org/package/2006/'
            'metadata/core-properties" xmlns:dcterms="http://purl.org/dc/terms/">'
            f"<dcterms:modified>{saved}</dcterms:modified></cp:coreProperties>"
        )
        with zipfile.ZipFile(x, "a") as archive:
            archive.writestr("docProps/core.xml", core)
    return x, k


def recheck_rows(rows):
    """The same pairs in a new order, renumbered, as ``sheet-recheck`` writes them."""
    return [{**p, "row": n, "seed": 2} for n, p in enumerate(reversed(rows), start=1)]


def both(tmp_path, first_answers, second_answers, notes1=(), notes2=(), **saved):
    rows = picks()
    one = make(tmp_path, "first", rows, first_answers, notes1, saved.get("first"))
    two = make(tmp_path, "second", recheck_rows(rows), second_answers, notes2, saved.get("second"))
    return (*one, *two)


def answers_by_heading(storage, what_is):
    rows = picks()
    given = list(storage) + list(what_is)
    return {ident(p): a for p, a in zip(rows, given, strict=True)}


def test_kappa_matches_values_worked_by_hand():
    counts = [[4, 1, 0], [1, 2, 1], [0, 1, 0]]
    assert sheet.kappa(counts) == pytest.approx(0.18 / 0.58)
    assert sheet.kappa(counts, linear=True) == pytest.approx(0.14 / 0.34)
    assert sheet.kappa([[3, 0], [0, 2]]) == 1.0
    assert sheet.kappa([[5, 0], [0, 0]]) is None  # chance agreement is complete
    assert sheet.kappa([[0, 0], [0, 0]]) is None
    assert sheet.table([(0, 0), (0, 2), (2, 2)], 3) == [[1, 0, 1], [0, 0, 0], [0, 0, 1]]


def test_the_bootstrap_stays_within_strata_and_repeats_with_its_seed():
    strata = [[(0, 0)] * 5, [(2, 2)] * 5]

    def k(sample):
        return sheet.kappa(sheet.table(sample, 3))

    out = sheet.bootstrap(strata, {"kappa": k}, seed=3, resamples=200)
    assert out["kappa"] == {"bootstrap_95": [1.0, 1.0], "undefined_resamples": 0}
    lone = sheet.bootstrap([[(0, 0)] * 5], {"kappa": k}, seed=3, resamples=50)
    assert lone["kappa"] == {"bootstrap_95": [None, None], "undefined_resamples": 50}
    mixed = [[(0, 0), (0, 1), (1, 1), (2, 2), (2, 1)], [(0, 0), (1, 0), (2, 2), (1, 1), (0, 2)]]
    a = sheet.bootstrap(mixed, {"kappa": k}, seed=20261130, resamples=300)
    assert a == sheet.bootstrap(mixed, {"kappa": k}, seed=20261130, resamples=300)
    assert a != sheet.bootstrap(mixed, {"kappa": k}, seed=1, resamples=300)


def test_agree_scores_two_passes_matched_through_their_keys(tmp_path):
    first = answers_by_heading(["yes"] * 5, ["yes", "partly", "no", "no", "yes"])
    second = answers_by_heading(
        ["yes", "yes", "no", "partly", "no"], ["yes", "partly", "partly", "no", "no"]
    )
    rows = picks()
    notes = {ident(rows[2]), ident(rows[0])}  # storage's third pair disagrees; its first agrees
    paths = both(
        tmp_path,
        first,
        second,
        notes1=notes,
        first="2026-11-15T18:40:24Z",
        second="2026-11-30T14:53:14Z",
    )
    out = sheet.agree(*paths, seed=20261130, resamples=500)
    assert out["pairs"] == 10
    three = out["three_way"]
    assert three["table"]["counts"] == [[3, 1, 3], [0, 1, 0], [0, 1, 1]]
    assert three["agreement"]["agree"] == 5 and three["agreement"]["share"] == 0.5
    assert three["agreement"]["wilson_95"] == list(sheet.wilson(5, 10))
    expected = sheet.kappa([[3, 1, 3], [0, 1, 0], [0, 1, 1]])
    assert three["kappa"]["value"] == round(expected, 3)
    low, high = three["kappa"]["bootstrap_95"]
    assert -1 <= low <= high <= 1
    split = out["release_split"]
    assert split["table"]["counts"] == [[5, 3], [1, 1]]
    assert split["agreement"]["agree"] == 6
    assert split["kappa"]["value"] == round(sheet.kappa([[5, 3], [1, 1]]), 3)
    storage = out["per_heading"]["storage"]
    assert storage["agree"] == 2 and storage["agree_split"] == 3
    assert storage["first"]["rule_status"] == sheet.RULE_RELEASED
    assert (storage["second"]["yes"], storage["second"]["partly"], storage["second"]["no"]) == (
        2,
        1,
        2,
    )
    assert storage["second"]["share_yes_or_partly"] == 0.6
    assert storage["second"]["rule_status"] == sheet.SIMILARITY_ONLY
    assert out["status_differs"] == ["storage"]
    assert not out["per_heading"]["what_is"]["status_differs"]
    assert out["first"]["notes"] == 2 and out["first"]["notes_on_disagreements"] == 1
    assert out["second"]["notes"] == 0
    assert out["gap"] == {"elapsed_days": 14.8, "calendar_days": 15}
    assert out["first"]["saved_from"].startswith("the workbook's saved time")
    flat = json.dumps(out)
    assert NOTE not in flat and "set-" not in flat and "Zorvan" not in flat
    assert list(out["per_heading"]) == ["storage", "what_is"]  # the heading order
    assert sheet.RULE_RELEASED == tables.RULE_RELEASED
    assert sheet.SIMILARITY_ONLY == tables.SIMILARITY_ONLY


def test_readiness_counts_answered_rows_without_counting_each_answer(tmp_path):
    first = answers_by_heading(["yes"] * 5, ["no"] * 5)
    second = dict(first)
    keys = list(second)
    second[keys[0]] = ""
    second[keys[1]] = "maybe"
    paths = both(tmp_path, first, second)
    out = sheet.readiness(*paths)
    assert out["ready"] is False
    assert out["first"]["answered_yes_partly_or_no"] == 10
    assert (out["second"]["answered_yes_partly_or_no"], out["second"]["blank"]) == (8, 1)
    assert out["second"]["other"] == 1
    assert "yes" not in out["second"] and "no" not in out["second"]
    assert out["second"]["saved_from"].startswith("the file's modification time")
    with pytest.raises(sheet.SheetError, match="2 of 10 rows hold no answer"):
        sheet.agree(*paths, resamples=10)


def test_the_saved_time_falls_back_to_the_file_time(tmp_path):
    answers = answers_by_heading(["yes"] * 5, ["yes"] * 5)
    x1, k1, x2, k2 = both(tmp_path, answers, answers)
    os.utime(x1, (1_700_000_000, 1_700_000_000))
    p = sheet.read_pass(x1, k1)
    assert p.saved == datetime.fromtimestamp(1_700_000_000, timezone.utc)
    with zipfile.ZipFile(x2, "a") as archive:
        archive.writestr(
            "docProps/core.xml",
            '<cp:coreProperties xmlns:cp="http://schemas.openxmlformats.org/package/2006/'
            'metadata/core-properties" xmlns:dcterms="http://purl.org/dc/terms/">'
            "<dcterms:modified>not a time</dcterms:modified></cp:coreProperties>",
        )
    assert sheet.read_pass(x2, k2).saved_from.startswith("the file's modification time")


def rewrite_key(path, change):
    with path.open(newline="", encoding="utf-8") as fh:
        rows = list(csv.DictReader(fh))
    rows = change(rows)
    with path.open("w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=sheet.KEY_FIELDS)
        w.writeheader()
        w.writerows(rows)


def test_keys_that_do_not_match_are_refused(tmp_path):
    answers = answers_by_heading(["yes"] * 5, ["no"] * 5)
    x1, k1, x2, k2 = both(tmp_path, answers, answers)
    original = k2.read_text(encoding="utf-8")

    def other_pair(rows):
        rows[0]["segment_index"] = "99"
        return rows

    rewrite_key(k2, other_pair)
    with pytest.raises(sheet.SheetError, match=r"1 only in first-key\.csv, 1 only in second"):
        sheet.agree(x1, k1, x2, k2, resamples=10)
    k2.write_text(original, encoding="utf-8")

    def other_heading(rows):
        rows[0]["heading_key"] = "storage" if rows[0]["heading_key"] != "storage" else "what_is"
        return rows

    rewrite_key(k2, other_heading)
    with pytest.raises(sheet.SheetError, match="differ in heading_key"):
        sheet.readiness(x1, k1, x2, k2)
    k2.write_text(original, encoding="utf-8")

    def twice(rows):
        return [*rows, {**rows[0], "row": "11"}]

    rewrite_key(k2, twice)
    with pytest.raises(sheet.SheetError, match="name the same pair"):
        sheet.readiness(x1, k1, x2, k2)

    def renumbered(rows):
        return [*rows[:-1], {**rows[-1], "row": rows[0]["row"]}]

    k2.write_text(original, encoding="utf-8")
    rewrite_key(k2, renumbered)
    with pytest.raises(sheet.SheetError, match="appears twice"):
        sheet.readiness(x1, k1, x2, k2)

    def shorter(rows):
        return rows[:-1]

    k2.write_text(original, encoding="utf-8")
    rewrite_key(k2, shorter)
    with pytest.raises(sheet.SheetError, match="are not in its key"):
        sheet.readiness(x1, k1, x2, k2)

    def longer(rows):
        return [*rows, {**rows[0], "row": "12", "segment_index": "50"}]

    k2.write_text(original, encoding="utf-8")
    rewrite_key(k2, longer)
    with pytest.raises(sheet.SheetError, match="are not on the sheet"):
        sheet.read_pass(x2, k2)


def test_a_sheet_that_is_not_the_hand_sheet_is_refused(tmp_path):
    x = tmp_path / "other.xlsx"
    xlsx.write_workbook(x, xlsx.Sheet(name="S", rows=[[("Something", xlsx.Style())]]))
    with pytest.raises(sheet.SheetError, match="header row"):
        sheet.read_pass(x, tmp_path / "key.csv")
    plain = xlsx.Style()
    header = [(c, plain) for c in ("Row", "B", "C", "D", "Same topic?", "Note")]
    loose = [("", plain)] * 4 + [("yes", plain)]
    xlsx.write_workbook(x, xlsx.Sheet(name="S", rows=[header, loose]))
    with pytest.raises(sheet.SheetError, match="no row number in column A"):
        sheet.read_pass(x, tmp_path / "key.csv")
    twice = [("1", plain)] + [("", plain)] * 3 + [("yes", plain)]
    xlsx.write_workbook(x, xlsx.Sheet(name="S", rows=[header, twice, twice]))
    with pytest.raises(sheet.SheetError, match="appears twice in column A"):
        sheet.read_pass(x, tmp_path / "key.csv")


def test_the_command_checks_first_and_scores_to_json(tmp_path, capsys):
    first = answers_by_heading(["yes"] * 5, ["partly", "no", "no", "yes", "yes"])
    second = answers_by_heading(["yes", "yes", "partly", "yes", "yes"], ["no"] * 5)
    paths = [str(p) for p in both(tmp_path, first, second, notes2=set(first))]
    assert main(["sheet-agree", *paths, "--check-only"]) == 0
    printed = capsys.readouterr().out
    assert "ready to score" in printed and "10 of 10" in printed
    assert "kappa" not in printed
    out = tmp_path / "agree.json"
    assert main(["sheet-agree", *paths, "--resamples", "100", "--json", str(out)]) == 0
    printed = capsys.readouterr().out
    assert "kappa" in printed and "what_is" in printed
    result = json.loads(out.read_text(encoding="utf-8"))
    assert result["bootstrap"]["resamples"] == 100 and result["second"]["notes"] == 10
    assert NOTE not in out.read_text(encoding="utf-8")
    blank = dict(second)
    blank[next(iter(blank))] = ""
    tmp = tmp_path / "again"
    tmp.mkdir()
    paths = [str(p) for p in both(tmp, first, blank)]
    assert main(["sheet-agree", *paths, "--check-only"]) == 1
    assert "not ready" in capsys.readouterr().out
