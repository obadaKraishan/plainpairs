"""The weekly update: from the last build (or the last published pack) to the newest export.

``plainpairs update`` does, in order:

1. reads openFDA's ``download.json``; if it lists no export newer than the last build's, it
   stops with ``status = no_new_export`` (nothing is downloaded);
2. reads DailyMed's download page and chooses the update files for the days after the last
   DailyMed release up to the new export date: the daily files of the current week, the
   weekly file of each week before it, and, for days whose weekly file DailyMed has folded
   into a monthly file, that monthly file (:func:`choose`). If a weekday of that span is no
   longer covered by any listed file (:func:`coverage`), or a chosen monthly file's zip
   directory cannot be read by byte ranges (:mod:`plainpairs.remote_zip`), it stops with
   ``status = stopped`` before anything is downloaded;
3. downloads the new export's label parts, the NDC directory and DailyMed's label list
   (:mod:`plainpairs.bulk`, :mod:`plainpairs.listed`), and the chosen daily and weekly files
   (each checked against the page's MD5);
4. builds the tables once without structure, then carries the structure of every label whose
   set id and version did not change forward from the last build, and reads the new versions
   from the update files (:mod:`plainpairs.structure`). From a monthly file it reads only the
   members of the set ids whose versions are still to be found (:func:`needed_set_ids`), by
   byte ranges, each checked against the zip directory's CRC-32 and size; a member that fails
   stops the update. Then it looks back (:func:`plan_look_back`): DailyMed may publish a version
   days before openFDA's export has it, in a file an earlier update read and passed over. Those
   versions are found by their upload date on DailyMed's label list and read in the same way
   from the listed file that covers it;
5. builds again with the structure (the two configurations) and the hand sheet's rule status
   carried from the last build; copies the NCI tables (read on their own three-month schedule)
   and records their SHA-256;
6. writes the ``changes`` table against the last build, counts the labels that moved between
   ``current`` and ``unlisted`` (and those that fell although DailyMed serves their version,
   which should be none), runs the codes and the release check, and writes
   ``summary.json`` (counts only, never text).

openFDA writes a new export over the old one's files, so a run that meets a publication finds
parts that do not belong to the export the listing names (:class:`plainpairs.bulk.ExportChanged`,
in step 3). The update then waits (:data:`RETRY_WAIT`), reads the listing once more and starts
over from step 1; if a part still does not belong, it fails (:func:`run`).

Every source is reached through a :class:`Sources` object, so tests run on invented exports.
"""

from __future__ import annotations

import calendar
import json
import re
import shutil
import time
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Protocol

import pyarrow as pa
import pyarrow.parquet as pq

from plainpairs import (
    bulk,
    changes,
    codes,
    durable,
    listed,
    pages,
    release,
    remote_zip,
    spl_release,
    structure,
    tables,
)
from plainpairs.client import RangeNotHonored, SourceBlocked

#: A daily file (``dm_spl_daily_update_MMDDYYYY.zip``), a weekly one
#: (``dm_spl_weekly_update_MMDDYY_MMDDYY.zip``, Monday to Friday, two-digit years) or a monthly
#: one (``dm_spl_monthly_update_novYYYY.zip``), with the page's label count, size and MD5.
_UPDATE = re.compile(
    r"(dm_spl_(daily|weekly|monthly)_update_(\d{6}|\d{8}|[a-z]{3}\d{4})(?:_(\d{6}))?\.zip)"
    r"\s*\[\s*HTTPS\s*/\s*FTP\s*\]"
    r"\s*Number of labels:\s*([\d,]+)\s*File size:\s*([\d.]+)\s*(GB|MB|KB)\s*"
    r"MD5 checksum:\s*([0-9a-fA-F]{32})"
)
_MONTHS = ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec")
#: The most byte ranges one file's members are read in, and the calls kept back from the call
#: cap for retries (the update's cap is 200 calls; about 25 go to the files read whole).
MAX_MONTHLY_RANGES = 60
CALLS_KEPT_BACK = 20
#: How long the update waits, in seconds, before it reads openFDA's listing again when a part
#: did not belong to the export the listing named (openFDA was publishing during the run).
RETRY_WAIT = 60 * 60.0
#: What a summary says of a monthly file's MD5 when only some members were read.
MD5_NOT_CHECKED = (
    "not checked: the page's MD5 covers the whole file, and only some members were read; each "
    "member read was checked against the zip directory's CRC-32 and size"
)


@dataclass(frozen=True)
class UpdateFile:
    name: str
    url: str
    day: str  # ISO date of the last day the file covers
    labels: int
    size_text: str
    md5: str
    start: str = ""  # ISO date of its first day (a weekly or monthly file); "" for a daily file
    kind: str = "daily"  # "daily", "weekly" or "monthly"

    @property
    def first_day(self) -> str:
        return self.start or self.day

    @property
    def days(self) -> list[str]:
        """Every date the file covers, first to last."""
        return _dates(self.first_day, self.day)

    @property
    def size_bytes_upper(self) -> int:
        value, unit = re.fullmatch(r"([\d.]+)(GB|MB|KB)", self.size_text).groups()  # type: ignore[union-attr]
        return int(float(value) * {"KB": 2**10, "MB": 2**20, "GB": 2**30}[unit])


def _dates(first: str, last: str) -> list[str]:
    a, b = date.fromisoformat(first), date.fromisoformat(last)
    return [(a + timedelta(days=i)).isoformat() for i in range((b - a).days + 1)]


def _weekday(day: str) -> bool:
    return date.fromisoformat(day).weekday() < 5


def _iso(token: str) -> str:
    """``MMDDYYYY`` or ``MMDDYY`` (DailyMed's weekly names) as an ISO date."""
    mm, dd, yy = token[:2], token[2:4], token[4:]
    return f"{yy if len(yy) == 4 else '20' + yy}-{mm}-{dd}"


def _month(token: str) -> tuple[str, str] | None:
    """``novYYYY`` (DailyMed's monthly names) as the month's first and last ISO dates."""
    if token[:3] not in _MONTHS:
        return None
    year, month = int(token[3:]), _MONTHS.index(token[:3]) + 1
    last = calendar.monthrange(year, month)[1]
    return f"{year:04d}-{month:02d}-01", f"{year:04d}-{month:02d}-{last:02d}"


def daily_updates(markup: str) -> list[UpdateFile]:
    """The daily, weekly and monthly update files DailyMed's download page lists, oldest first
    (a file the page names but links nowhere on its file host is left out)."""
    plain = pages.html_to_text(markup)
    out = {}
    for m in _UPDATE.finditer(plain):
        name, kind, first, last, n, size, unit, md5 = m.groups()
        url = spl_release.FILE_HOST + name
        if f'href="{url}"' not in markup:
            continue
        if kind == "monthly":
            span = _month(first) if last is None and not first.isdigit() else None
            if span is None:
                continue
            start, end = span
        elif (kind == "weekly") != (last is not None) or not first.isdigit():
            continue
        else:
            start, end = (_iso(first), _iso(last)) if last else ("", _iso(first))
        out[name] = UpdateFile(
            name, url, end, int(n.replace(",", "")), size + unit, md5.lower(), start, kind
        )
    return sorted(out.values(), key=lambda u: (u.first_day, u.day))


def _span(after: str, until: str) -> list[str]:
    """The weekdays after ``after`` up to ``until``."""
    return [d for d in _dates(after, until)[1:] if _weekday(d)] if after < until else []


def choose(files: list[UpdateFile], after: str, until: str) -> list[UpdateFile]:
    """The files for the days after ``after`` up to ``until`` (ISO dates): every weekly file that
    reaches into that span, then a daily file for each day of the span that no chosen weekly
    file covers, then a monthly file for any weekday of the span that neither covers and that
    its month holds. A weekly file holds its whole week, so when DailyMed lists a week both
    ways (a new weekly file while the week's daily files are still listed) the week is read
    once, from the weekly file, and none of its days is left uncovered. A monthly file is taken
    only for the days whose weekly files DailyMed no longer lists (it folds a month's weekly
    files into one monthly file early in the next month): while the weekly files are listed,
    they are read and the monthly file is not."""
    weekly = [f for f in files if f.kind == "weekly" and f.day > after and f.first_day <= until]
    by_week = {d for f in weekly for d in f.days}
    daily = [
        f for f in files if f.kind == "daily" and after < f.day <= until and f.day not in by_week
    ]
    covered = by_week | {f.day for f in daily}
    open_days = [d for d in _span(after, until) if d not in covered]
    monthly = [
        f
        for f in files
        if f.kind == "monthly" and any(f.first_day <= d <= f.day for d in open_days)
    ]
    return sorted(weekly + daily + monthly, key=lambda u: (u.first_day, u.day))


def coverage(files: list[UpdateFile], chosen: list[UpdateFile], after: str, until: str) -> dict:
    """Which weekdays after ``after`` up to ``until`` the chosen files cover (dates only).

    DailyMed lists one file per working day for the current week, one file per week before it
    in the current month (and the week that runs into it), and one file per month before that.
    A weekday no chosen file covers is ``missing`` when it falls before the days the page lists
    day by day (no daily, weekly or monthly file holds it any more: the update must stop), and
    ``without_file`` when it falls among them (DailyMed published nothing that day, such as a
    holiday, or the day has not been published yet). ``weekdays_by_kind`` counts the covered
    weekdays by the kind of file that covers them (weekly first, then daily, then monthly)."""
    kind_of: dict[str, str] = {}
    for kind in ("weekly", "daily", "monthly"):
        for f in chosen:
            if f.kind == kind:
                for d in f.days:
                    kind_of.setdefault(d, kind)
    covered = set(kind_of)
    weeks = [f.day for f in files if f.kind == "weekly"]
    dailies = [f.day for f in files if f.kind == "daily"]
    if weeks:
        by_day = (date.fromisoformat(max(weeks)) + timedelta(days=1)).isoformat()
    elif dailies:
        by_day = min(dailies)
    else:
        by_day = None
    gap = _span(after, until)
    open_days = [d for d in gap if d not in covered]
    missing = [d for d in open_days if by_day is None or d < by_day]
    by_kind = Counter(kind_of[d] for d in gap if d in kind_of)
    return {
        "after": after,
        "until": until,
        "weekdays": len(gap),
        "weekdays_covered": len(gap) - len(open_days),
        "weekdays_by_kind": {k: by_kind.get(k, 0) for k in ("weekly", "daily", "monthly")},
        "weekdays_missing": missing,
        "weekdays_without_file": [d for d in open_days if d not in missing],
        "files": [{"name": f.name, "kind": f.kind, "labels": f.labels} for f in chosen],
    }


def members_needed(members: list[remote_zip.Member], need: set[str]) -> list[remote_zip.Member]:
    """The members of a monthly file the update reads: every label member whose set id is in
    ``need``, and any other zip member (its name says nothing of what it holds, and reading the
    whole file would open it too). A member over the size the reader accepts is left out, as the
    reader would skip it."""
    out = []
    for m in members:
        if m.is_dir or m.file_size > spl_release.MAX_INNER_BYTES:
            continue
        if (m.set_id in need) if m.set_id else m.name.lower().endswith(".zip"):
            out.append(m)
    return out


def needed_set_ids(
    prev_structure: Path, new_dirs: list[Path], labels: list[dict[str, Any]]
) -> set[str]:
    """The set ids (lower case) of the labels whose set id and version neither the last build's
    structure nor the update files read so far hold: the versions still to be found."""
    have: set[tuple[str, Any]] = set()
    for d in [Path(prev_structure), *new_dirs]:
        path = Path(d) / "index.parquet"
        if not path.exists():
            continue
        for r in pq.read_table(path, columns=["set_id", "version", "version_match"]).to_pylist():
            if r["set_id"] and r["version_match"]:
                have.add((r["set_id"].lower(), r["version"]))
    return {r["set_id"].lower() for r in labels if (r["set_id"].lower(), r["version"]) not in have}


@dataclass(frozen=True)
class UpdateChoice:
    """DailyMed's update files chosen for one update, and the days they cover; for each chosen
    monthly file, its zip directory (read by ranges); if one could not be read, why the update
    must stop before downloading anything; and every file the page lists, for the look-back."""

    files: list[UpdateFile]
    coverage: dict
    directories: dict[str, remote_zip.RemoteZip] = field(default_factory=dict)
    stop: str = ""
    listed: list[UpdateFile] = field(default_factory=list)


@dataclass(frozen=True)
class LookBack:
    """The versions to look back for: the listed files to open, oldest first, with the set ids
    wanted from each; and every set id looked for, with the reason it stays without structure
    if no file gives its version (:data:`LOOK_BACK_REASONS`). Set ids are in lower case."""

    files: list[UpdateFile]
    wanted: dict[str, set[str]]
    labels: dict[str, str]
    same_version_served: int = 0


#: Why a label looked for stays without structure. One whose version is found can still be
#: ``unlisted``, for its patient text (:data:`plainpairs.structure.UNLISTED_REASONS`).
LOOK_BACK_REASONS = (
    "no_listed_file",  # no file DailyMed still lists (or serves) covers its version's upload day
    "not_in_the_file",  # the file that covers that day does not hold its version
    "no_upload_date",  # DailyMed serves its version, and the list gives no date for it
    "replaced_on_dailymed",  # DailyMed serves a newer version; no file read holds this one
    "not_on_dailymeds_list",  # the list has neither its version nor a newer one, as above
)


def _covering(files: list[UpdateFile], day: str) -> UpdateFile | None:
    """The listed file that covers ``day``: a weekly one first, then a daily, then a monthly."""
    for kind in ("weekly", "daily", "monthly"):
        for f in files:
            if f.kind == kind and f.first_day <= day <= f.day:
                return f
    return None


def plan_look_back(
    labels: list[dict[str, Any]],
    need: set[str],
    other_version: set[str],
    listings: listed.Listings,
    files: list[UpdateFile],
    already_read: list[UpdateFile],
    after: str,
    through: str,
) -> LookBack:
    """Which listed files hold versions an earlier update passed over.

    DailyMed often publishes a version before openFDA's export has it. An update keeps only the
    versions that match the export of its day, and the next one reads only the files of the days
    after ``through`` (the last day already read through), so such a version would never be read.
    Of the labels still without structure (``need``), two kinds are looked for:

    - DailyMed serves the label's own version, uploaded after the full release (``after``) and no
      later than ``through``: in the file that covers the upload day;
    - its reason is ``other_version`` and DailyMed serves a newer version, or none: the list does
      not date the version, so it is looked for in every file from the full release to the day
      it was replaced (or ``through``).

    A file ``already_read`` in this update is never opened again. Nothing is kept from one update
    to the next: the list's dates are enough.
    """
    wanted: dict[str, set[str]] = {}
    why: dict[str, str] = {}
    same = 0

    def read_before(day: str) -> bool:
        return any(f.first_day <= day <= f.day for f in already_read)

    for lab in labels:
        sid, version = lab["set_id"].lower(), lab["version"]
        if sid not in need or version is None:
            continue
        served, day = listings.dailymed_versions.get(sid), listings.dailymed_uploaded.get(sid)
        if served == version:
            if day is None:
                why[sid] = "no_upload_date"
                continue
            if not after < day <= through:
                continue
            same += 1
            days = [day]
            why[sid] = "not_in_the_file"
            if not read_before(day) and _covering(files, day) is None:
                why[sid] = "no_listed_file"
        elif sid in other_version:
            replaced = served is not None and served > version
            days = _span(after, min(day, through) if replaced and day else through)
            if not days:
                continue
            why[sid] = "replaced_on_dailymed" if replaced else "not_on_dailymeds_list"
        else:
            continue
        for d in days:
            f = None if read_before(d) else _covering(files, d)
            if f is not None:
                wanted.setdefault(f.name, set()).add(sid)
    return LookBack([f for f in files if f.name in wanted], wanted, why, same)


def other_version_set_ids(prev_tables: Path, structure_dirs: list[Path]) -> set[str]:
    """The set ids (lower case) that DailyMed's files hold in some version, by the structure
    folders given, and those the last build left as ``other_version`` (a build started from a
    published pack knows only the ``current`` labels' versions). A label without structure among
    them is one whose version was not found, not one DailyMed never held."""
    out: set[str] = set()
    for d in structure_dirs:
        path = Path(d) / "index.parquet"
        if path.exists():
            out |= {
                s.lower()
                for s in pq.read_table(path, columns=["set_id"])["set_id"].to_pylist()
                if s
            }
    labels = pq.read_table(
        Path(prev_tables) / "labels.parquet", columns=["set_id", "unlisted_reason"]
    ).to_pylist()
    return out | {r["set_id"].lower() for r in labels if r["unlisted_reason"] == "other_version"}


class Sources(Protocol):
    def listing(self) -> dict[str, Any]: ...

    def label_parts(self, listing: dict[str, Any]) -> list[tuple[int, Path]]: ...

    def listings(self, listing: dict[str, Any]) -> tuple[Path, Path]: ...

    def dailymed_choice(self, after: str, until: str) -> UpdateChoice: ...

    def dailymed_download(self, choice: UpdateChoice) -> list[Path]: ...

    def dailymed_members(
        self, choice: UpdateChoice, need: set[str]
    ) -> tuple[list[Path], dict[str, Any]]: ...

    def dailymed_look_back(self, back: LookBack) -> tuple[list[Path], dict[str, Any]]: ...


@dataclass
class OnlineSources:
    """The real sources, through the polite client and the project's raw folders."""

    client: Any
    bulk_root: Path
    listed_root: Path
    pages_root: Path
    updates_root: Path
    day: str
    log: Callable[[str], None] = print

    def listing(self) -> dict[str, Any]:
        saved = pages.fetch_page(self.client, bulk.DOWNLOAD_JSON, self.pages_root, self.day)
        return json.loads(saved.path.read_text(encoding="utf-8"))

    def label_parts(self, listing: dict[str, Any]) -> list[tuple[int, Path]]:
        export_date, _parts = bulk.label_parts(listing)
        try:
            bulk.fetch_all(
                self.client, listing, self.bulk_root, 200.0, clock=self.client.clock, log=self.log
            )
        except bulk.ExportChanged:
            # An attempt that starts over must download every part again, even when the listing
            # still names the same export: nothing of this one may be taken for it.
            aside = bulk.set_aside(self.bulk_root, export_date)
            if aside is not None:
                self.log(f"the parts of this attempt were set aside in {aside.name}")
            raise
        return tables.parts_from_manifest(self.bulk_root, export_date)

    def listings(self, listing: dict[str, Any]) -> tuple[Path, Path]:
        ndc = listed.fetch_ndc(self.client, listing, self.listed_root)[0]
        dm = listed.fetch_dailymed(self.client, self.listed_root, self.day)
        return ndc, dm

    def dailymed_choice(self, after: str, until: str) -> UpdateChoice:
        saved = pages.fetch_page(self.client, spl_release.PAGE_URL, self.pages_root, self.day)
        listed_files = daily_updates(saved.path.read_text(encoding="utf-8", errors="replace"))
        files = choose(listed_files, after, until)
        cov = coverage(listed_files, files, after, until)
        directories: dict[str, remote_zip.RemoteZip] = {}
        if cov["weekdays_missing"]:
            return UpdateChoice(files, cov, listed=listed_files)
        for f in files:
            if f.kind != "monthly":
                continue
            # Read before any large download: a monthly file that cannot be read by ranges
            # stops the update while nothing has been fetched.
            try:
                directories[f.name] = remote_zip.read_directory(self.client, f.url)
            except (remote_zip.RemoteZipError, RangeNotHonored) as exc:
                self.log(f"DailyMed monthly file {f.name}: its zip directory was not read ({exc})")
                return UpdateChoice(
                    files, cov, directories, "dailymed_monthly_unreadable", listed_files
                )
            self.log(
                f"DailyMed monthly file {f.name} ({f.size_text}): zip directory read by byte "
                f"ranges, {len(directories[f.name].members):,} entries"
            )
        return UpdateChoice(files, cov, directories, listed=listed_files)

    def dailymed_download(self, choice: UpdateChoice) -> list[Path]:
        """The chosen daily and weekly files, whole and checked against the page's MD5 (a
        monthly file is read member by member, in :meth:`dailymed_members`)."""
        out = []
        for f in choice.files:
            if f.kind == "monthly":
                continue
            dest = Path(self.updates_root) / f.day / f.name
            if not dest.exists():
                self.log(f"DailyMed {f.kind} update to {f.day}: {f.name} ({f.size_text})")
                self.client.download_resumable(
                    f.url, dest, max_bytes=int(f.size_bytes_upper * 1.01), expected_md5=f.md5
                )
            out.append(dest)
        return out

    def dailymed_members(
        self, choice: UpdateChoice, need: set[str]
    ) -> tuple[list[Path], dict[str, Any]]:
        """For each chosen monthly file, the members :func:`members_needed` picks, read by byte
        ranges into a new zip next to the update files (each member checked against the zip
        directory's CRC-32 and size), with a JSON note of counts beside it. Returns the new zips
        (none for a file with no member needed) and the counts by file."""
        paths: list[Path] = []
        counts: dict[str, Any] = {}
        for f in choice.files:
            if f.kind != "monthly":
                continue
            rz = choice.directories[f.name]
            wanted = members_needed(rz.members, need)
            path, counts[f.name] = self._read_members(
                f, rz, wanted, len(need), "members", self._ranges_left()
            )
            paths += [path] if path else []
        return paths, counts

    def dailymed_look_back(self, back: LookBack) -> tuple[list[Path], dict[str, Any]]:
        """For each file of the look-back, its zip directory and then the members of the set ids
        wanted from it, read and checked as a monthly file's are. The files with the fewest
        members are read first, so the calls they do not use go to the others. The page was read
        before the build: a file DailyMed has taken away since then (HTTP 404 or 410) is left out
        of the counts, like one the page no longer lists."""
        paths: list[Path] = []
        counts: dict[str, Any] = {}
        plans = []
        for f in back.files:
            try:
                rz = remote_zip.read_directory(self.client, f.url)
            except SourceBlocked as exc:
                if exc.status not in (404, 410):
                    raise
                self.log(f"DailyMed {f.kind} file {f.name} is no longer served: {exc}")
                continue
            plans.append((f, rz, members_needed(rz.members, back.wanted[f.name])))
        plans.sort(key=lambda p: len(p[2]))
        for i, (f, rz, wanted) in enumerate(plans):
            path, counts[f.name] = self._read_members(
                f, rz, wanted, len(back.wanted[f.name]), "look-back",
                self._ranges_left(len(plans) - i),
            )  # fmt: skip
            paths += [path] if path else []
        return paths, counts

    def _ranges_left(self, files: int = 1) -> int:
        """The most byte ranges the next of ``files`` files may be read in: an equal share of the
        calls left, less those kept back, and never more than :data:`MAX_MONTHLY_RANGES`."""
        budget = self.client.budget
        left = budget.max_calls - budget.calls - CALLS_KEPT_BACK
        return max(1, min(MAX_MONTHLY_RANGES, left // files))

    def _read_members(
        self,
        f: UpdateFile,
        rz: remote_zip.RemoteZip,
        wanted: list[remote_zip.Member],
        set_ids: int,
        what: str,
        max_ranges: int,
    ) -> tuple[Path | None, dict[str, Any]]:
        """The members ``wanted`` of one file, read by ranges into a new zip (none when there is
        nothing to read), and the counts, also written beside it."""
        self.log(
            f"DailyMed {f.kind} file {f.name}: {len(wanted):,} members needed"
            + (f"; reading them in at most {max_ranges} byte ranges" if wanted else "")
        )
        stem = f.name.removesuffix(".zip")
        dest = Path(self.updates_root) / f.day / f"{stem}.{what}-{self.day}.zip"
        got: dict[str, Any] = {"members": 0, "ranges": 0, "bytes_fetched": 0}
        if wanted:
            got = remote_zip.fetch_members(self.client, rz, wanted, dest, max_ranges)
        counts = {
            "route": "members by byte ranges",
            "listed_size": f.size_text,
            "listed_labels": f.labels,
            "size_bytes": rz.size,
            "directory_bytes": rz.directory_bytes,
            "directory_calls": rz.calls,
            "set_ids_needed": set_ids,
            "members_needed": len(wanted),
            **{k: got[k] for k in ("members", "ranges", "bytes_fetched")},
            "member_bytes": got.get("member_bytes", 0),
            "sha256": got.get("sha256"),
            "checks": "CRC-32 and size of every member read, from the zip directory",
            "md5": MD5_NOT_CHECKED,
            **remote_zip.name_counts(rz.members),
        }
        if not wanted:
            return None, counts
        note = dest.with_name(dest.name + ".json")
        durable.write_once(note, json.dumps(counts, indent=1).encode("utf-8"))
        return dest, counts


def previous_from_pack(pack_dir: Path, out_dir: Path) -> tuple[Path, Path]:
    """A last build rebuilt from a published pack (the record layer is public data): the
    labels, patient texts and pairs of both label configurations in one folder, and a
    structure folder whose rows come from the ``current`` labels' measures from structure."""
    pack_dir, out_dir = Path(pack_dir), Path(out_dir)
    manifest = json.loads((pack_dir / "manifest.json").read_text(encoding="utf-8"))
    tdir, sdir = out_dir / "tables", out_dir / "structure"
    tdir.mkdir(parents=True, exist_ok=True)
    sdir.mkdir(parents=True, exist_ok=True)
    for name, schema in (
        ("labels", tables.LABELS_SCHEMA),
        ("patient_texts", tables.PATIENT_TEXTS_SCHEMA),
        ("section_pairs", tables.SECTION_PAIRS_SCHEMA),
    ):
        parts = []
        for conf in ("current", "unlisted"):
            t = pq.read_table(pack_dir / f"data/{conf}/{name}.parquet")
            rows = t.to_pylist()
            parts += [{k: r.get(k) for k in schema.names} for r in rows]
        pq.write_table(pa.Table.from_pylist(parts, schema), tdir / f"{name}.parquet")
    for short, name in (
        ("summaries", "nci_summaries"),
        ("pairs", "nci_pairs"),
        ("text", "nci_text"),
    ):
        src = pack_dir / f"data/nci/{short}.parquet"
        if src.exists():  # read on their own schedule: carried as they are
            shutil.copyfile(src, tdir / f"{name}.parquet")
    labels = pq.read_table(tdir / "labels.parquet").to_pylist()
    index, rows = [], []
    for r in labels:
        if r["configuration"] != "current":
            continue
        sid = r["set_id"].lower()
        index.append(
            {"set_id": sid, "version": r["version"], "version_match": True, "in_corpus": True}
        )
        for side, names in (("prescriber", tables.PRESCRIBER), ("patient", tables.PATIENT)):
            prefix = "p" if side == "prescriber" else "t"
            for n in names:
                st = r.get(f"{prefix}_{n}_structured")
                if st:
                    rows.append(
                        {
                            "set_id": sid,
                            "version": r["version"],
                            "section": n,
                            "side": side,
                            "structured": st,
                        }
                    )
    pq.write_table(pa.Table.from_pylist(index, structure.INDEX_SCHEMA), sdir / "index.parquet")
    pq.write_table(
        pa.Table.from_pylist(rows, structure.STRUCTURE_SCHEMA), sdir / "structure.parquet"
    )
    (sdir / "structure_summary.json").write_text(
        json.dumps({"release_date": manifest["sources"].get("dailymed_release")}), encoding="utf-8"
    )
    src = manifest["sources"]
    (tdir / "build_summary.json").write_text(
        json.dumps(
            {
                "export_date": src["openfda_label_export"],
                "structure": {"release_date": src.get("dailymed_release")},
                "dailymed": {
                    "full_release": src.get("dailymed_full_release") or src.get("dailymed_release")
                },
            }
        ),
        encoding="utf-8",
    )
    return tdir, sdir


def _carry_structure(
    prev: Path, new: Path | list[Path], labels: list[dict[str, Any]], out: Path, release_date: str
) -> dict[str, int]:
    """One structure folder: the last build's rows for labels whose set id and version did not
    change, and the new rows read from the update files (``new``: one folder or several)."""
    keep = {(r["set_id"].lower(), r["version"]) for r in labels}
    pi = pq.read_table(Path(prev) / "index.parquet").to_pylist()
    ps = pq.read_table(Path(prev) / "structure.parquet").to_pylist()
    ni: list[dict[str, Any]] = []
    ns: list[dict[str, Any]] = []
    for d in [new] if isinstance(new, Path) else new:
        if (Path(d) / "index.parquet").exists():
            ni += pq.read_table(Path(d) / "index.parquet").to_pylist()
        if (Path(d) / "structure.parquet").exists():
            ns += pq.read_table(Path(d) / "structure.parquet").to_pylist()
    # A version two files hold (a week that runs into the next month) is taken once.
    ns = list({(r["set_id"], r["version"], r["section"]): r for r in ns}.values())
    fresh = {(r["set_id"], r["version"]) for r in ns}
    rows = [
        r
        for r in ps
        if (r["set_id"], r["version"]) in keep and (r["set_id"], r["version"]) not in fresh
    ] + ns
    index = [
        {k: r.get(k) for k in ("set_id", "version", "version_match", "in_corpus")} for r in pi + ni
    ]
    out.mkdir(parents=True, exist_ok=True)
    schema = pa.schema(
        [
            f
            for f in structure.INDEX_SCHEMA
            if f.name in ("set_id", "version", "version_match", "in_corpus")
        ]
    )
    pq.write_table(pa.Table.from_pylist(index, schema), out / "index.parquet")
    pq.write_table(
        pa.Table.from_pylist(rows, structure.STRUCTURE_SCHEMA), out / "structure.parquet"
    )
    (out / "structure_summary.json").write_text(
        json.dumps({"release_date": release_date}), encoding="utf-8"
    )
    return {"structure_rows_carried": len(rows) - len(ns), "structure_rows_new": len(ns)}


def _look_back_counts(
    back: LookBack, files: dict[str, Any], back_dir: Path, labels: list[dict[str, Any]]
) -> tuple[dict[str, Any], dict[str, str]]:
    """The look-back's counts for the summary, and the labels it leaves ``unlisted`` (set id in
    lower case -> reason): why the version was not found or, if it was, the label's own reason."""
    found: set[str] = set()
    if (back_dir / "index.parquet").exists():
        index = pq.read_table(back_dir / "index.parquet", columns=["set_id", "version_match"])
        found = {r["set_id"] for r in index.to_pylist() if r["version_match"]} & set(back.labels)
    gone = {sid for f in back.files if f.name not in files for sid in back.wanted[f.name]}
    kept = {}
    for r in labels:
        sid = r["set_id"].lower()
        if sid in back.labels and r["configuration"] == "unlisted":
            why = back.labels[sid]
            if why == "not_in_the_file" and sid in gone:
                why = "no_listed_file"
            kept[sid] = r["unlisted_reason"] if sid in found else why
    counts = {
        "looked_for": len(back.labels),
        "same_version_served": back.same_version_served,
        "found": len(found),
        "ranges": sum(f["ranges"] for f in files.values()),
        "bytes_fetched": sum(f["bytes_fetched"] for f in files.values()),
        "kept_unlisted": dict(sorted(Counter(kept.values()).items())),
        "files": files,
    }
    return counts, kept


def _fell_although_served(
    old: dict[str, str],
    labels: list[dict[str, Any]],
    kept: dict[str, str],
    uploaded: dict[str, str],
    through: str,
) -> dict[str, Any]:
    """How many labels fell from ``current`` to ``unlisted`` although DailyMed serves their
    version (it should be none), by reason: the look-back's (``kept``), or an upload after the
    last day DailyMed's files cover (the next update reads it), or the label's own."""
    reasons: Counter[str] = Counter()
    for r in labels:
        if old.get(r["set_id"]) != "current" or r["configuration"] != "unlisted":
            continue
        if r["dailymed_version"] is None or r["dailymed_version"] != r["version"]:
            continue
        sid = r["set_id"].lower()
        if sid in kept:
            reasons[kept[sid]] += 1
        elif uploaded.get(sid, "") > through:
            reasons["uploaded_after_the_last_file"] += 1
        else:
            reasons[r["unlisted_reason"]] += 1
    return {"labels": sum(reasons.values()), "by_reason": dict(sorted(reasons.items()))}


def _write_summary(work: Path, summary: dict[str, Any]) -> None:
    (work / "summary.json").write_text(json.dumps(summary, indent=1), encoding="utf-8")


def _stop(work: Path, summary: dict[str, Any], because: str) -> dict[str, Any]:
    """End the update with ``status = stopped``: the summary is written, nothing is built."""
    summary["status"] = "stopped"
    summary["stopped_because"] = because
    _write_summary(work, summary)
    return summary


def _listed(listing: dict[str, Any]) -> dict[str, Any]:
    """The export date and the total number of labels a listing names."""
    export_date, _parts = bulk.label_parts(listing)
    total = int(listing["results"]["drug"]["label"].get("total_records") or 0)
    return {"export_date": export_date, "total_records": total}


def run(
    prev_tables: Path,
    prev_structure: Path,
    work: Path,
    sources: Sources,
    workers: int = 1,
    log: Callable[[str], None] = print,
    timer: Callable[[], float] | None = None,
    retry_wait: float = RETRY_WAIT,
    sleep: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    """One update; returns (and writes to ``work/summary.json``) its counts.

    When a part does not belong to the export the listing names (openFDA was publishing an
    export during the run), the update waits ``retry_wait`` seconds, reads the listing once more
    and starts over from it, with nothing kept from the first attempt; the summary's
    ``export_retry`` says so. A second such part ends the update: the summary is written with
    ``status = failed`` and the exception is raised.
    """
    clock = timer or time.monotonic
    start = clock()
    work = Path(work)
    work.mkdir(parents=True, exist_ok=True)
    prev_summary = json.loads(
        (Path(prev_tables) / "build_summary.json").read_text(encoding="utf-8")
    )

    def attempt(listing: dict[str, Any], notes: dict[str, Any]) -> dict[str, Any]:
        return _attempt(
            listing, notes, prev_summary, Path(prev_tables), Path(prev_structure), work, sources,
            workers, lambda: clock() - start,
        )  # fmt: skip

    listing = sources.listing()
    try:
        return attempt(listing, {})
    except bulk.ExportChanged as exc:
        # Raised only while the parts are fetched and checked, before anything is built.
        because = str(exc)
    log(because)
    log(f"waiting {retry_wait / 60:g} minutes, then reading the listing once more")
    sleep(retry_wait)
    again = sources.listing()
    retry = {
        "because": because,
        "waited_seconds": retry_wait,
        "first_listing": _listed(listing),
        "second_listing": _listed(again),
    }
    log(
        "starting over from the second listing: the export of {export_date}, {total_records:,} "
        "labels".format(**retry["second_listing"])
    )
    # On record before the second attempt, so a failure of any kind in it leaves a summary that
    # names the retry; an attempt that ends writes its own over it.
    failed = {
        "previous_export": prev_summary["export_date"],
        "listed_export": retry["second_listing"]["export_date"],
        "export_retry": retry,
        "status": "failed",
    }
    _write_summary(work, failed)
    try:
        return attempt(again, {"export_retry": retry})
    except bulk.ExportChanged as exc:
        _write_summary(work, {**failed, "failed_because": str(exc)})
        raise


def _attempt(
    listing: dict[str, Any],
    notes: dict[str, Any],
    prev_summary: dict[str, Any],
    prev_tables: Path,
    prev_structure: Path,
    work: Path,
    sources: Sources,
    workers: int,
    elapsed: Callable[[], float],
) -> dict[str, Any]:
    """The whole update from one reading of the listing (``notes`` go into its summary)."""
    prev_export = prev_summary["export_date"]
    prev_release = (prev_summary.get("structure") or {}).get("release_date") or prev_export
    # The day the last build's structure was read through (its full release, or the last day its
    # update files covered), and the full release it started from.
    prev_full = (prev_summary.get("dailymed") or {}).get("full_release") or prev_release
    new_export, _ = bulk.label_parts(listing)
    summary: dict[str, Any] = {
        "previous_export": prev_export,
        "listed_export": new_export,
        **notes,
    }
    if new_export <= prev_export:
        summary["status"] = "no_new_export"
        _write_summary(work, summary)
        return summary
    choice = sources.dailymed_choice(prev_release, new_export)
    summary["dailymed_full_release"] = prev_full
    summary["dailymed_updates_through"] = prev_release  # until new files are read
    summary["dailymed_coverage"] = choice.coverage
    if choice.coverage["weekdays_missing"] or choice.stop:
        # Checked before any download: no update file is listed any more for these weekdays
        # (or a monthly file that holds them cannot be read), so their new label versions could
        # not be read and would fall to `unlisted` silently.
        return _stop(work, summary, choice.stop or "dailymed_update_files_missing")
    parts = sources.label_parts(listing)
    ndc, dm = sources.listings(listing)
    updates = sources.dailymed_download(choice)
    summary["dailymed_update_files"] = len(updates)
    listings = listed.load(ndc, dm)
    rules = {}
    pairs_prev = pq.read_table(
        Path(prev_tables) / "section_pairs.parquet", columns=["heading_key", "rule_status"]
    )
    for k, s in zip(
        pairs_prev["heading_key"].to_pylist(), pairs_prev["rule_status"].to_pylist(), strict=True
    ):
        if s and s != "pending_hand_check":
            rules[k] = s
    first = work / "pass1"
    tables.Builder(
        parts, first, new_export, log=lambda s: None, workers=workers, listings=listings
    ).run()
    labels_new = pq.read_table(first / "labels.parquet", columns=["set_id", "version"]).to_pylist()
    fresh = work / "structure-new"
    if updates:
        structure.build(updates, new_export, first, fresh, workers=1, log=lambda s: None)
    new_dirs = [fresh]
    if any(f.kind == "monthly" for f in choice.files):
        # Only the versions no weekly or daily file held are looked for in the monthly file:
        # every member of a set id still needed is read, so each label ends as a whole read of
        # the monthly file would leave it (its configuration rests on its own set id's rows).
        need = needed_set_ids(Path(prev_structure), [fresh], labels_new)
        try:
            got, summary["dailymed_monthly"] = sources.dailymed_members(choice, need)
        except remote_zip.MemberCheckFailed as exc:
            summary["dailymed_member_check"] = str(exc)
            return _stop(work, summary, "dailymed_member_check_failed")
        except (remote_zip.RemoteZipError, RangeNotHonored) as exc:
            summary["dailymed_monthly_error"] = str(exc)
            return _stop(work, summary, "dailymed_monthly_unreadable")
        if got:
            monthly_dir = work / "structure-monthly"
            structure.build(got, new_export, first, monthly_dir, workers=1, log=lambda s: None)
            new_dirs.append(monthly_dir)
    back = LookBack([], {}, {})
    if listings.has_dailymed:
        back = plan_look_back(
            labels_new,
            needed_set_ids(prev_structure, new_dirs, labels_new),
            other_version_set_ids(prev_tables, [prev_structure, *new_dirs]),
            listings, choice.listed, choice.files, prev_full, prev_release,
        )  # fmt: skip
    looked: dict[str, Any] = {}
    back_dir = work / "structure-look-back"
    if back.files:
        try:
            got, looked = sources.dailymed_look_back(back)
        except remote_zip.MemberCheckFailed as exc:
            summary["dailymed_member_check"] = str(exc)
            return _stop(work, summary, "dailymed_member_check_failed")
        except (remote_zip.RemoteZipError, RangeNotHonored) as exc:
            summary["dailymed_look_back_error"] = str(exc)
            return _stop(work, summary, "dailymed_look_back_unreadable")
        if got:
            structure.build(got, new_export, first, back_dir, workers=1, log=lambda s: None)
            new_dirs.append(back_dir)
    merged = work / "structure"
    # Read through the last day the chosen files cover (never the export day itself when it has no
    # file yet): the next update starts after that day, so a file DailyMed posts later is read.
    through = min(max((d for f in choice.files for d in f.days), default=prev_release), new_export)
    through = max(through, prev_release)
    summary["dailymed_full_release"] = prev_full
    summary["dailymed_updates_through"] = through
    summary.update(_carry_structure(Path(prev_structure), new_dirs, labels_new, merged, through))
    final = work / "tables"
    tables.Builder(
        parts, final, new_export, log=lambda s: None, workers=workers, listings=listings,
        structure_dir=merged, rule_status=rules,
    ).run()  # fmt: skip
    nci_sha: dict[str, str] = {}
    for name in ("nci_summaries", "nci_pairs", "nci_text"):
        if (Path(prev_tables) / f"{name}.parquet").exists():
            shutil.copyfile(Path(prev_tables) / f"{name}.parquet", final / f"{name}.parquet")
            nci_sha[name] = durable.sha256_file(final / f"{name}.parquet")
    summary["nci_sha256_carried"] = nci_sha
    ch = changes.write(Path(prev_tables), final, work / "changes.parquet")
    summary["changes"] = ch.get("changes", {})
    summary["labels_changed"] = ch.get("rows", 0)
    old = dict(
        (r["set_id"], r["configuration"])
        for r in pq.read_table(
            Path(prev_tables) / "labels.parquet", columns=["set_id", "configuration"]
        ).to_pylist()
    )
    moved: Counter[str] = Counter()
    new_conf = pq.read_table(
        final / "labels.parquet",
        columns=["set_id", "version", "configuration", "unlisted_reason", "dailymed_version"],
    ).to_pylist()
    for r in new_conf:
        before = old.get(r["set_id"])
        if before and before != r["configuration"]:
            moved[f"{before}_to_{r['configuration']}"] += 1
    summary["moved"] = dict(moved)
    summary["configurations"] = dict(Counter(r["configuration"] for r in new_conf))
    if listings.has_dailymed:
        counts, kept = _look_back_counts(back, looked, back_dir, new_conf)
        summary["look_back"] = {"after": prev_full, "through": prev_release, **counts}
        summary["fell_although_served"] = _fell_although_served(
            old, new_conf, kept, listings.dailymed_uploaded, through
        )
    built = json.loads((final / "build_summary.json").read_text(encoding="utf-8"))
    built["dailymed"] = {
        "full_release": prev_full,
        "updates_through": through,
        "update_files": [f.name for f in choice.files],
        "look_back_files": [f.name for f in back.files if f.name in looked],
    }
    (final / "build_summary.json").write_text(json.dumps(built, indent=1), encoding="utf-8")
    codes.build(
        final, workers=workers, log=lambda s: None, structure_path=merged / "structure.parquet"
    )
    manifest = bulk.read_manifest(Path(parts[0][1]).parent / "manifest.csv")
    problems, _info = release.check(final, manifest, "unmarked", verify_hashes=False)
    summary["release_check_problems"] = len(problems)
    summary["release_check"] = "passed" if not problems else "failed"
    summary["status"] = "ready" if not problems else "stopped"
    summary["new_export"] = new_export
    summary["seconds"] = round(elapsed(), 1)
    summary["finished"] = datetime.now().astimezone().isoformat(timespec="seconds")
    _write_summary(work, summary)
    if problems:
        (work / "release_check_problems.txt").write_text("\n".join(problems), encoding="utf-8")
    return summary
