# Automation

A weekly run reads the newest export, finds new and changed labels, builds the next dataset
version and delivers it as a **draft pull request** on the Hugging Face dataset, which is
published only when the maintainer reads it and merges it (the pattern of the CommonsWire
weekly update). It runs on GitHub Actions: `.github/workflows/weekly-update.yml`, with the stop
issue in `.github/workflows/failure-issue.yml`. Version 0.2.0 was the first weekly update, built
and delivered from the maintainer's Mac; the workflow builds 0.2.1 and every version after it.

## What the source allows and requires
- The label data are updated weekly (dataset page: "Frequency Weekly"); the export of
  2026-11-13 is dated in `download.json` (`export_date`, `meta.last_updated`).
- Any record may change in any update, so the run downloads **all** parts every week and
  never patches: "you cannot simply download 'new' files to keep your downloaded version up to
  date" (`docs/sources.md`).
- 15 requests a week (`download.json` and 14 parts, about 1.9 GB) is far inside the limits for
  requests without a key (1,000 a day); no key is needed.

## The weekly run
1. **When.** A GitHub Actions schedule, Mondays at 02:23 UTC (07:23 UTC until 2026-12-16), plus
   a button to run it by hand. openFDA now lists a new export on most weekdays, so each run
   takes the newest. The hour is chosen to keep clear of openFDA's publication:
   - **GitHub starts scheduled runs late.** The first three, due at 07:23 UTC, started 13.0,
     13.5 and 20.5 hours later.
   - **openFDA seems to publish overnight in the United States.** The export of 2026-11-27
     appeared between 00:35 and 13:23 UTC that day, and one was being published at 03:54 UTC on
     2026-12-15. On Monday 2026-11-30 at 20:25 UTC, and on Monday 2026-12-07 at 20:55 UTC, the
     listing still named Friday's export.
   - **So a run due at 02:23 UTC on Monday should miss it either way.** On time, it runs on
     Sunday evening in the United States; as late as those three, between about 15:25 and 22:55
     UTC on Monday. A later hour would push a late run into the next night.

   This rests on a few weeks of runs. A run that meets a publication all the same waits and
   starts over once (see "An export published during a run" below).
2. **Check for a new export.** Read `download.json`; if `export_date` equals the last release's,
   stop with nothing to do.
3. **Download.** The 14 parts, one at a time, each streamed and checked against its size; the
   runner's disk holds the 1.9 GB zipped and nothing is unpacked (a standard runner had 87 GB
   free at the start on 2026-11-27, and 82 GB at the lowest).
4. **Structure from DailyMed** (for the `current` configuration). The full release (6 parts,
   18.1 GB) is read once; each week only DailyMed's update files since the last run are
   fetched. DailyMed's page lists one file per working day for the current week and one file
   per week (Monday to Friday) for the weeks before it, so the update takes the daily files of
   the current week and the weekly file of each earlier week, never both for one day
   (2026-11-26: the weekly file of 2026-11-16 to 20, 466.69 MB, and the daily files of 11-23 to
   11-25). **Coverage rule:** a weekday of the span that no listed file covers and that falls
   before the days the page lists one by one means its weekly file is no longer listed; the
   update then stops before anything is downloaded (`status = stopped`,
   `dailymed_update_files_missing`). A weekday without a file among the daily ones (a holiday,
   or the export day itself) is counted and allowed. **At a month's end** DailyMed folds the
   past month's weekly files into one monthly file, so a day whose weekly file is gone is read
   from its month's file (see "A month's end" below). A label changed since the last run is read from the update
   that holds its new version, or, when DailyMed published that version before openFDA's export
   had it, from the earlier file that holds it (see "A version DailyMed published before
   openFDA's export" below); an unchanged label keeps the structure of the last build. The
   zip file metadata (7.65 MB) is read again for the "served" flag and for the day each version
   was uploaded. About 0.7 GB a week, read
   in place like the full release (the first run, on 2026-11-27, read one daily file of
   129 MB). The weekly run never reads the full release: it rebuilds the last version's structure
   from the published `current` tables (their measures from structure) and reads only update
   files. Whether
   the full release must be read again from time to time (DailyMed replaces it on its own
   schedule) is still open; each run's report gives the update files and their label counts.
5. **Parse and build** the three tables (`docs/schema.md`) for labels in scope, with the two
   small listing files read the same day (`plainpairs listed-download`, then
   `plainpairs build --listed --structure`), then the codes (`plainpairs codes --structure`).
6. **Compare with the last release, by set id**, using only the record layer (every text has
   its SHA-256 there, so no text is needed to tell what changed):
   - **new label:** a set id not in the last release;
   - **new version, same texts:** a higher `version` with every section hash unchanged (the
     source often re-issues a label for packaging or listing changes);
   - **changed text:** any prescriber section or patient text whose hash changed, recorded per
     section, so a researcher can ask which sections changed and how often;
   - **patient text added or dropped:** a guide or insert that appears or disappears (a label
     can enter or leave the scope this way);
   - **identity changed:** the `openfda` block appearing or disappearing, a format change, a
     copyright mark appearing or disappearing (which moves text in or out under the switch);
   - **left the scope or withdrawn:** a set id no longer in the corpus, told apart by the
     export's full list of set ids (`export_ids.parquet`): still in the export but out of
     scope, or gone from the source. Such a label is counted, and it is not in the new
     version's tables (its rows stay in the earlier versions);
   - **unchanged:** carried over as it is.
   The comparison writes one small table per release (`changes`: set id, old and new version,
   what changed), so the history of wording is itself a dataset. `plainpairs changes --old
   <last build> --new <this build>` does this now; the schema is in `docs/schema.md`.
7. **Checks before delivery:** DailyMed's coverage (a weekday its listed files no longer cover
   stops the run before any download); the release check of the build (`docs/schema.md`,
   "Release rules"); the pack check, with the easy-access layer row for row; Hugging Face's card
   validator; open removal requests and open pull requests on the dataset. Not built: a limit on
   how far the counts may fall from one version to the next.
8. **Deliver** as a draft pull request on the Hugging Face dataset, with the run's report (counts
   only) as its description, from a token that can read the dataset and open pull requests on
   it, nothing more; then the pull request is checked signed out by hash. The maintainer reads
   it and merges it to publish. A run that stops or fails opens an issue in this repository.
9. **Kaggle mirror and Zenodo:** by hand, monthly and at minor releases, as for CommonsWire.

## Versions over time
The source keeps only the current version of each label, so the weekly releases become the
record of how label wording changes (for example under a final Patient Medication Information
rule). Each version names the export it was built from (`export_date` in every row, and the
manifest's `sources`), and each update counts what changed against the version before it (the
run's report, in the pull request's description). The tables hold no first-seen or last-seen
dates: a label's history is read across versions.

## Guards
- A weekly version reaches the dataset only as a draft pull request, which the maintainer
  publishes and merges; the workflow's token cannot write to `main` or tag.
- `DELIVERY_ENABLED` in the workflow, and the schedule with it; a removal request or a pull
  request still open on the dataset stops the next delivery.
- Actions pinned to commit SHAs; `HF_TOKEN` read in one step only.
- No model calls in the weekly run.

## The workflow (2026-11-27)
One job, `update`, builds, checks and delivers, because jobs share no disk. It runs in the
environment `release` (deployments from `main` only), which holds the secret `HF_TOKEN`: a
fine-grained Hugging Face token for `obadakr/plainpairs` only, with read access and "Open pull
requests", and no write. Its steps:

1. check out the repository (no saved credentials), set up uv and Python 3.12 (no cache) and
   install the locked project;
2. count what must stop a delivery: open removal requests on the repository (issues labelled
   `takedown`) and open pull requests on the dataset. With delivery on, either one stops the
   run before it builds anything;
3. download the published version anonymously, only the ten files `--from-pack` reads (the
   manifest, each configuration's labels, patient texts and section pairs, and the NCI tables:
   58 MB for 0.2.0), and name the next version (`python -m plainpairs.weekly next-version`:
   the last number raised, 0.2.0 to 0.2.1);
4. `plainpairs update --from-pack` with four workers and the caps of 200 calls and 7 GB,
   counted from the step's start;
5. if the update is ready: `release build` and `release check` (the pack on its own, with its
   easy-access layer row for row), then Hugging Face's own card validator;
6. the run's report (`python -m plainpairs.weekly report`): counts, dates, names and hashes only,
   from named fields of `summary.json`, the manifest and the usage log. It is the job summary,
   the stop issue's body and the pull request's description;
7. **deliver** (delivery on, the update ready): the only step that reads `HF_TOKEN`, in its own
   `env`. `hf auth whoami`, then `hf upload ... --create-pr`, which opens a draft pull request
   titled "PlainPairs VERSION" with the report as its description;
8. **check** the pull request signed out (no token in the step, an empty `HF_HOME`):
   `python -m plainpairs.weekly pr-check` finds the open pull request by its title and compares
   every file of `refs/pr/N` with the pack by hash (data and easy-access files by LFS SHA-256
   and size or by git blob id; README, LICENSES and the manifest by blob id), and fails on any
   file the pack does not have.

A second job, `report`, runs when the first fails or stops: it calls `failure-issue.yml`, which
opens an issue titled "Weekly update stopped", or comments on the one already open, with the
report (counts only). While delivery is off, it writes the would-be issue to the job summary.

**Measured.** The first run by hand, with delivery off (2026-11-27, run 46011002223), took
1 h 2 min 39 s on a standard runner, 3,273 s of it in the update: 19 calls and 2,048,518,491
bytes, inside the caps of that time (120 calls and 4 GB). Free space on the runner was 87 GB at the start,
84 GB after the update and 82 GB after the pack. It built 0.2.1 from the export of 2026-11-27
(3 labels with record fields changed only), and every check passed: the release check (0
problems), the pack check and the card validator. The two delivery steps were skipped and no
issue was opened. The first run with delivery on (the same day, run 46021762042, after the
switch-on) took 53 min 43 s, 2,803 s of it in the update. It read the same export and the same
DailyMed file (19 calls, the same bytes, the same free space) and built the same 0.2.1. It
opened the draft pull request #2 "PlainPairs 0.2.1" on the dataset, and its signed-out check
found 40 of 40 files matching the pack by hash and none extra. The maintainer published and
merged it as the dataset commit "PlainPairs 0.2.1 (#2)".

**Switched on and off.** The schedule (Mondays, 02:23 UTC) and `DELIVERY_ENABLED: "true"` change
together, in one pull request (a test checks it). They were switched on on 2026-11-27; the first
scheduled run is on Monday, 2026-11-30. Setting `DELIVERY_ENABLED` back to "false"
makes every run a dry run: it builds and checks, uploads nothing and opens no issue. A run can
always be started by hand from the Actions tab.

**Versions.** Weekly versions (0.2.1, 0.2.2, ...) are not tagged (the token cannot tag): each is
the dataset commit titled "PlainPairs 0.2.N (#K)", and its manifest names it. Minor versions
(0.2.0, 0.3.0) are built and tagged by hand from the Mac with the publish script, with a GitHub
release and a Zenodo record. The Kaggle mirror is not updated from here: it gets a new version
by hand, about monthly.

**Never.** No job runs on pull requests, so a fork's pull request never reaches the workflow or
its secret. Every action is pinned to a full commit SHA. Nothing is uploaded as an artifact.
Logs, the job summary, the issue and the pull request's description hold no label or summary
text. The workflow uses no model and no paid service.

## A month's end
DailyMed's page lists daily files for the current week, weekly files (Monday to Friday) for the
weeks before it, and monthly files (`dm_spl_monthly_update_nov2026.zip`) for past months. Early
in a month the past month's weekly files leave the page, folded into its monthly file. The week
that runs from one month into the next (11/30 to 12/04 in 2026) stays a weekly file. On
2026-12-07 the page held the monthly files of May to November 2026, one weekly file and the
week's daily files. The last version had read DailyMed through 2026-11-26, so 2026-11-27 was in
no daily or weekly file. The update stopped twice that day (runs 47827583572 and 47916878594),
after two calls each, before any download, as designed.

What the update does since then:

- **Which file.** A monthly file is chosen only for a weekday of the span that no listed weekly
  or daily file covers and that its month holds. While a month's weekly files are still listed
  beside its monthly file, they are read and the monthly file is not. A weekday that no daily,
  weekly or monthly file covers still stops the update before any download.
- **What is read.** A monthly file is two to three GB (2.41 GB for November 2026), and the
  update needs only a few of its labels, so it is never downloaded whole:
  - Before any download, the update reads the file's zip directory with two byte-range
    requests: the file's last 128 KiB and the rest of the directory (`plainpairs.remote_zip`).
    A file that does not answer ranges, or whose directory cannot be read, stops the update
    there.
  - After the first build, and after the weekly and daily files have been read, it reads only
    the members of the set ids whose versions are still to be found. These are the labels whose
    set id and version neither the last version's structure nor those files hold. It reads them
    in at most 60 ranges, joining the closest first, within what is left of the call and byte
    caps.
  - Every member of such a set id is read. A label's configuration rests only on its own set
    id's rows, so each label ends as a whole read of the file would leave it.
- **How it is checked.** Each member read is checked against the zip directory's CRC-32 and
  size, and a member that fails stops the update (`dailymed_member_check_failed`). The page's
  MD5 covers the whole file, so it cannot check a partial read; the summary and the report say
  so. The members read are written once to a new zip next to the update files, read back, and
  given a note of counts and their SHA-256.
- **How members are named.** November 2026's file held 6,001 entries (read on 2026-12-09):
  - 5,993 label members, the number the page lists, each named `<kind>/<YYYYMMDD>_<set id>.zip`
    with each set id once, and stored;
  - 6 folders and 2 text files.

  The date in a member's name is not always the day DailyMed published the label (the weekly
  file of 11/16 to 11/20 holds names dated 11/14 to 11/19), so members are chosen by set id,
  never by date.

The first run across a month's end (run 48353811394, started by hand on 2026-12-09) built
version 0.2.2 from openFDA's export of 2026-12-09 and DailyMed through 2026-12-08:
- **Coverage.** 9 weekdays after 2026-11-26: 5 covered by a weekly file, 2 by daily files and 1
  (2026-11-27) by November's monthly file; 2026-12-09 had no file yet.
- **What it read of the monthly file.** 15,498 set ids had versions that neither the last
  version nor the weekly and daily files held. 168 of them had a member in the monthly file.
  Their 168 members (79.9 MB) were read in 60 ranges, 99.3 MB in all, about 4% of the file's
  2.59 GB, and every one passed its check.
- **The run.** 83 requests, 62 of them ranges, and 2.95 GB read. The update took 3,409 seconds
  and the whole run 66 minutes. The runner's free space did not fall below 82 GB.

## A version DailyMed published before openFDA's export
DailyMed often publishes a label's new version days or weeks before openFDA's export has it. An
update keeps only the versions that match the export of its day, and the next one reads only
DailyMed's files for the days since. A version that came early was therefore read too soon once
and never again, and its label fell to `unlisted` when openFDA caught up. Version 0.2.3 lost
137 labels from `current` this way. DailyMed had uploaded 136 of the new versions on 2026-11-23;
0.2.0 read that day's file while openFDA's export still held the versions before them.

What the update does since then, after it has read its usual files:

- **What it looks for.** Of the labels whose version no file has given yet, two kinds:
  - DailyMed's label list serves the label's own version and dates its upload after the full
    release and no later than the last day already read through;
  - the label's reason is `other_version`, and DailyMed serves a newer version or no longer
    lists the label. The list does not date such a version, so it is looked for in every
    listed file from the full release up to the day it was replaced (or the last day already
    read through).
- **Where.** The label list (read by every run) gives the day the version it serves was
  uploaded, and that day falls in the daily, weekly or monthly file that holds it: true of all
  2,374 label members checked in the files of 2026-11-16 to 11-25. So the day names the file,
  and nothing is kept from one run to the next. A file the run has already read is not opened
  again.
- **How.** Each file's zip directory is read by byte ranges, then only the members wanted, in
  at most 60 ranges a file, as for a monthly file. The files with the fewest members go first,
  and the calls left under the cap are shared between the files. Every member is checked
  against the directory's CRC-32 and size.
- **What stops the run.** A member that fails its check (`dailymed_member_check_failed`), or a
  listed file whose directory or members cannot be read (`dailymed_look_back_unreadable`).
- **What does not.** A file DailyMed no longer lists, or has taken away since the page was read:
  its labels stay `unlisted` and are counted.
- **The record.** `summary.json` holds `look_back`: the days covered, the labels looked for and
  found, the files, ranges and bytes, and the labels kept `unlisted`, by reason. The run's
  report says the same in one line.

The report also gives the number of labels that **fell from `current` although DailyMed serves
their version**. It should be 0. Above 0, the line gives the reasons. One of them is no fault:
DailyMed uploaded the version after the last file it has posted, and the next update reads it.

**What it costs.** On 2026-12-16 DailyMed's files were sized for the labels of 0.2.3, from their
zip directories only. There were 173 labels to look for. The list dates the versions of 165 of
them, and each of the 165 has a member in the file that covers its day (164 of them in
November's monthly file). With the other 8 labels, that is four files, 75 requests and 112 MB.

**What it does not reach.** Versions uploaded before the full release. 0.2.3 has 93 `unlisted`
labels whose version DailyMed served before 2026-11-13, and no update file would give them:

- 43 are plasma derivatives and cellular therapies, kinds that the human prescription release
  does not hold;
- 38 were uploaded on 2026-01-12. The full release misses that day: the list dates 1,120 labels
  to it, and the release holds none of them in that version (101 in an older one). The oldest
  update file listed is May's;
- 8 are in the release in their own version, with a patient text that the XML lacks or words
  differently;
- 4 are not in the release, and the openFDA record names no product type.

## An export published during a run
openFDA writes each new export over the old one's files: the part addresses never change, and
`download.json` names the export they should belong to. While an export is being published, the
listing and the parts can disagree. The scheduled run of 2026-12-14 started at 03:54 UTC on
2026-12-15 (run 49458713828) and met this: the listing named the export of 2026-12-14 (265,895
labels), and the first part was still that of 2026-12-11 (a total of 265,657). Every part says
in its own `meta` which export it belongs to, and the update checks it (`bulk.check_part`), so
the run stopped after one part. The same run started again by hand at 16:06 UTC read the export
of 2026-12-15 whole and built version 0.2.3.

What the update does since then, when a part does not belong to the export the listing names:

- **It waits, then reads the listing once more.** The wait is 60 minutes
  (`plainpairs update --retry-wait MINUTES`); the job's limit of 300 minutes leaves room for the
  wait and two attempts.
- **It starts over from the second listing**: the comparison with the last version's export, the
  choice of DailyMed's files, and every part. A newer export is built as usual. One that is not
  newer than the last version's ends the run with `no_new_export`.
- **Nothing of the first attempt is used.** Its folder, with the parts and their manifest, is
  renamed next to itself (`2026-12-14.set-aside-1`), never deleted, and the second attempt
  downloads every part again. This matters most when the second listing names the same export
  and the parts have caught up: the part that failed its check would otherwise be found on disk
  and fail again.
- **It tries again once only.** If a part still does not belong, the run fails with the same
  message and opens the stop issue.
- **The record.** `summary.json` holds `export_retry`: the failed check's message, the wait, and
  the export date and total of both listings. The run's report says the same in one line, and
  a failed run's report gives the reason.

Both attempts count against the run's caps (200 calls and 7 GB; 120 calls and 4 GB until
2026-12-16). A whole run read 2.9 GB in December 2026, 1.9 GB of it the parts, so two full
exports and DailyMed's files fit, with room for the export to grow.

Only this check leads to a second attempt. A part that cannot be downloaded, or any other error,
ends the run as before.

## Text from NCI's cancer information summaries (configuration `nci`)
NCI updates its summaries one at a time, each with its own "Updated" date, and its sitemap's
dates are a site-wide publishing date, not a change date (752 of 757 summary pages carried one
day in October 2026). So a change cannot be seen without reading the pages.

- **Cadence: every three months**, not weekly. A full reading on 2026-11-15 took 760 requests
  (robots.txt, the reuse policy, the sitemap index and the page sitemap, then 756 summary pages),
  149.3 MB and 65 minutes at one request every 5 seconds, with every answer 200. NCI's own
  update dates on that day: only 6 of the 756 summaries were updated in the past 12 months
  (the latest on 2026-10-15); 449 carry a date in 2025 and 196 in 2024. Read every three
  months, the cost is about 3,040 requests and 600 MB a year. If NCI's update rate returns to
  that of 2025, monthly reading (about 9,100 requests a year) is the next step.
- **Each reading:** read the sitemap; read every summary page once; build the three `nci` tables;
  compare each page's `text_sha256` and `nci_updated` with the last build; record the pages that
  changed, appeared or left; deliver with the label release.
- **In a GitHub Actions run** the pages are read and parsed in memory and not kept; the saved
  copies on the maintainer's drive stay the evidence of the first reading.
