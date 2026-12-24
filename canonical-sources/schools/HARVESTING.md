# Harvesting real school data (token-free, offline parsing)

## Dependencies — what you actually need

**Checking school IDs needs nothing but Python 3.10+.** `tools/msid_lookup.py` is pure standard
library: it downloads FLDOE's own file and checks every school against it. No `pip install`.

| If you do this | You need |
|---|---|
| `msid_lookup.py --fetch` / `--reconcile`, and the `schools.py` queries | **nothing** (stdlib) |
| Read an `.xlsx` MSID file | `openpyxl` |
| `ocps_resources.py` crawl of district pages | `requests`, `beautifulsoup4` |

**If anything dependency-related misbehaves, run the doctor first** (also pure stdlib, always runs):

```bash
python3 tools/doctor_env.py          # full report + verdict
python3 tools/doctor_env.py --json   # paste this back to Claude if stuck
```

It finds every Python install on your machine (the common Windows trap is having one under your
user profile AND one in a shared/all-users location), tells you which one runs the tools, whether
`pip` installs into that same one, and the exact fix. **Golden rule when two Pythons exist:** install
with `python -m pip install <pkg>` (binds pip to the python that runs the tools), never bare `pip`.


The school lists here began as **curated seeds**. Their state IDs and open/closed status are
checked against FLDOE's own file with `tools/msid_lookup.py`: no model tokens, and nothing guessed.

## The MSID source: FLDOE's School Verification Report

The authoritative list is FLDOE's **Education Data System (EDS)** at
https://eds.fldoe.org/EDS/MasterSchoolID/. Its **Downloads** page offers the
**School Verification Report**: every Florida school, active and inactive, with open/close dates,
as a tab-separated file (named `.xls`). `--fetch` downloads it; or download it in a browser.

The report also lists principals' names and e-mail addresses. `msid_lookup.py` reads only the
school ID, name, activity code and dates, and `--fetch` saves the file under `.harvest-cache/`
(gitignored, never packaged): **never commit the raw file.**

```bash
python3 tools/msid_lookup.py --fetch                                   # or --msid-file <downloaded file>
python3 tools/msid_lookup.py --inspect --district 48                   # what it detected (no writes)
python3 tools/msid_lookup.py --reconcile --as-of YYYY-MM-DD            # dry-run, all districts
python3 tools/msid_lookup.py --reconcile --as-of YYYY-MM-DD --confirm  # write + rebuild the index
```

`--reconcile` checks every school's current MSID against the report: **confirmed** (same school),
**corrected** (the name matches a different MSID), **kept for review** (same MSID, overlapping
name: probably renamed) or **reset** to a `DDXXXX` placeholder (unresolved), and sets `status` /
`status_effective` from the report (A open, C closed, F planned). Matching is level-aware:
"Elementary", "Middle" and "High" are kept, so two same-name schools at different levels can never
share an MSID, and no MSID is ever given to two schools.

**It is safe to re-run.** Once a school's ID has been verified, the tool never changes or clears it.
When the report later disagrees (Florida renamed the school, gave it a new number or dropped the ID),
the school is printed as `REVIEW` and nothing about it changes. An entry with a placeholder and an
`id_note` (a school with several official IDs) is left alone. Every ID and status that does change is
printed by name. And nothing is written, for any district, when the file has no open/closed column (a
browser-saved EDS list can only preview), is older than the last check, or would change more than 10%
of a district, which is what a damaged or reformatted file looks like.

**What to do with a `REVIEW` line:**
- *Florida's name for this ID has changed*: set the entry's `school_name` to the new name, keep the old
  one in `former_names`, and run again. (Where FLDOE's name only differs from the everyday one, as in
  "WILLIAM S MAXEY ELEMENTARY" for Maxey Elementary, the tool keeps it as `official_name` and does not ask.)
- *Florida closed this ID and lists the same name, open, as ...*: a new number. Put the new ID in the entry.
- *The name also fits another open school*: find out which one it is before the ID is trusted.
- To let the tool decide a school again from scratch, delete its `verified` date.

**"Not in the report" does not mean "made up".** The report shows each school's **current** name
only, so a renamed school looks as if it never existed. Look for the old name in the federal
Common Core of Data (NCES), which lists every public school by year under the same state number.
The Urban Institute serves it by year and district
(https://educationdata.urban.org/documentation/schools.html):
`https://educationdata.urban.org/api/v1/schools/ccd/directory/2017/?leaid=1201470` is Osceola in
2017, and `seasch` ends in the four-digit state school number. There, 49-0161 is AVANT GARDE
ACADEMY K8 OSCEOLA; FLDOE now calls it VICTORY K8 OF OSCEOLA. District ids: Brevard 1200150, Lake
1201050, Orange 1201440, Osceola 1201470, Polk 1201590, Seminole 1201710, Volusia 1201920. The
service is slow at busy times: a timeout means try again later, not that the school is missing.

Record what you find in the entry's `former_names` and `id_evidence`. When several official
schools fit, assign none and write a decision record: `canonical-sources/schools/decide.py` builds one for
`school-decisions.json` (policy: `shared/context/minority-report.md`).

## Optional: the all-in-one local runner

`tools/local_harvest.py` chains the steps for all 7 Central FL districts + writes `HARVEST_REPORT.md`
and (with `--push`) commits the results. If its `--fetch` step fails, it checks no school: download the
report in a browser and run `msid_lookup.py --reconcile --confirm --msid-file <file>` yourself.
`HARVEST_REPORT.md` lists every change and every school the check printed as `REVIEW` or `BLOCKED`; a
refused run writes nothing and is never pushed. The runner's steps are token-free:

1. `msid_lookup.py --reconcile` — check every district's MSIDs against the report
   (level-aware; verified IDs never cleared; unresolved schools reported, never guessed).
2. `ocps_resources.py --fetch` — crawl OCPS public pages → `districts/ocps/resources.json`.

Then it writes `HARVEST_REPORT.md` (match rates + gaps) and, with `--push`, commits and
pushes everything to the current branch. **That push is the report-back channel:** the
next Claude session reads the updated JSON + report with zero tokens spent harvesting.

## Options

```bash
python3 tools/local_harvest.py                 # all 7 districts, write report, don't push
python3 tools/local_harvest.py --district 48   # OCPS only
python3 tools/local_harvest.py --no-resources  # MSID matching only, skip the page crawl
python3 tools/local_harvest.py --district 48 --push
```

## What's authoritative

- **School list + MSID + open/closed:** FLDOE Master School ID file.
- **Magnet/choice programs + district resources:** OCPS public pages.
- Every record keeps `source` + `verified`; nothing is marked verified until the harvest
  confirms it against the authority. `human_review_required: true` on programmatic output.

## Individual tools (if you want to run a step by hand)

```bash
python3 tools/msid_lookup.py --fetch
python3 tools/msid_lookup.py --reconcile --district 48             # dry-run report
python3 tools/msid_lookup.py --reconcile --district 48 --confirm   # write
python3 tools/ocps_resources.py --fetch                        # then --check to view offline
```
