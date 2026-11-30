"""The hand sheet: does this prescriber section cover the same topic as this patient segment?

``draw`` picks segments from table C, a fixed number per heading key, with a seed: only
segments whose label has at least one of the sections the heading is mapped to and whose body
is more than one line (at least two sentences and :data:`MIN_WORDS` words), never two rows from
the same distinct patient text anywhere on the sheet, and, where the pool allows, one per
medicine within a key. ``write``
puts them in one .xlsx sheet with the patient segment, the mapped prescriber section (its
first 300 words) and an answer cell with a list (yes, partly, no). The sheet is blind: it
shows no similarity score and no rule name. The key that links each row to its label and
heading is written to a separate CSV, never into the sheet.

``check`` reads the filled sheet with its key and reports, per heading key, the share of
"yes" or "partly" with a 95% Wilson interval, and whether the heading's rule reaches the
release line (80%).

``agree`` scores two passes of the same pairs by one coder (the first sheet and its
``recheck`` copy), matched through their keys: agreement, Cohen's kappa and kappa with linear
weights, over all pairs and on the release rule's split, and per heading key. It reads only
the row number and answer columns, and whether a note was written; never a note's words.
``readiness`` says whether both passes can be scored, without counting any answer's value.
"""

from __future__ import annotations

import csv
import math
import random
import statistics
from collections import defaultdict
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from plainpairs import align, text, xlsx

ANSWERS = ("yes", "partly", "no")
RELEASE_LINE = 0.8
#: A segment body shorter than this (or of one sentence) is "one line" and never drawn.
MIN_WORDS = 20
MIN_SENTENCES = 2
PRESCRIBER_WORDS = 300
MAX_CELL = 32_000
KEY_FIELDS = [
    "row",
    "set_id",
    "version",
    "kind",
    "segment_index",
    "heading_key",
    "section",
    "patient_text_id",
    "seed",
]
SECTION_NAMES = {
    "boxed_warning": "Boxed warning",
    "indications_and_usage": "Indications and usage",
    "dosage_and_administration": "Dosage and administration",
    "contraindications": "Contraindications",
    "warnings_and_precautions": "Warnings and precautions",
    "adverse_reactions": "Adverse reactions",
    "drug_interactions": "Drug interactions",
    "use_in_specific_populations": "Use in specific populations",
    "patient_counseling_information": "Patient counseling information (section 17)",
    "description": "Description",
    "how_supplied_storage": "How supplied, storage and handling",
}


class SheetError(ValueError):
    """The sheet or its key cannot be read as filled."""


def draw(
    pairs: Iterable[dict[str, Any]],
    medicine_of: dict[str, str | None],
    per_key: int = 10,
    seed: int = 20261115,
) -> list[dict[str, Any]]:
    """Pick ``per_key`` segments for every heading key, reproducibly."""
    pool: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for p in pairs:
        if p["heading_key"] in align.MAPPING and p["mapped_present"] and _long_enough(p):
            pool[p["heading_key"]].append(p)
    rng = random.Random(seed)
    picks: list[dict[str, Any]] = []
    used_texts: set[str] = set()
    for key in text.HEADING_KEYS:
        cands = sorted(
            pool.get(key, []), key=lambda p: (p["patient_text_id"], p["set_id"], p["segment_index"])
        )
        one_per_text: dict[str, dict[str, Any]] = {}
        for p in cands:
            if p["patient_text_id"] not in used_texts:
                one_per_text.setdefault(p["patient_text_id"], p)
        cands = list(one_per_text.values())
        rng.shuffle(cands)
        chosen: list[dict[str, Any]] = []
        medicines: set[str] = set()
        for p in cands:  # first pass: a new medicine each time
            med = medicine_of.get(p["set_id"])
            if med and med in medicines:
                continue
            chosen.append(p)
            if med:
                medicines.add(med)
            if len(chosen) == per_key:
                break
        for p in cands:  # then fill up if the pool is small
            if len(chosen) == per_key:
                break
            if p not in chosen:
                chosen.append(p)
        used_texts.update(p["patient_text_id"] for p in chosen)
        picks += [{**p, "section": p["mapped_present"][0], "seed": seed} for p in chosen]
    for i, p in enumerate(picks, start=1):
        p["row"] = i
    return picks


def recheck(
    key_rows: Iterable[dict[str, str]],
    pairs: dict[tuple[str, str, str, int], dict[str, Any]],
    seed: int,
) -> list[dict[str, Any]]:
    """The same pairs as a sheet's key, in a new order drawn with ``seed``, rows renumbered.

    For a second pass by the same coder: only the key (which pairs, never the answers) is read,
    each pair is found again in the build by set id, version, kind and segment index, and its
    heading key and section must be the key's."""
    picks = []
    for k in key_rows:
        ident = (k["set_id"], str(k["version"]), k["kind"], int(k["segment_index"]))
        p = pairs.get(ident)
        if p is None or p["heading_key"] != k["heading_key"]:
            raise SheetError(f"Row {k['row']} of the key is not in the build: {ident}.")
        if k["section"] not in (p.get("mapped_present") or []):
            raise SheetError(f"Row {k['row']}: section {k['section']} is not mapped in the build.")
        picks.append({**p, "section": k["section"], "seed": seed})
    random.Random(seed).shuffle(picks)
    for i, p in enumerate(picks, start=1):
        p["row"] = i
    return picks


def _long_enough(p: dict[str, Any]) -> bool:
    """More than one line: at least two sentences and :data:`MIN_WORDS` words in the body."""
    m = p.get("measures")
    if m is None:  # an older caller without measures: keep the segment
        return True
    return (m.get("words") or 0) >= MIN_WORDS and (m.get("sentences") or 0) >= MIN_SENTENCES


def first_words(s: str, n: int = PRESCRIBER_WORDS) -> str:
    """The first ``n`` words of ``s``, with a note when it is cut."""
    words = s.split()
    if len(words) <= n:
        return s
    return " ".join(words[:n]) + f" [... first {n} of {len(words):,} words]"


def _cell(s: str) -> str:
    return s if len(s) <= MAX_CELL else s[:MAX_CELL] + " [... cut at the cell limit]"


def write(
    picks: list[dict[str, Any]],
    patient_text: dict[tuple[str, str], str],
    prescriber_text: dict[tuple[str, str], str],
    xlsx_path: Path,
    key_path: Path,
) -> Path:
    """Write the blind sheet and, separately, its key."""
    head = xlsx.Style(bold=True, fill="DDEBF7", locked=True)
    locked = xlsx.Style(wrap=True, locked=True)
    open_ = xlsx.Style(wrap=True, locked=False, fill="FFF2CC")
    rows = [
        [
            ("Row", head),
            ("Patient text: heading and segment", head),
            ("Prescriber section", head),
            (f"Prescriber text (first {PRESCRIBER_WORDS} words)", head),
            ("Same topic? (yes, partly, no)", head),
            ("Note (optional)", head),
        ]
    ]
    for p in picks:
        full = patient_text[(p["set_id"], p["kind"])]
        segment = full[p["seg_start"] : p["seg_end"]].strip()
        section = prescriber_text[(p["set_id"], p["section"])]
        rows.append(
            [
                (str(p["row"]), locked),
                (_cell(segment), locked),
                (SECTION_NAMES[p["section"]], locked),
                (_cell(first_words(section)), locked),
                ("", open_),
                ("", open_),
            ]
        )
    sheet = xlsx.Sheet(
        name="Topic check",
        rows=rows,
        widths=(6, 70, 24, 80, 16, 30),
        dropdowns=(
            xlsx.Dropdown(
                column=4,
                first_row=2,
                last_row=len(picks) + 1,
                choices=ANSWERS,
                error="Choose yes, partly or no.",
            ),
        ),
        active_cell="E2",
    )
    xlsx_path.parent.mkdir(parents=True, exist_ok=True)
    xlsx.write_workbook(xlsx_path, sheet)
    with key_path.open("w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=KEY_FIELDS)
        w.writeheader()
        for p in picks:
            w.writerow({k: p[k] for k in KEY_FIELDS})
    return xlsx_path


def wilson(k: int, n: int, z: float = 1.96) -> tuple[float | None, float | None]:
    """The 95% Wilson score interval for ``k`` of ``n``."""
    if n == 0:
        return None, None
    p = k / n
    centre = (p + z * z / (2 * n)) / (1 + z * z / n)
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / (1 + z * z / n)
    return round(centre - half, 3), round(centre + half, 3)


def check(xlsx_path: Path, key_path: Path) -> dict[str, Any]:
    """Shares of "yes or partly" per heading key, from a filled sheet and its key."""
    sheets = [s for s in xlsx.read_workbook(xlsx_path) if not s.hidden]
    if not sheets:
        raise SheetError(f"{xlsx_path} has no visible sheet.")
    rows = sheets[0].rows
    if not rows or rows[0][1][:1] != ("Row",):
        raise SheetError(f"{xlsx_path}: the first row is not the sheet's header row.")
    answers: dict[str, str] = {}
    for _, cells in rows[1:]:
        cells = (*cells, "", "", "", "", "")[:6]
        answers[cells[0].strip()] = cells[4].strip().lower()
    with key_path.open(newline="", encoding="utf-8") as fh:
        key = list(csv.DictReader(fh))
    per: dict[str, dict[str, int]] = defaultdict(
        lambda: {"yes": 0, "partly": 0, "no": 0, "blank": 0, "other": 0}
    )
    for k in key:
        a = answers.get(k["row"], "")
        bucket = a if a in ANSWERS else ("blank" if not a else "other")
        per[k["heading_key"]][bucket] += 1
    out: dict[str, Any] = {}
    for heading, c in per.items():
        n = c["yes"] + c["partly"] + c["no"]
        good = c["yes"] + c["partly"]
        low, high = wilson(good, n)
        out[heading] = {
            **c,
            "answered": n,
            "share_yes_or_partly": round(good / n, 3) if n else None,
            "wilson_95": [low, high],
            "rule": (
                "regulation rule released"
                if n and good / n >= RELEASE_LINE
                else "similarity only, flagged"
            )
            if n
            else "not answered",
        }
    return out


# ------------------------------------------------------------------ two passes compared

#: ``rule_status`` names, as ``tables`` writes them.
RULE_RELEASED, SIMILARITY_ONLY = "rule_released", "similarity_only"
#: The release rule's split: "yes or partly" against "no".
SPLIT = ("yes or partly", "no")
AGREE_SEED = 20261130
RESAMPLES = 10_000
#: The sheet's columns read for scoring (from 0): the row number and the answer; the note
#: column is only checked for whether it holds anything.
ROW_COLUMN, ANSWER_COLUMN, NOTE_COLUMN = 0, 4, 5

Pair = tuple[str, str, str, int]  # set_id, version, kind, segment_index


@dataclass(frozen=True)
class Pass:
    """One filled sheet, read for scoring: each pair's answer (lower case, trimmed) and the
    pairs with a note. ``saved`` is when the workbook was saved, and ``saved_from`` where
    that time was read."""

    file: str
    key: str
    answers: dict[Pair, str]
    notes: frozenset[Pair]
    saved: datetime
    saved_from: str


def _pair(k: dict[str, str]) -> Pair:
    return (k["set_id"], str(k["version"]), k["kind"], int(k["segment_index"]))


def _read_key(path: Path) -> dict[Pair, dict[str, str]]:
    with path.open(newline="", encoding="utf-8") as fh:
        rows = list(csv.DictReader(fh))
    out: dict[Pair, dict[str, str]] = {}
    numbers: set[str] = set()
    for k in rows:
        pair = _pair(k)
        if pair in out:
            raise SheetError(
                f"{path.name}: rows {out[pair]['row']} and {k['row']} name the same pair; "
                "a key lists each pair once."
            )
        if k["row"].strip() in numbers:
            raise SheetError(f"{path.name}: row number {k['row']} appears twice.")
        numbers.add(k["row"].strip())
        out[pair] = k
    return out


def _saved(path: Path) -> tuple[datetime, str]:
    """When the workbook was saved: its own record (Excel, Numbers and LibreOffice write one),
    else the file's modification time."""
    found = xlsx.saved_time(path)
    if found:
        try:
            when = datetime.fromisoformat(found.replace("Z", "+00:00"))
        except ValueError:
            when = None
        if when is not None:
            if when.tzinfo is None:
                when = when.replace(tzinfo=timezone.utc)
            return when.astimezone(timezone.utc), "the workbook's saved time (dcterms:modified)"
    when = datetime.fromtimestamp(path.stat().st_mtime, timezone.utc)
    return when, "the file's modification time (the workbook records no saved time)"


def read_pass(xlsx_path: Path, key_path: Path) -> Pass:
    """A filled sheet's answers and notes by pair, through its key. Only the row number and
    answer columns are read; the note column only as written or not."""
    cells = xlsx.read_columns(xlsx_path, read=(ROW_COLUMN, ANSWER_COLUMN), present=(NOTE_COLUMN,))
    header = cells.get(1, ({}, frozenset()))[0]
    if header.get(ROW_COLUMN, "").strip() != "Row" or not header.get(ANSWER_COLUMN, "").startswith(
        "Same topic"
    ):
        raise SheetError(
            f"{xlsx_path.name}: the first row is not the hand sheet's header row "
            "(A1 'Row', E1 'Same topic? ...')."
        )
    by_row: dict[str, tuple[str, bool]] = {}
    for number, (texts, filled) in cells.items():
        if number == 1:
            continue
        label = texts.get(ROW_COLUMN, "").strip()
        if not label:
            if texts or filled:
                raise SheetError(
                    f"{xlsx_path.name}, sheet row {number}: an answer or a note with no row "
                    "number in column A."
                )
            continue
        if label in by_row:
            raise SheetError(f"{xlsx_path.name}: row number {label} appears twice in column A.")
        by_row[label] = (texts.get(ANSWER_COLUMN, "").strip().lower(), NOTE_COLUMN in filled)
    key = _read_key(key_path)
    in_key = {k["row"].strip() for k in key.values()}
    extra = sorted(set(by_row) - in_key, key=lambda r: (len(r), r))
    if extra:
        raise SheetError(
            f"{xlsx_path.name}: row(s) {', '.join(extra)} are not in its key {key_path.name}."
        )
    missing = sorted(in_key - set(by_row), key=lambda r: (len(r), r))
    if missing:
        raise SheetError(
            f"{xlsx_path.name}: row(s) {', '.join(missing)} of the key {key_path.name} are not "
            "on the sheet."
        )
    saved, source = _saved(xlsx_path)
    return Pass(
        file=xlsx_path.name,
        key=key_path.name,
        answers={pair: by_row[k["row"].strip()][0] for pair, k in key.items()},
        notes=frozenset(pair for pair, k in key.items() if by_row[k["row"].strip()][1]),
        saved=saved,
        saved_from=source,
    )


def _read_both(
    first: Path, first_key: Path, second: Path, second_key: Path
) -> tuple[Pass, Pass, dict[Pair, str]]:
    """Both passes, and each pair's heading key; the two keys must hold the same pairs, each
    with the same heading key and prescriber section."""
    one, two = read_pass(first, first_key), read_pass(second, second_key)
    key1, key2 = _read_key(first_key), _read_key(second_key)
    only1, only2 = set(key1) - set(key2), set(key2) - set(key1)
    if only1 or only2:
        raise SheetError(
            f"The two keys do not hold the same pairs: {len(only1)} only in {first_key.name}, "
            f"{len(only2)} only in {second_key.name}."
        )
    for pair, k in key1.items():
        other = key2[pair]
        for field in ("heading_key", "section"):
            if k[field] != other[field]:
                raise SheetError(
                    f"Row {k['row']} of {first_key.name} and row {other['row']} of "
                    f"{second_key.name} are the same pair but differ in {field} "
                    f"({k[field]} and {other[field]})."
                )
    return one, two, {pair: k["heading_key"] for pair, k in key1.items()}


def _readiness_of(p: Pass) -> dict[str, Any]:
    allowed = sum(a in ANSWERS for a in p.answers.values())
    blank = sum(not a for a in p.answers.values())
    return {
        "file": p.file,
        "key": p.key,
        "saved": p.saved.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "saved_from": p.saved_from,
        "rows": len(p.answers),
        "answered_yes_partly_or_no": allowed,
        "blank": blank,
        "other": len(p.answers) - allowed - blank,
        "notes": len(p.notes),
    }


def readiness(first: Path, first_key: Path, second: Path, second_key: Path) -> dict[str, Any]:
    """Whether both passes can be scored: the pairs match through the keys, and how many
    answers are one of yes, partly or no. Never how many are each."""
    one, two, _ = _read_both(first, first_key, second, second_key)
    out = {"pairs": len(one.answers), "first": _readiness_of(one), "second": _readiness_of(two)}
    out["ready"] = all(
        out[p]["answered_yes_partly_or_no"] == out["pairs"] for p in ("first", "second")
    )
    return out


def table(pairs: Iterable[tuple[int, int]], k: int) -> list[list[int]]:
    """A k by k table of counts: rows the first pass, columns the second."""
    out = [[0] * k for _ in range(k)]
    for a, b in pairs:
        out[a][b] += 1
    return out


def kappa(counts: list[list[int]], linear: bool = False) -> float | None:
    """Cohen's kappa of a square table of counts, with linear weights (1 - |i - j| / (k - 1))
    when ``linear``; None when it is undefined (no pairs, or chance agreement of 1)."""
    k = len(counts)
    n = sum(map(sum, counts))
    if n == 0:
        return None

    def weight(i: int, j: int) -> float:
        if linear and k > 1:
            return 1 - abs(i - j) / (k - 1)
        return float(i == j)

    rows = [sum(r) for r in counts]
    cols = [sum(counts[i][j] for i in range(k)) for j in range(k)]
    cells = [(i, j) for i in range(k) for j in range(k)]
    observed = sum(weight(i, j) * counts[i][j] for i, j in cells) / n
    expected = sum(weight(i, j) * rows[i] * cols[j] for i, j in cells) / (n * n)
    if expected >= 1 - 1e-12:
        return None
    return (observed - expected) / (1 - expected)


def _split(answer: int) -> int:
    """yes (0) and partly (1) are one side of the release rule; no (2) the other."""
    return 0 if answer < 2 else 1


def bootstrap(
    strata: list[list[tuple[int, int]]],
    statistics_of: dict[str, Callable[[list[tuple[int, int]]], float | None]],
    seed: int = AGREE_SEED,
    resamples: int = RESAMPLES,
) -> dict[str, dict[str, Any]]:
    """Percentile 95% intervals (2.5% and 97.5%) of each statistic over ``resamples``
    resamples of the pairs, drawn with replacement within each stratum (each stratum keeps
    its size), with ``random.Random(seed)``. A resample where a statistic is undefined is left
    out of its interval and counted."""
    rng = random.Random(seed)
    values: dict[str, list[float]] = {name: [] for name in statistics_of}
    undefined = dict.fromkeys(statistics_of, 0)
    for _ in range(resamples):
        sample = [p for group in strata for p in rng.choices(group, k=len(group))]
        for name, statistic in statistics_of.items():
            v = statistic(sample)
            if v is None:
                undefined[name] += 1
            else:
                values[name].append(v)
    out = {}
    for name, vs in values.items():
        if len(vs) >= 2:
            cuts = statistics.quantiles(vs, n=40, method="inclusive")
            interval = [round(cuts[0], 3), round(cuts[-1], 3)]
        else:
            interval = [None, None]
        out[name] = {"bootstrap_95": interval, "undefined_resamples": undefined[name]}
    return out


def _status(counts: dict[str, int]) -> str:
    n = counts["yes"] + counts["partly"] + counts["no"]
    good = counts["yes"] + counts["partly"]
    return RULE_RELEASED if n and good / n >= RELEASE_LINE else SIMILARITY_ONLY


def _answers_of(pairs: list[tuple[int, int]], side: int) -> dict[str, Any]:
    counts = {a: sum(p[side] == i for p in pairs) for i, a in enumerate(ANSWERS)}
    n = len(pairs)
    good = counts["yes"] + counts["partly"]
    return {
        **counts,
        "share_yes_or_partly": round(good / n, 3) if n else None,
        "rule_status": _status(counts),
    }


def _agreement(pairs: list[tuple[int, int]]) -> dict[str, Any]:
    agree = sum(a == b for a, b in pairs)
    low, high = wilson(agree, len(pairs))
    return {
        "agree": agree,
        "pairs": len(pairs),
        "share": round(agree / len(pairs), 3) if pairs else None,
        "wilson_95": [low, high],
    }


def _round(v: float | None) -> float | None:
    return None if v is None else round(v, 3)


def agree(
    first: Path,
    first_key: Path,
    second: Path,
    second_key: Path,
    seed: int = AGREE_SEED,
    resamples: int = RESAMPLES,
) -> dict[str, Any]:
    """Two passes of the same pairs compared: counts and statistics only.

    Refuses to score unless every row of both passes holds yes, partly or no."""
    one, two, heading_of = _read_both(first, first_key, second, second_key)
    for p in (one, two):
        unanswered = sum(a not in ANSWERS for a in p.answers.values())
        if unanswered:
            raise SheetError(
                f"{p.file}: {unanswered} of {len(p.answers)} rows hold no answer of yes, partly "
                "or no; score the two passes only when every row is answered."
            )
    order = {h: n for n, h in enumerate(text.HEADING_KEYS)}
    headings = sorted(set(heading_of.values()), key=lambda h: (order.get(h, len(order)), h))
    by_heading: dict[str, list[tuple[int, int]]] = {h: [] for h in headings}
    for pair in sorted(heading_of):
        a, b = ANSWERS.index(one.answers[pair]), ANSWERS.index(two.answers[pair])
        by_heading[heading_of[pair]].append((a, b))
    pairs = [p for h in headings for p in by_heading[h]]
    split_pairs = [(_split(a), _split(b)) for a, b in pairs]

    def kappa3(sample: list[tuple[int, int]]) -> float | None:
        return kappa(table(sample, 3))

    def kappa3_linear(sample: list[tuple[int, int]]) -> float | None:
        return kappa(table(sample, 3), linear=True)

    def kappa2(sample: list[tuple[int, int]]) -> float | None:
        return kappa(table(((_split(a), _split(b)) for a, b in sample), 2))

    intervals = bootstrap(
        [by_heading[h] for h in headings],
        {"kappa": kappa3, "kappa_linear": kappa3_linear, "kappa_split": kappa2},
        seed=seed,
        resamples=resamples,
    )
    disagree = {pair for pair in heading_of if one.answers[pair] != two.answers[pair]}
    per_heading = {}
    for h in headings:
        ps = by_heading[h]
        first_side, second_side = _answers_of(ps, 0), _answers_of(ps, 1)
        per_heading[h] = {
            "pairs": len(ps),
            "agree": sum(a == b for a, b in ps),
            "agree_split": sum(_split(a) == _split(b) for a, b in ps),
            "first": first_side,
            "second": second_side,
            "status_differs": first_side["rule_status"] != second_side["rule_status"],
        }
    gap = two.saved - one.saved

    def side(p: Pass) -> dict[str, Any]:
        return {
            "file": p.file,
            "key": p.key,
            "saved": p.saved.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "saved_from": p.saved_from,
            "notes": len(p.notes),
            "notes_on_disagreements": len(p.notes & disagree),
        }

    return {
        "pairs": len(pairs),
        "answers": list(ANSWERS),
        "first": side(one),
        "second": side(two),
        "gap": {
            "elapsed_days": round(gap.total_seconds() / 86400, 1),
            "calendar_days": (two.saved.date() - one.saved.date()).days,
        },
        "three_way": {
            "agreement": _agreement(pairs),
            "kappa": {"value": _round(kappa3(pairs)), **intervals["kappa"]},
            "kappa_linear": {"value": _round(kappa3_linear(pairs)), **intervals["kappa_linear"]},
            "table": {
                "rows": "first pass",
                "columns": "second pass",
                "order": list(ANSWERS),
                "counts": table(pairs, 3),
            },
        },
        "release_split": {
            "agreement": _agreement(split_pairs),
            "kappa": {"value": _round(kappa2(pairs)), **intervals["kappa_split"]},
            "table": {
                "rows": "first pass",
                "columns": "second pass",
                "order": list(SPLIT),
                "counts": table(split_pairs, 2),
            },
        },
        "per_heading": per_heading,
        "status_differs": [h for h in headings if per_heading[h]["status_differs"]],
        "release_line": RELEASE_LINE,
        "bootstrap": {
            "resamples": resamples,
            "seed": seed,
            "within": "heading_key",
            "interval": "percentile, 2.5% and 97.5%",
            "order": "heading keys in the heading order, pairs by set id, version, kind and "
            "segment index",
        },
    }
