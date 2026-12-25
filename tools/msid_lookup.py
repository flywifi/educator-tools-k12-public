#!/usr/bin/env python3
"""FLDOE MSID lookup — keep the Master School IDs in TOS's school indexes right.

The FLDOE Master School ID (MSID = 2-digit district + 4-digit school = 6 digits) is published by the
FLDOE Education Data System at https://eds.fldoe.org/EDS/MasterSchoolID/. Its Downloads page offers
the "School Verification Report": every Florida school, active AND inactive, as a tab-separated text
file (named .xls). `--fetch` downloads it in two polite requests (the home page for a session cookie,
then the file). A browser-saved EDS school list (.html), an .xlsx or a .csv also load.

The report also lists principals' names and e-mail addresses. This tool reads ONLY the school id,
name, activity code and dates and, for a school the list lacks, its street address, town, grade, charter,
setting, service and magnet codes. `--fetch` saves the file under .harvest-cache/ at the repo root, which
is gitignored and outside every folder that gets packaged or shipped: never commit the raw file.

  --fetch      Download the School Verification Report into the (gitignored) cache.
  --inspect    Show detected columns + a per-district preview (no writes). RUN THIS FIRST.
  --reconcile  The recommended refresh. ID-first: every school's current MSID is checked against the
               report and CONFIRMED (same school), CORRECTED (the name matches a different, unclaimed
               MSID), kept for REVIEW (same ID, overlapping name: probably renamed) or reset to a
               DDXXXX placeholder (UNRESOLVED). Status and status_effective follow the report's
               activity code (A open, C closed, F planned), except that a school a person marked
               `consolidated` stays so when the report says closed; `verified` is stamped with the
               file's date (--as-of). Dry-run unless --confirm. Every change is printed.
               SAFE TO RE-RUN: an ID verified on an earlier run is never changed or cleared. When
               Florida renames that school, gives it a new number or drops the ID, it is listed for
               REVIEW and nothing about it changes. An entry with a placeholder and an `id_note` is
               left alone. Nothing at all is written, for any district, when the file has no
               open/closed column, is older than the last check, or would change more than
               --max-changed (10%) of a district. Where FLDOE's name differs from ours ("WILLIAM S
               MAXEY ELEMENTARY" for Maxey Elementary), it is kept as `official_name`, so a later
               run can tell a rename from an everyday name. To accept a rename, set `school_name` to
               the new name; to let the tool re-decide one school, delete its `verified` date.
               Every open school the report has and the list lacks is printed as MISSING, and
               `completeness` says "complete" only when there is none. A new school opens in Florida
               every August, so expect these each summer. NOT COUNTED is an open ID that could not be
               judged (a code this tool does not know, or something Florida has not filled in yet), and NOT CHECKED
               means the file lacks the codes to say: either one makes the list `partial`. FACTS is a
               school whose type, levels, grades or charter flag came from FLDOE's codes, which now say
               something else. What to do with each line: canonical-sources/schools/HARVESTING.md.
  --add-missing  With --reconcile: also add those schools (dry-run unless --confirm). FLDOE's own codes
               give the type, levels, grades, charter flag, magnet and town. An ID counts when it is
               open, has grades and a street address, and is not a number FLDOE keeps for something
               other than a school (scholarships, home education, migrant students, contracted
               residential services, the teen-parent child care program, the district office). Its four
               virtual-school numbers do count. Left for a person: one whose name an entry already has
               (what a renumbered school looks like), and one with a closing date that has passed.
  --match / --apply / --force   The 2026-06 flags. They now run the same check as --reconcile.
  --self-test  Offline checks of the parser, the matcher, --reconcile and --fetch (local stub server).

Matching is LEVEL-AWARE. "Elementary", "Middle" and "High" are kept, so Conway Elementary and Conway
Middle can never share an ID: the 2026-06 matcher stripped those words, and 55 state IDs ended up on
two or more schools (41 of them the same name at another level). An exact match needs identical word
sets; a fuzzy match needs Jaccard overlap >= --threshold, compatible levels and a clear winner. No
MSID is ever given to two schools.
Anything unresolved is reported, never guessed. The report shows CURRENT names only, so an unresolved
school may simply have been renamed: see "Not in the report" in canonical-sources/schools/HARVESTING.md.

Usage:
  python3 tools/msid_lookup.py --fetch
  python3 tools/msid_lookup.py --inspect   --district 48
  python3 tools/msid_lookup.py --reconcile --district 48            # dry-run
  python3 tools/msid_lookup.py --reconcile --district 48 --confirm  # write
  python3 tools/msid_lookup.py --reconcile --add-missing            # what would be added
  python3 tools/msid_lookup.py --self-test

Pass --msid-file to use a file other than the cached report.
"""
from __future__ import annotations

import argparse
import csv
import io
import json
import os
import re
import subprocess
import sys
import time
import urllib.request
from datetime import date
from pathlib import Path


def rebuild_index(root: Path) -> None:
    """Rebuild the offline index after writing schools.json so the gitignored offline.db + its
    committed manifest don't drift. Non-fatal; skip with --no-index."""
    try:
        r = subprocess.run([sys.executable, str(root / "tools" / "offline_index.py"), "--build"],
                           capture_output=True, text=True, timeout=300)
        print(r.stdout.strip() or r.stderr.strip())
        if r.returncode != 0:
            print("  [warn] offline index rebuild non-zero — run `python3 tools/offline_index.py "
                  "--build` manually", file=sys.stderr)
    except Exception as e:
        print(f"  [warn] offline index not rebuilt ({e.__class__.__name__}); run "
              "`python3 tools/offline_index.py --build` and commit the manifest", file=sys.stderr)


ROOT = Path(__file__).resolve().parent.parent
# The raw report lists staff. Keep it out of canonical-sources/ (the hosting image copies that
# folder whole) and out of git: .harvest-cache/ is already gitignored and never packaged.
CACHE_DIR = ROOT / ".harvest-cache" / "msid"
CACHE_FILE = CACHE_DIR / "SchoolVerification.tsv"
SCHOOLS_DIR = ROOT / "canonical-sources" / "schools"

EDS_HOME = "https://eds.fldoe.org/EDS/MasterSchoolID/"
VERIFICATION_PATH = "Downloads/Verification.cfm"     # the School Verification Report
MSID_PAGE = EDS_HOME                                  # kept for callers that print it
USER_AGENT = "TOS-MSID-Lookup/1.1 (public FLDOE school directory)"
DISTRICT_NAMES = {
    "48": ["ocps", "orange"],
    "59": ["seminole", "scps"],
    "49": ["osceola"],
    "35": ["lake"],
    "05": ["brevard"],
    "64": ["volusia"],
    "53": ["polk"],
}


# ---------------------------------------------------------------------------
# MSID file fetching
# ---------------------------------------------------------------------------

def fetch_msid(base: str = EDS_HOME, cache_dir: Path = CACHE_DIR) -> Path:
    """Download the School Verification Report to cache_dir/SchoolVerification.tsv.

    Two requests, one second apart: the EDS home page (it sets the session cookie the download
    needs), then the report. Refuses to save anything that isn't the report's tab-separated table."""
    import http.cookiejar
    cache_dir.mkdir(parents=True, exist_ok=True)
    dest = cache_dir / "SchoolVerification.tsv"
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
    opener.addheaders = [("User-Agent", USER_AGENT)]
    data = b""
    for i, url in enumerate((base, base + VERIFICATION_PATH)):
        if i:
            time.sleep(1.0)
        with opener.open(url, timeout=60) as resp:
            data = resp.read()
    if not data.lstrip(b"\xef\xbb\xbf").startswith(b"DISTRICT\t"):
        raise SystemExit("msid_lookup: the download is not the School Verification Report (FLDOE may "
                         f"have changed the page). Download it in a browser from {EDS_HOME} → Downloads "
                         "→ 'School Verification Report', then pass --msid-file.")
    dest.write_bytes(data)
    print(f"Downloaded {len(data)} bytes → {dest}", file=sys.stderr)
    return dest


# ---------------------------------------------------------------------------
# MSID file parsing
# ---------------------------------------------------------------------------

def _normalize_row(raw: dict) -> dict:
    """Lower-case + underscore the keys; strip values. FLDOE varies caps/spacing across years."""
    return {str(k).strip().lower().replace(" ", "_"): ("" if v is None else str(v).strip())
            for k, v in raw.items()}


def _is_tsv(path: Path) -> bool:
    """The School Verification Report is tab-separated TEXT named .xls; sniff it, don't trust the suffix."""
    head = path.read_bytes()[:4096]
    if head[:2] == b"PK" or head[:4] == b"\xd0\xcf\x11\xe0":      # real .xlsx (zip) / legacy .xls (OLE)
        return False
    return b"\t" in head.split(b"\n", 1)[0]


def _read(path: Path) -> io.StringIO:
    """The file's text. FLDOE serves UTF-8; a copy saved again by Excel on Windows is Windows-1252."""
    raw = path.read_bytes()
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = raw.decode("cp1252", errors="replace")
    return io.StringIO(text, newline=None)


def load_msid_csv(path: Path) -> list[dict]:
    """Parse an FLDOE MSID source into normalized dict rows: the School Verification Report (TSV,
    any suffix), a browser-saved EDS list (.html), an .xlsx (needs openpyxl) or a .csv."""
    rows: list[dict] = []
    if _is_tsv(path):
        # FLDOE does not quote its fields, so a name that starts with a quote mark must not swallow what follows
        # it (the next columns name the principal). Excel does quote: take whole pairs off again.
        for row in csv.DictReader(_read(path), delimiter="\t", quoting=csv.QUOTE_NONE):
            rows.append({k: v[1:-1].replace('""', '"').strip() if len(v) > 1 and v[0] == v[-1] == '"' else v
                         for k, v in _normalize_row(row).items()})
        return rows

    suffix = path.suffix.lower()
    if suffix in (".html", ".htm"):
        # A browser-saved EDS list (eds.fldoe.org/EDS/MasterSchoolID/Selection.cfm): every school is
        # a link Schooldisplay.cfm?DIST=##&SCHL=####>NAME</a>. Names only: no activity code.
        import html as _html
        text = path.read_text(encoding="utf-8", errors="replace")
        pat = re.compile(r'Schooldisplay\.cfm\?DIST=(\d+)&(?:amp;)?SCHL=(\d+)">([^<]+)</a>', re.I)
        for dist, schl, name in pat.findall(text):
            rows.append(_normalize_row({
                "district_number": dist,
                "school_number": schl,
                "school_name": _html.unescape(name).strip(),
            }))
        return rows

    if suffix in (".xlsx", ".xlsm", ".xls"):
        try:
            import openpyxl
        except ImportError:
            raise SystemExit(
                f"\n{path.name} is an Excel file. Install the reader once:\n"
                f"    pip install openpyxl\n"
                f"...then re-run. (Or open it in Excel and Save As CSV and point --msid-file at that.)"
            )
        wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
        ws = wb.active
        header: list[str] = []
        for i, row in enumerate(ws.iter_rows(values_only=True)):
            if i == 0:
                header = [str(c).strip() if c is not None else f"col{j}" for j, c in enumerate(row)]
                continue
            if row is None or all(c is None for c in row):
                continue
            raw = {header[j]: row[j] for j in range(min(len(header), len(row)))}
            rows.append(_normalize_row(raw))
        wb.close()
        return rows

    # default: CSV (handles BOM)
    for row in csv.DictReader(_read(path)):
        rows.append(_normalize_row(row))
    return rows


def _district_col(row: dict) -> str:
    """Extract 2-digit district number from an MSID row."""
    for key in ("district_number", "district_no", "dist_no", "district"):
        if row.get(key, "") != "":
            return str(row[key]).zfill(2)
    for key in ("msid", "school_id", "master_school_id"):
        if key in row and len(row[key]) >= 2:
            return str(row[key])[:2].zfill(2)
    return ""


def _school_col(row: dict) -> str:
    """Extract the school NAME from an MSID row. (The report's SCHOOL column is the number.)"""
    for key in ("school_name_long", "school_name", "school_nm", "name"):
        if row.get(key):
            return row[key]
    v = str(row.get("school", ""))
    return "" if v.isdigit() else v


def _msid_col(row: dict) -> str:
    """Extract full 6-digit MSID from a row (district+school concatenated)."""
    for key in ("msid", "master_school_id", "school_id"):
        if row.get(key):
            return str(row[key]).zfill(6)
    dist = _district_col(row)
    for key in ("school_number", "school_no", "sch_no", "school"):
        v = str(row.get(key, "")).strip()
        if v.isdigit():
            return dist + v.zfill(4)
    return ""


def _status_col(row: dict) -> str:
    for key in ("status", "school_status", "active", "activity_code"):
        if key in row:
            return str(row[key]).strip().lower()
    return "unknown"


def _iso(d: str | None) -> str | None:
    """'06/30/2026' -> '2026-06-30', and the '2026-06-30 00:00:00' an Excel date cell gives; anything
    else, and a date that does not exist, -> None."""
    d = (d or "").strip()
    m = re.fullmatch(r"(\d{1,2})/(\d{1,2})/(\d{4})", d)
    if m:
        d = f"{m.group(3)}-{int(m.group(1)):02d}-{int(m.group(2)):02d}"
    d = d.removesuffix(" 00:00:00")
    return d if _valid_date(d) else None


_ACTIVITY = {"a": "open", "c": "closed", "f": "planned"}


def _official_status(row: dict) -> tuple[str | None, str | None]:
    """(status, effective ISO date) from the row: the report's activity code (A/C/F) or a legacy
    status column. (None, None) when the source says nothing (e.g. a saved .html list)."""
    code = str(row.get("activity_code", "")).strip().lower()
    if code in _ACTIVITY:
        status = _ACTIVITY[code]
        when = {"closed": row.get("date_closed"), "planned": row.get("date_opened")}.get(status)
        return status, _iso(when)
    s = _status_col(row)
    if s in ("closed", "inactive", "0"):
        return "closed", None
    return None, None


# ---------------------------------------------------------------------------
# Name normalization + matching (level-aware)
# ---------------------------------------------------------------------------

_GENERIC = frozenset({"school", "the", "of", "and", "at", "inc"})
_ALIASES = {"elem": "elementary", "el": "elementary", "es": "elementary", "ms": "middle",
            "hs": "high", "jr": "junior", "sr": "senior", "ctr": "center", "acad": "academy",
            "mt": "mount", "ft": "fort"}
_LEVELS = frozenset({"elementary", "middle", "high"})


def _tokens(name: str) -> frozenset[str]:
    """The name's word set: lower-case, apostrophes DELETED ("Hunter's" == FLDOE's "HUNTERS"),
    other punctuation spaced, abbreviations expanded, generic words dropped. Level words are KEPT."""
    n = re.sub(r"['’‘]", "", name.lower())
    n = re.sub(r"[^a-z0-9]+", " ", n)
    words, run = [], []
    for w in n.split() + [""]:          # join runs of initials: "N.E. Roberts" == FLDOE's "NE ROBERTS"
        if len(w) == 1 and w.isalpha():
            run.append(w)
            continue
        if run:
            words.append("".join(run))
            run = []
        if w:
            words.append(w)
    return frozenset(_ALIASES.get(t, t) for t in words if t not in _GENERIC)


def _levels(tokens: frozenset[str]) -> frozenset[str]:
    lv = tokens & _LEVELS
    if "junior" in tokens and "high" in tokens:          # "Junior High" is a middle school, "Jr/Sr High" is both
        lv = (lv if "senior" in tokens else lv - {"high"}) | {"middle"}
    return lv


_LEVEL_FIELD = {"ES": "elementary", "MS": "middle", "HS": "high"}


def _school_levels(school: dict) -> frozenset[str]:
    """A TOS school's levels: from its name when the name says, else from its `levels` field
    (ES/MS/HS; PK and combo say nothing). "Cornerstone Charter Academy" with levels [HS] is a high."""
    lv = _levels(_tokens(school.get("school_name", "")))
    if lv:
        return lv
    return frozenset(_LEVEL_FIELD[x] for x in (school.get("levels") or []) if x in _LEVEL_FIELD)


def _compatible(a: frozenset[str], b: frozenset[str], la: frozenset[str] | None = None) -> bool:
    """Two names can be the same school unless both carry levels and neither level set contains the
    other (a K-8 [elementary, middle] can be "X Elementary"; a Middle is never a High). `la`
    overrides the levels of `a` (e.g. from the school record)."""
    la = _levels(a) if la is None else la
    lb = _levels(b)
    return not (la and lb and not (la <= lb or lb <= la))


def _jaccard(a, b) -> float:
    sa = a if isinstance(a, (set, frozenset)) else set(str(a).split())
    sb = b if isinstance(b, (set, frozenset)) else set(str(b).split())
    if not sa or not sb:
        return 0.0
    return len(sa & sb) / len(sa | sb)


def _cand_tokens(cand: dict) -> frozenset[str]:
    if "_tok" not in cand:
        cand["_tok"] = _tokens(_school_col(cand))
    return cand["_tok"]


def _also_fits(t: frozenset[str], lv: frozenset[str], rows: list[dict]) -> list[dict]:
    """The open schools whose name is this one plus words, or this one minus words: "Edward W. Bok
    Academy" fits both BOK ACADEMY and EDWARD W BOK ACADEMY NORTH. More than one is a coin toss."""
    out = []
    for r in rows:
        c = _cand_tokens(r)
        if (t < c or (c < t and len(c - _LEVELS) >= 2)) and _compatible(t, c, lv) \
                and _official_status(r)[0] in (None, "open"):
            out.append(r)
    return out


# ---------------------------------------------------------------------------
# Schools the list lacks
# ---------------------------------------------------------------------------

# FLDOE, "Master School Identification (MSID) Application Guidelines", July 2026: Appendix B (grade codes),
# Appendix A (the other codes) and "Special Use School Numbers". 99 and 112 mean no grades.
MSID_GUIDE = "https://www.fldoe.org/core/fileparse.php/7574/urlt/0101172-msid.pdf"
_GRADES = {int(c): g.replace("+", ", ") for c, g in (x.split(" ", 1) for x in (
    "1 PK; 2 K; 3 K-1; 4 PK-2; 5 K-2; 6 K-3; 7 PK-3; 8 PK-5; 9 K+3-5; 10 K+3-6; 11 K-4; 12 PK-K; "
    "13 K+4-6; 14 PK-12; 15 K-5; 16 PK-4; 17 K+5-6; 18 K-6; 19 K+6; 20 K+1+6; 21 K+6-8; 22 K-7; "
    "23 K+7; 24 K+7-12; 25 K-8; 26 K-9; 27 PK-8; 28 K-12; 29 PK-9; 30 2; 31 1-2; 32 1-3; 33 1-4; "
    "34 1-5; 35 1-6; 36 PK+3-5; 37 PK+9-12; 38 PK-K+3-5; 39 PK-K+5-6; 40 1-7; 41 2-3; 42 2-4; "
    "43 3-5; 44 3-6; 45 3-7; 46 3-4; 47 K-11; 48 PK-K+4-6; 49 PK+4-5; 50 4; 51 4-5; 52 4-6; 53 4-8; "
    "54 6; 55 PK+6-12; 56 PK-6; 57 3-8; 58 5; 59 5-6; 60 5-7; 61 5-8; 62 7-11; 63 5-12; 64 7-9+12; "
    "65 6+9-12; 66 6-7; 67 6-8; 68 6-9; 69 6-12; 70 8-10; 71 2-6; 72 7; 73 7-8; 74 7-9; 75 7-12; "
    "76 6-10; 77 4-12; 78 7-10; 79 8-9; 80 8-12; 81 7-Adult; 82 9; 83 9-10; 84 9-11; 85 9-12; "
    "86 10-12; 87 11-12; 88 9-Adult; 90 Adult; 100 K-10; 101 1-8; 102 2-8; 103 6-11; 104 PK-1; "
    "105 1-12; 106 2-7; 107 4-9; 108 2-12; 109 PK-7; 110 6-Adult; 111 12; 113 3-10; 114 3-12; "
    "115 11-Adult; 116 5-11; 117 12-Adult; 118 3-Adult; 119 PK-2+9-12; 120 PK+6-8; 121 2-5; "
    "122 PK+9-Adult; 123 8-Adult; "
).strip("; ").split("; "))}
_SPECIAL_USE = frozenset("3450 3900 3950 9001 9045 9046 9900 9992 9993 9994 9995 9996 9997".split())      # and N998, N999
_MAGNET = {"A": "Academically talented", "B": "Criminal justice", "C": "Foreign language", "D": "International Baccalaureate",
           "E": "Medical", "F": "Performing arts", "G": "Science and math", "H": "Technology", "I": "Advanced Placement",
           "J": "Career academy"}
_CAPS = frozenset("UCP OCVS OCPS FLVS DJJ OTC RCMA SCPS SVIP ESE PK VPK TAPP REAL ACER PM STEM STEAM II III IV".split())
_SMALL = frozenset("an and at by for in of on or the to".split())      # not "a": it is an initial far more often


# The columns an entry for a new school is made from. Without them, nobody can say what is missing.
_NEEDS = ("grade_code", "physical_address", "physical_city", "charter_schl_stat", "schl_func_setting",
          "primary_serv_type", "magnet_status")


def _code(row: dict, key: str) -> str:
    v = str(row.get(key) or "").strip().upper()
    return "" if v == "N/A" else v


def _grade_code(row: dict) -> int | None:
    """8, also from Excel's "8.0"; None when it is not a number."""
    n = re.fullmatch(r"(\d+)(?:\.0+)?", _code(row, "grade_code"))
    return int(n.group(1)) if n else None


def _grades(row: dict) -> tuple[str, list[str]]:
    """('6-12', ['MS', 'HS']) from the grade code; ('', []) when it says nothing. A pre-K class in a high
    school ("PK, 9-12") does not make it an elementary school, so it is left out of the span."""
    text = _GRADES.get(_grade_code(row), "")
    if not text:
        return "", []
    main = text.split(", ", 1)[1] if text.startswith("PK, ") else text
    num = {"PK": -1, "K": 0, "Adult": 13}
    spans = [[num[x] if x in num else int(x) for x in part.split("-")] for part in main.split(", ")]
    lo, hi = spans[0][0], spans[-1][-1]
    levels = [lv for lv, ok in (("PK", hi < 0), ("ES", lo <= 4 and hi >= 0 or lo == hi == 5),
                                ("MS", lo <= 8 and (hi >= 7 or (hi == 6 and lo >= 5))), ("HS", lo <= 12 and hi >= 9)) if ok]
    return main, levels


# The values FLDOE's guide gives each code (record layout, items 34, 36, 44 and 51). Anything else is new to this tool.
_VALUES = {"charter_schl_stat": set("RCTBHZ"), "schl_func_setting": set("BDHJLMNPTVZ"), "primary_serv_type": set("RSBVAO"),
           "magnet_status": set("SPZ")}


def _teaches(row: dict) -> tuple[bool, str]:
    """(True, "") for an open ID where students are taught: it has grades and a street address, and is not a number
    FLDOE keeps for something other than a school (scholarships, home education, migrant students, contracted
    residential services, the teen-parent child care program, the district office). Its four virtual-school numbers
    do count. (False, "") when it plainly is not one; (False, why) when a person should know it was left out."""
    n, status = _msid_col(row)[2:], _official_status(row)[0]
    if status in ("closed", "planned") or n in _SPECIAL_USE or n.endswith(("998", "999")) or _grade_code(row) in (99, 112):
        return False, ""
    if status is None:
        return False, "the file does not say whether it is open"
    blank = [k for k in _NEEDS if k != "physical_city" and not _code(row, k)] + ["grade_code"] * (_grade_code(row) == 0)
    if blank:                                              # FLDOE's code 0 means "not yet assigned"
        return False, f"Florida has not filled in {', '.join(k.upper() for k in dict.fromkeys(blank))} yet"
    if not _grades(row)[0]:
        return False, f"grade code {_code(row, 'grade_code')} is not one this tool knows ({MSID_GUIDE}, Appendix B)"
    odd = [f"{k.upper()} {_code(row, k)}" for k, ok in _VALUES.items() if _code(row, k) not in ok]
    if odd:
        return False, f"{', '.join(odd)} is not a code this tool knows ({MSID_GUIDE})"
    return True, ""


def _title(name: str) -> str:
    """FLDOE's capitals as people write them: "APOPKA HIGH" -> "Apopka High School"."""
    def word(w: str) -> str:
        if w in _CAPS or re.fullmatch(r"K-?\d+|\d+-\d+|([A-Z]\.)+", w):
            return w
        if len(w) == 1:                                    # an initial: "Maynard A. Traviss"
            return w + "." * w.isalpha()
        if re.search(r"[-/()]", w):
            return "".join(x if len(x) == 1 else word(x) for x in re.split(r"([-/()])", w))
        if re.match(r"[OLD]'[A-Z]{2}", w):                 # O'Dell, L'Ouverture
            return w[:3] + w[3:].lower()
        w = w[:1] + w[1:].lower()
        return "Mc" + w[2:3].upper() + w[3:] if w.startswith("Mc") and len(w) > 4 else w
    name = re.sub(r"\bST(?:\.| )(?=[A-Z])", "ST. ", re.sub(r"(?<=\w)\(", " (", name.upper()))
    out = " ".join(word(w) for w in name.split())
    out = re.sub(r"^A\. ", "A ", out)
    out = re.sub(r"(?<=[\w.,)] )(" + "|".join(_SMALL) + r")\b", lambda m: m.group(0).lower(), out, flags=re.I)
    return out + " School" if re.search(r"\b(Elementary|Middle|High|Charter)$", out) else out


def _town(row: dict) -> str | None:
    t = _title(re.sub(r"^(SAINT|ST\.?) ", "ST. ", _code(row, "physical_city")))
    return {"Deland": "DeLand", "Debary": "DeBary", "Championsgate": "ChampionsGate"}.get(t, t) or None


_FROM_CODES = "FLDOE School Verification Report"       # an entry's `source` while its facts are FLDOE's codes


def _new_entry(row: dict, dist: str, district_name: str, as_of: str) -> dict:
    """A schools.json entry for a school the list lacks, from FLDOE's own codes."""
    grades, levels = _grades(row)
    charter = _code(row, "charter_schl_stat") in ("R", "C", "T", "B", "H")
    setting, service, magnet = (_code(row, k) for k in ("schl_func_setting", "primary_serv_type", "magnet_status"))
    kind = ("other" if service == "A" else "virtual" if setting == "V" else "charter" if charter else "career_technical" if "T" == setting or "V" == service
            else "exceptional" if service == "S" else "alternative" if service == "B" else "other" if service == "O"
            else "magnet" if magnet == "S" else "combination" if len(levels) > 1 else "traditional")
    entry = {"msid": _msid_col(row), "district_number": dist, "district_name": district_name,
             "school_name": _title(_school_col(row)), "type": kind, "levels": levels, "grades": grades, "status": "open",
             "charter": charter, "title_i": None, "locale": _town(row), "programs": [],
             "source": _FROM_CODES, "verified": as_of}
    if magnet in ("S", "P"):
        entry["programs"].append({
            "program_name": "School-wide magnet" if magnet == "S" else "Magnet program", "program_type": "magnet",
            "focus": _MAGNET.get(_code(row, "magnet_specialty")), "status": "active", "source": _FROM_CODES})
    if _tokens(entry["school_name"]) != _tokens(_school_col(row)):
        entry["official_name"] = _school_col(row)
    return entry


def _changed(school: dict, row: dict, gone: list[str]) -> list[str]:
    """What FLDOE's codes now say otherwise about a school whose type, grades, levels and charter flag came from them.
    A column that is `gone` from the whole file says nothing about one school."""
    now, code, out = _new_entry(row, "", "", ""), _code(row, "grade_code"), []
    known = {k: k not in gone and bool(_code(row, k)) and _code(row, k) in _VALUES.get(k, {_code(row, k)}) for k in _NEEDS}
    if "grade_code" not in gone and not now["grades"]:
        out.append("no grades" if _grade_code(row) in (99, 112) else f"grade code {code}, which this tool does not know"
                   if _grade_code(row) else "nothing about its grades")
    out += [f"{k.upper()} {_code(row, k)}, which this tool does not know" if _code(row, k) else f"nothing under {k.upper()}"
            for k in _VALUES if k not in gone and not known[k]]
    fields = (["grades", "levels"] if now["grades"] else []) + (["charter"] if known["charter_schl_stat"] else [])
    if now["grades"] and known["charter_schl_stat"] and known["schl_func_setting"] and known["primary_serv_type"] and known["magnet_status"]:
        fields.append("type")
    return out + [f"{k} {school.get(k)} -> {now[k]}" for k in fields if school.get(k) != now[k]]


# ---------------------------------------------------------------------------
# District folder detection
# ---------------------------------------------------------------------------

def _district_folder(district_number: str) -> Path | None:
    """Find the schools directory for a given district number."""
    aliases = DISTRICT_NAMES.get(district_number.zfill(2), [])
    for alias in aliases:
        p = SCHOOLS_DIR / alias / "schools.json"
        if p.exists():
            return p
    for p in SCHOOLS_DIR.rglob("schools.json"):
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
            if str(d.get("district_number", "")).zfill(2) == district_number.zfill(2):
                return p
        except Exception:
            pass
    return None


def _text(data: dict) -> str:
    return json.dumps(data, indent=2, ensure_ascii=False) + "\n"


def _write(path: Path, data: dict) -> None:
    path.write_text(_text(data), encoding="utf-8")


def _write_all(new: dict[Path, str]) -> None:
    """Every file or none: write all of them beside the old ones first, then swap them in. If anything
    fails, the ones already swapped go back to what they were."""
    parts, was = {p: p.with_name(p.name + ".new") for p in new}, {}
    try:
        for p, part in parts.items():
            part.write_text(new[p], encoding="utf-8")
        for p, part in parts.items():
            old = p.read_bytes()
            os.replace(part, p)
            was[p] = old
    except BaseException:
        for p, old in was.items():
            p.write_bytes(old)
        raise
    finally:
        for part in parts.values():
            part.unlink(missing_ok=True)


# ---------------------------------------------------------------------------
# --reconcile: ID-first check against the report
# ---------------------------------------------------------------------------

def _exact_rows(school: dict, rows: list[dict]) -> list[dict]:
    """Rows whose word set IS the school's. A tie between closed rows and one active row goes to
    the active one (a school renumbered after a move keeps its name). A level-less name borrows its
    record's single level ("Cornerstone Charter Academy" [HS] -> "... high") only when that finds an
    ACTIVE row, so "Altoona School" [ES] stays ALTOONA SCHOOL, not the Altoona Elementary closed in 1993."""
    t = _tokens(school.get("school_name", ""))
    lv = _school_levels(school)

    def hits_for(k: frozenset[str]) -> list[dict]:
        hits = [r for r in rows if _cand_tokens(r) == k and _compatible(k, _cand_tokens(r), lv)]
        if len(hits) > 1:
            active = [r for r in hits if _official_status(r)[0] in (None, "open")]
            hits = active if len(active) == 1 else hits
        return hits

    if not _levels(t) and len(lv) == 1:
        aug = [r for r in hits_for(t | lv) if _official_status(r)[0] == "open"]
        if aug:
            return aug
    return hits_for(t)


def _contains(a: frozenset[str], b: frozenset[str]) -> bool:
    """One name is the other plus extra words ("Gray Middle" / "Cecil E. Gray Middle School"),
    sharing at least one word that is not a level."""
    small, big = (a, b) if len(a) <= len(b) else (b, a)
    return small < big and len(small) >= 2 and bool(small - _LEVELS)


def _near_row(school: dict, free: list[dict], threshold: float) -> tuple[dict | None, str | None]:
    """Best non-exact candidate among `free`: Jaccard >= threshold with a clear winner, else a
    single containment match. Level-compatible only. A name that fits several open rows ("Lake Virtual
    School": a franchise, two instruction programs, course offerings) is a coin toss, so no match."""
    t = _tokens(school.get("school_name", ""))
    lv = _school_levels(school)
    comp = [r for r in free if _compatible(t, _cand_tokens(r), lv)]
    if len(_also_fits(t, lv, free)) > 1:
        return None, None
    scored = sorted(((_jaccard(t, _cand_tokens(r)), r) for r in comp), key=lambda x: -x[0])
    if scored and scored[0][0] >= threshold and (len(scored) == 1 or scored[1][0] < scored[0][0]):
        return scored[0][1], "near"
    cont = [r for r in comp if _contains(t, _cand_tokens(r))]
    if len(cont) == 1:
        return cont[0], "contains"
    return None, None


def reconcile(schools_path: Path, msid_rows: list[dict], as_of: str,
              threshold: float = 0.65, confirm: bool = False, max_changed: float = 0.10,
              add_missing: bool = False) -> dict:
    """Check every school in one schools.json against the report. See the module docstring.

    Settled entries are left alone:
      * A school whose ID was VERIFIED on an earlier run keeps that ID whatever the report now
        says. Florida renames schools every year and the report shows current names only, so a
        mismatch means "look at this", not "wrong ID": the school is listed for review and nothing
        about it is changed. It is re-confirmed only when Florida still uses the name it was
        verified under (`official_name`, kept whenever that differs from ours, else `school_name`)
        or the name we use now.
      * An entry a person marked as having no single ID (a DDXXXX placeholder with an `id_note`)
        is never matched again.

    Everything else:
    Pass 1: exact name matches (confirm the current MSID, or correct to the exact one). Exact
    goes first, so list order can never let a near-match take an exact match's MSID.
    Pass 2: the current MSID still names this school closely enough: confirmed.
    Pass 3: a near-match by name among unclaimed MSIDs (sibling campuses go to review).
    Pass 4: what is left is kept for review (same MSID, overlapping name: probably renamed) or
    reset to the DDXXXX placeholder, with the closest official name reported.
    A name that also fits another open school is never settled by passes 2 and 3.

    The brake: nothing is written, even with confirm, when the source carries no open/closed
    information (a names-only list can only preview) or lacks it for over 10% of the schools, when it is older than the district's last
    check, when two entries would carry one MSID, or when more than `max_changed` of the district's
    schools would change or could not be re-confirmed. That is what a damaged, cut-off or
    reformatted file looks like."""
    data = json.loads(schools_path.read_text(encoding="utf-8"))
    dist = str(data.get("district_number", "")).zfill(2)
    rows = [r for r in msid_rows if _district_col(r) == dist and _school_col(r)]
    if not rows:
        return {"district": dist, "error": f"no named rows for district {dist} in the MSID source"}
    has_status = sum(1 for r in rows if _official_status(r)[0]) >= 0.9 * len(rows)      # Florida gives every row one
    by_id: dict[str, dict] = {}
    for r in rows:
        by_id.setdefault(_msid_col(r), r)
    schools = data.get("schools", [])
    placeholder = f"{dist}XXXX"
    out = {k: [] for k in ("confirmed", "corrected", "status_changed", "review", "unresolved", "facts")}

    def is_id(m) -> bool:
        return bool(re.fullmatch(r"\d{6}", m or ""))

    listed = {s.get("msid") for s in schools}
    gone = [k for k in _NEEDS if not any(_code(r, k) for r in rows)]          # columns this file does not have, or has empty
    noted = {i for i, s in enumerate(schools) if not is_id(s.get("msid")) and s.get("id_note")}
    protected = [i for i, s in enumerate(schools) if s.get("verified") and is_id(s.get("msid"))]
    kept = {schools[i]["msid"]: i for i in protected}
    last_check = max((schools[i]["verified"] for i in protected), default="")
    claimed: dict[str, dict] = {}
    done: set[int] = set(noted)
    held: list[int] = []
    removed: dict[int, str] = {}

    def stamp(s: dict, r: dict) -> None:
        status, when = _official_status(r)
        if status == "closed" and s.get("status") == "consolidated":
            status, when = "consolidated", s.get("status_effective") or when    # a person's finer label stays
        if status and s.get("status") != status:
            out["status_changed"].append({"msid": s["msid"], "school": s["school_name"],
                                          "from": s.get("status"), "to": status, "effective": when})
            s["status"] = status
            if not when and s.get("status_effective"):
                s["status_effective"] = None          # the old date belonged to the old status
        elif status and when and s.get("status_effective") not in (None, "", when):
            out["status_changed"].append({"msid": s["msid"], "school": s["school_name"], "to": status,
                                          "from": f"{status} {s['status_effective']}", "effective": when})
        if status and when:
            s["status_effective"] = when
        s["verified"] = as_of
        if s.get("source") == _FROM_CODES and status == "open":
            new = _changed(s, r, gone)                     # facts that came from FLDOE's codes: say when those change
            if new:
                out["facts"].append({"msid": s["msid"], "school": s["school_name"], "changes": new})
        if _tokens(_school_col(r)) != _tokens(s["school_name"]):
            s["official_name"] = _school_col(r)       # verified under this name: a later rename will show
        else:
            s.pop("official_name", None)

    def assign(i: int, r: dict, how: str) -> None:
        s, mid = schools[i], _msid_col(r)
        if s.get("msid") == mid:
            out["confirmed"].append(mid)
        else:
            out["corrected"].append({"school": s["school_name"], "from": s.get("msid"), "to": mid,
                                     "official": _school_col(r), "how": how})
            s["msid"] = mid
        claimed[mid] = s
        done.add(i)
        stamp(s, r)

    def review(i: int, why: str, official: str | None = None) -> None:
        """List a school for a person. Its MSID stays, and nothing else about it changes."""
        s, r = schools[i], cur_row[i]
        out["review"].append({"msid": s.get("msid"), "school": s["school_name"], "why": why,
                              "official": official or (_school_col(r) if r is not None else None),
                              "official_status": _official_status(r)[0] if r is not None else None})
        if is_id(s.get("msid")):
            claimed[s["msid"]] = s
        done.add(i)

    def free(i: int, mid: str) -> bool:
        """Nobody has this MSID yet, and it is not another school's verified MSID."""
        return mid not in claimed and kept.get(mid, i) == i

    cur_row = {i: by_id.get(s.get("msid", "")) if is_id(s.get("msid")) else None
               for i, s in enumerate(schools)}
    exact = {i: _exact_rows(s, rows) for i, s in enumerate(schools) if i not in noted}

    for i in protected:                                               # verified on an earlier run
        s, r = schools[i], cur_row[i]
        ours, now = _tokens(s["school_name"]), _cand_tokens(r) if r is not None else frozenset()
        # The same name on another ID: ours ("Evans High"), or else Florida's for this ID ("MAYNARD EVANS HIGH").
        # Not one that has an entry here already: Seminole's virtual IDs share a name, and none replaces another.
        theirs = now or _tokens(s.get("official_name") or "")
        ex = [x for x in exact[i] if _msid_col(x) not in listed] or [
            x for x in rows if theirs and _cand_tokens(x) == theirs and _msid_col(x) not in listed
            and _official_status(x)[0] == "open"]
        twin = _msid_col(ex[0]) if len(ex) == 1 else None
        if r is None:
            why = "this ID is not in the file" + (f"; this exact name is now on {twin}" if twin else "")
        elif twin and _official_status(r)[0] == "closed" and _official_status(ex[0])[0] == "open":
            why = f"Florida closed this ID and lists the same name, open, as {twin}: probably a new number"
        elif now == ours or (now == _tokens(s.get("official_name") or "") and ((now & ours) - _LEVELS or s.get("id_evidence"))):
            assign(i, r, "verified")
            continue
        else:
            why = ("our name for this ID and Florida's share no word. If they are one school, say in `id_evidence` how you know"
                   if now == _tokens(s.get("official_name") or "") else "Florida's name for this ID has changed" if s.get("official_name") else
                   "our name for this ID and Florida's differ: Florida changed it, or ours was edited (then put Florida's "
                   "in `official_name`)") + (f"; this exact name is now on {twin}" if twin else "")
        review(i, why)
        held.append(i)

    wanted: dict[str, int] = {}
    for ex in exact.values():
        if len(ex) == 1:
            wanted[_msid_col(ex[0])] = wanted.get(_msid_col(ex[0]), 0) + 1
    for i in sorted(exact):                                           # Pass 1
        ex = exact[i]
        if i not in done and len(ex) == 1 and wanted[_msid_col(ex[0])] == 1 and free(i, _msid_col(ex[0])):
            assign(i, ex[0], "exact")

    for i, s in enumerate(schools):                                   # Pass 2
        r, cur = cur_row[i], s.get("msid", "")
        if i in done or r is None or not free(i, cur):
            continue
        t, lv = _tokens(s["school_name"]), _school_levels(s)
        if _compatible(t, _cand_tokens(r), lv) and _jaccard(t, _cand_tokens(r)) >= threshold:
            others = [x for x in _also_fits(t, lv, rows) if x is not r and _msid_col(x) not in claimed]
            if others:
                review(i, "the name also fits another open school",
                       " | ".join(f"{_msid_col(c)} {_school_col(c)}" for c in [r, *others]))
            else:
                assign(i, r, "same-id")

    free_rows = [r for r in rows if _msid_col(r) not in claimed]      # Pass 3
    wants: dict[str, list[tuple[int, dict, str]]] = {}
    for i, s in enumerate(schools):
        if i in done:
            continue
        hit, how = _near_row(s, free_rows, threshold)
        if hit is None:
            continue
        family = [hit] + [x for x in rows if x is not hit and _cand_tokens(hit) < _cand_tokens(x)]
        if len(family) > 1:
            if is_id(s.get("msid")) and not (free(i, s["msid"]) and s["msid"] in {_msid_col(x) for x in family}):
                removed[i], s["msid"] = s["msid"], placeholder
            review(i, "several campuses share this name", " | ".join(f"{_msid_col(c)} {_school_col(c)}" for c in family))
            continue
        wants.setdefault(_msid_col(hit), []).append((i, hit, how))
    for mid, claims in wants.items():
        if len(claims) == 1 and mid not in claimed:                   # never give one MSID twice
            i, hit, how = claims[0]
            assign(i, hit, how)

    for i, s in enumerate(schools):                                   # Pass 4
        if i in done:
            continue
        r, cur = cur_row[i], s.get("msid", "")
        t, lv = _tokens(s["school_name"]), _school_levels(s)
        if r is not None and free(i, cur) and _compatible(t, _cand_tokens(r), lv) \
                and _jaccard(t, _cand_tokens(r)) >= 0.3:
            review(i, "same ID, overlapping name: probably renamed")
            continue
        near = sorted(((_jaccard(t, _cand_tokens(x)), x) for x in rows
                       if _compatible(t, _cand_tokens(x), lv)), key=lambda z: -z[0])
        if is_id(cur):
            removed[i], s["msid"] = cur, placeholder
        owner = claimed.get(cur) or (schools[kept[cur]] if cur in kept else None)
        out["unresolved"].append({
            "school": s["school_name"], "msid": cur,
            "that_id_is": (f"{owner['school_name']}, listed here already" if owner else
                           _school_col(r) if r is not None else "not in the file"),
            "closest": (f"{_msid_col(near[0][1])} {_school_col(near[0][1])} "
                        f"[{_official_status(near[0][1])[0]}] {near[0][0]:.2f}") if near else None})

    # Open schools the list lacks. A file that lacks the codes, or in which most of the schools we have would not
    # count either (a damaged or reformatted column), cannot say: None.
    total, used = len(schools), {s.get("msid") for s in schools}
    ours = [_teaches(r)[0] for m, r in by_id.items() if m in used and _official_status(r)[0] == "open"]
    cannot = (f"the file has nothing under {', '.join(k.upper() for k in gone)}" if gone else
              "by its codes, most of the open schools we have would not count either" if sum(ours) < len(ours) / 2 else "")
    missing, unjudged, fresh = None if cannot else [], [], {}
    aside_all = data.get("not_schools", {})
    bad_aside = not isinstance(aside_all, dict) or any(
        not re.fullmatch(dist + r"\d{4}", str(k)) or not isinstance(v, str) or not v.strip() for k, v in aside_all.items())
    aside_all = {} if bad_aside else aside_all
    names: dict[frozenset[str], dict] = {}
    for key in ("school_name", "official_name", "school_display_name", "former_names", "part_of"):
        for s in schools:
            for n in (s.get(key) or []) if key == "former_names" else [s.get(key) or ""]:
                for form in {n, re.sub(r"\s*\([^()]*\)$", "", n)} - {""}:      # "Lake Virtual School (LVS)" is both
                    names.setdefault(_tokens(form), s)
    for mid, r in sorted(by_id.items()) if missing is not None else ():
        counts, why = _teaches(r)
        if mid in used or not counts:
            if why and mid not in used:
                # A person set it aside while Florida had not filled the row in. A code the tool does not know is another matter.
                aside, since = why.startswith("Florida has not filled in") and aside_all.get(mid), _iso(r.get("date_opened"))
                unjudged.append({"msid": mid, "school": _school_col(r), "aside": bool(aside), "why": why
                                 + (f" (open since {since})" if since else "") + (f". Set aside here: {aside}" if aside else
                                    ". Its line in `not_schools` does not cover a code the tool does not know" if mid in aside_all else "")})
            continue
        entry = _new_entry(r, dist, (schools[0] if schools else data).get("district_name") or data.get("district_name", ""), as_of)
        twin, ended = names.get(_cand_tokens(r)), _iso(r.get("date_closed"))
        ask = (f"{twin.get('msid')} {twin['school_name']} has this name too. Find out which one it is before adding it" if twin else
               f"Florida calls it open but gives a closing date, {ended}. Find out before adding it" if ended and ended <= as_of else "")
        same = fresh.get(_cand_tokens(r))
        missing.append({"msid": mid, "school": entry["school_name"], "grades": entry["grades"], "town": entry["locale"],
                        "added": add_missing and not ask, "ask": ask or same and f"same name as {same}. Give each a name of its own, or a `part_of`"})
        fresh.setdefault(_cand_tokens(r), mid)
        if missing[-1]["added"]:
            schools.append(entry)

    # A person's set-aside is taken out, and said, only when it is plainly over: the ID has an entry, is closed, or counts as
    # a school now. Anything else is left alone: a typing mistake and an ID Florida dropped look the same.
    have, counts_now = {s.get("msid") for s in schools}, {x["msid"] for x in missing or ()}
    stale, strays = {}, []
    for i, said in aside_all.items() if missing is not None else ():
        why = ("it has an entry now" if i in have else "Florida closed it" if i in by_id and _official_status(by_id[i])[0] == "closed" else
               "Florida has filled its row in, so it counts as a school now" if i in counts_now else "")
        if why:
            stale[i] = f"{why} (the line said: {said})"
        elif i not in by_id:
            strays.append(i)
    for i in stale:
        del data["not_schools"][i]
    if not bad_aside and "not_schools" in data and not data["not_schools"]:
        del data["not_schools"]

    holders: dict[str, list[str]] = {}
    for s in schools:
        if is_id(s.get("msid")):
            holders.setdefault(s["msid"], []).append(s["school_name"])
    twice = {m: names for m, names in holders.items() if len(names) > 1}
    touched = len(out["corrected"]) + len(removed) + len(out["status_changed"]) + len(held)
    summary = {
        "district": dist, "file": str(schools_path), "total": total,
        "added": sum(x["added"] for x in missing or ()), "missing": None if missing is None else sum(not x["added"] for x in missing),
        **{k: len(v) for k, v in out.items()}, "noted": len(noted), "removed": len(removed),
        "touched": touched, "cannot": cannot, "details": {**out, "missing": missing or [], "unjudged": unjudged, "stale": stale, "strays": strays, "removed": {schools[i]["school_name"]: m for i, m in removed.items()}},
    }
    if bad_aside:
        summary["blocked"] = ('`not_schools` in this file must look like {"' + dist + '0011": "why it is not a school yet, and when you looked"}: '
                              "a six-digit state ID of this district and the reason as text.")
    elif not has_status:
        summary["blocked"] = ("this file does not say whether schools are open or closed (no such column, or mostly "
                              "empty), so it can only preview. Use FLDOE's School Verification Report (--fetch).")
    elif as_of < last_check:
        summary["blocked"] = (f"this file is from {as_of}, older than the district's last check ({last_check}). "
                              "Download a fresh one (--fetch).")
    elif twice:
        summary["blocked"] = "two entries would carry the same ID: " + "; ".join(
            f"{m} ({' and '.join(names)})" for m, names in twice.items())
    elif touched > max_changed * total:
        summary["blocked"] = (f"{touched} of {total} schools would change or could not be re-confirmed "
                              f"(limit {max_changed:.0%}). Check the file; if it is right, re-run with a "
                              f"higher --max-changed.")
    if "blocked" not in summary:
        left, unsure = summary["missing"], sum(not x["aside"] for x in unjudged)
        # A check that could not tell is not a complete one: "complete" goes with the date in msid_provenance.
        data["completeness"] = "partial" if left or unsure or cannot else "complete"
        auth = data.get("authority")
        if isinstance(auth, dict):
            # The state, not this run's changes: a second run on the same file must not alter a byte.
            auth["msid_provenance"] = (
                f"Checked {as_of} against the FLDOE MSID School Verification Report "
                f"({EDS_HOME} → Downloads) by tools/msid_lookup.py --reconcile: "
                f"{summary['confirmed'] + summary['corrected'] + summary['added']} MSIDs verified, "
                f"{summary['review']} listed for review."
                + (f" Which open schools are missing could not be checked: {cannot}." if missing is None else f" {left} open schools are not in this list yet." if left else
                   f" {unsure} open IDs could not be judged (Florida left something blank, or a code is new)." if unsure else
                   " Every open school Florida lists under this district's number is in this list (HARVESTING.md says what counts)."))
        summary["new_text"] = _text(data)              # what would be written; main() writes all districts at once
        if confirm:
            _write_all({schools_path: summary["new_text"]})
            summary["written"] = True
    return summary


# ---------------------------------------------------------------------------
# --self-test (offline)
# ---------------------------------------------------------------------------

_TSV_HEADER = ("DISTRICT\tDISTRICT_NAME\tSCHOOL\tSCHOOL_NAME_LONG\tACTIVITY_CODE\tDATE_OPENED\t"
               "DATE_CLOSED\tPRINCIPAL_LAST\n")
_TSV_ROWS = [  # (school no., name, activity, opened, closed); principals are fake placeholders
    ("551", "CONWAY ELEMENTARY", "A", "", ""),
    ("1391", "CONWAY MIDDLE", "A", "", ""),
    ("1531", "OCOEE ELEMENTARY", "A", "", ""),
    ("342", "OCOEE MIDDLE", "A", "", ""),
    ("252", "OCOEE HIGH", "A", "", ""),
    ("1041", "MEADOW WOODS ELEMENTARY", "C", "", "06/30/2026"),
    ("1381", "MEADOW WOODS MIDDLE", "A", "", ""),
    ("1331", "ORANGE CENTER STEAM ACADEMY", "A", "", ""),
    ("206", "ORANGE COUNTY PREPARATORY ACADEMY CHARTER", "C", "", "06/30/2024"),
    ("1321", "WILLIAM S MAXEY ELEMENTARY", "A", "", ""),
    ("295", "LUMINARY MIDDLE", "A", "07/01/2023", ""),
    ("9001", "TWIN PARK ELEMENTARY", "A", "", ""),
    ("6543", "PINE COVE CLASSICAL ACADEMY", "A", "", ""),
    ("6529", "PINE COVE CLASSICAL ACADEMY AT LOCKMAR", "A", "", ""),
    ("146", "CORNERSTONE CHARTER ACADEMY HIGH", "A", "", ""),
    ("7001", "POLK VIRTUAL INSTRUCTION PROGRAM", "A", "", ""),
    ("7006", "POLK VIRTUAL INSTRUCTION (COURSE OFFERINGS)", "A", "", ""),
    ("7004", "POLK VIRTUAL FRANCHISE", "A", "", ""),
    ("172", "INNOVATION MONTESSORI OCOEE", "A", "", ""),
    ("1851", "DR. NE ROBERTS ELEMENTARY SCHOOL", "A", "", ""),
    ("411", "MT. DORA MIDDLE SCHOOL", "A", "", ""),
    ("1990", "RELOCATED ELEMENTARY", "C", "", "06/30/2019"),
    ("1999", "RELOCATED ELEMENTARY", "A", "08/10/2019", ""),
    ("9028", "ALTOONA SCHOOL", "A", "", ""),
    ("21", "ALTOONA ELEMENTARY SCHOOL", "C", "", "06/30/1993"),
    ("33", "HARBOR SCHOOL FOR THE ARTS", "C", "", "06/30/2007"),
    ("1601", "BOK ACADEMY", "A", "", ""),
    ("1621", "EDWARD W BOK ACADEMY NORTH", "A", "", ""),
]


def self_test() -> int:
    import http.server
    import shutil
    import tempfile
    import threading

    fails = 0

    def ck(name: str, ok: bool) -> None:
        nonlocal fails
        print(("PASS " if ok else "FAIL ") + name)
        fails += 0 if ok else 1

    tmp = Path(tempfile.mkdtemp(prefix="msid-"))
    try:
        tsv = tmp / "AlternativeName.xls"                   # TSV behind an .xls suffix, like FLDOE's
        tsv.write_text(_TSV_HEADER + "".join(f"48 \tORANGE \t{n} \t{nm} \t{a} \t{o} \t{c} \tDOE \n"
                                             for n, nm, a, o, c in _TSV_ROWS), encoding="utf-8")
        rows = load_msid_csv(tsv)
        ck("report: TSV sniffed despite the .xls suffix", len(rows) == len(_TSV_ROWS))
        ck("report: name from SCHOOL_NAME_LONG, number from SCHOOL",
           _school_col(rows[1]) == "CONWAY MIDDLE" and _msid_col(rows[1]) == "481391")
        ck("report: activity C + DATE_CLOSED -> ('closed', ISO date)",
           _official_status(rows[5]) == ("closed", "2026-06-30"))
        ck("report: activity A -> open", _official_status(rows[0]) == ("open", None))

        html = tmp / "saved.html"
        html.write_text('<a href="Schooldisplay.cfm?DIST=48&amp;SCHL=1401">ALOMA ELEMENTARY</a>',
                        encoding="utf-8")
        hr = load_msid_csv(html)
        ck("saved .html list still parses (doctor_env's smoke test)",
           len(hr) == 1 and _msid_col(hr[0]) == "481401" and _school_col(hr[0]) == "ALOMA ELEMENTARY")

        ck("level guard: Conway Middle never matches Conway Elementary, even at threshold 0",
           _near_row({"school_name": "Conway Middle School"}, [rows[0]], 0.0) == (None, None))
        ck("exact match ignores 'School', case and apostrophes",
           len(_exact_rows({"school_name": "Hunter's Creek Middle School"},
                           [{"school_name": "HUNTERS CREEK MIDDLE", "district": "48", "school": "381"}])) == 1)
        ck("junior high counts as middle, and Jr./Sr. High as both",
           _levels(_tokens("Lake Junior High")) == frozenset({"middle"})
           and _levels(_tokens("Lake Jr./Sr. High")) == frozenset({"middle", "high"}))
        ck("dates: FLDOE's 06/30/2026 and an Excel cell's 2026-06-30 00:00:00",
           _iso("06/30/2026") == _iso("2026-06-30 00:00:00") == "2026-06-30" and _iso("soon") is None)
        ck("dates: one that does not exist (30/06/2026, day first) is dropped, never stored",
           _iso("30/06/2026") is None and _iso("2026-30-06") is None)
        ck("--as-of: a date that does not exist is refused", _valid_date("2026-12-31") and not _valid_date("2026-13-45"))

        sj = tmp / "schools.json"
        schools = [
            {"msid": "480551", "school_name": "Conway Elementary School", "status": "open"},
            {"msid": "480551", "school_name": "Conway Middle School", "status": "open"},
            {"msid": "481531", "school_name": "Ocoee Elementary School", "status": "open"},
            {"msid": "481531", "school_name": "Ocoee Middle School", "status": "open"},
            {"msid": "481531", "school_name": "Ocoee High School", "status": "open"},
            {"msid": "481041", "school_name": "Meadow Woods Elementary School", "status": "open"},
            {"msid": "481041", "school_name": "Meadow Woods Middle School", "status": "open"},
            {"msid": "481331", "school_name": "Orange Center Elementary School", "status": "open"},
            {"msid": "480206", "school_name": "Orange County Virtual School (OCVS)", "status": "open"},
            {"msid": "48XXXX", "school_name": "Maxey Elementary School", "status": "open"},
            {"msid": "48XXXX", "school_name": "Twin Park Elementary School", "status": "open"},
            {"msid": "48XXXX", "school_name": "Twin Park Elementary School", "status": "open"},
            {"msid": "48XXXX", "school_name": "Pine Cove Classical Academy - Palm Bay", "status": "open"},
            {"msid": "48XXXX", "school_name": "Cornerstone Charter Academy", "status": "open",
             "levels": ["HS"]},
            {"msid": "48XXXX", "school_name": "Cove K-8", "status": "open", "levels": ["ES", "MS"]},
            {"msid": "48XXXX", "school_name": "Polk Virtual School", "status": "open"},
            {"msid": "480172", "school_name": "Innovation Montessori Ocoee High School", "status": "open"},
            {"msid": "480172", "school_name": "Innovation Montessori Ocoee", "status": "open"},
            {"msid": "48XXXX", "school_name": "Dr. N.E. Roberts Elementary School", "status": "open"},
            {"msid": "48XXXX", "school_name": "Mount Dora Middle School", "status": "open"},
            {"msid": "481990", "school_name": "Relocated Elementary School", "status": "open"},
            {"msid": "489028", "school_name": "Altoona School", "status": "open", "levels": ["ES"]},
            {"msid": "480033", "school_name": "Harbor School for the Arts", "status": "consolidated",
             "status_effective": "2007-06-30"},
            {"msid": "48XXXX", "school_name": "Luminary Middle School", "status": "open",
             "id_note": "Reviewed: several official IDs."},
            {"msid": "481621", "school_name": "Edward W. Bok Academy", "status": "open"},
        ]
        _write(sj, {"district_name": "Orange", "district_number": "48",
                    "authority": {"school_list": EDS_HOME}, "schools": schools})
        before = sj.read_text(encoding="utf-8")
        dry = reconcile(sj, rows, "2026-12-21")
        ck("reconcile dry-run writes nothing", sj.read_text(encoding="utf-8") == before
           and "written" not in dry)
        res = reconcile(sj, rows, "2026-12-21", confirm=True, max_changed=1.0)    # a reviewed bulk fix
        got = {s["school_name"]: s for s in json.loads(sj.read_text(encoding="utf-8"))["schools"]}
        ck("confirmed: the school that really owns the ID keeps it",
           got["Conway Elementary School"]["msid"] == "480551"
           and got["Ocoee Elementary School"]["msid"] == "481531")
        ck("corrected: other levels get their own IDs",
           got["Conway Middle School"]["msid"] == "481391" and got["Ocoee Middle School"]["msid"] == "480342"
           and got["Ocoee High School"]["msid"] == "480252"
           and got["Meadow Woods Middle School"]["msid"] == "481381")
        ck("status: a closed school is marked closed, with the date",
           got["Meadow Woods Elementary School"]["status"] == "closed"
           and got["Meadow Woods Elementary School"]["status_effective"] == "2026-06-30")
        ck("status: a school a person marked consolidated is not flattened to closed",
           got["Harbor School for the Arts"]["status"] == "consolidated"
           and got["Harbor School for the Arts"]["status_effective"] == "2007-06-30"
           and got["Harbor School for the Arts"]["verified"] == "2026-12-21")
        ck("review: same ID, overlapping name (a rename) keeps its ID and is flagged",
           got["Orange Center Elementary School"]["msid"] == "481331"
           and any(x["msid"] == "481331" for x in res["details"]["review"]))
        ck("unresolved: an ID that names another school is reset to the placeholder",
           got["Orange County Virtual School (OCVS)"]["msid"] == "48XXXX"
           and any(x["msid"] == "480206" for x in res["details"]["unresolved"]))
        ck("contains: 'Maxey Elementary' -> the one 'William S Maxey Elementary'",
           got["Maxey Elementary School"]["msid"] == "481321")
        ck("ambiguous is never a guess: 'Polk Virtual School' fits three open rows, so it stays unresolved "
           "even though the franchise scores 0.67",
           got["Polk Virtual School"]["msid"] == "48XXXX")
        ck("order-proof: a near-match listed first can't take the exact school's MSID",
           got["Innovation Montessori Ocoee"]["msid"] == "480172"
           and got["Innovation Montessori Ocoee High School"]["msid"] == "48XXXX")
        ck("initials + 'Mt.': 'Dr. N.E. Roberts' and 'Mount Dora Middle' match exactly",
           got["Dr. N.E. Roberts Elementary School"]["msid"] == "481851"
           and got["Mount Dora Middle School"]["msid"] == "480411")
        ck("twin: a closed old MSID moves to the active row with the same name",
           got["Relocated Elementary School"]["msid"] == "481999"
           and got["Relocated Elementary School"]["status"] == "open")
        ck("record level never drags a school onto a closed row: 'Altoona School' [ES] stays ALTOONA SCHOOL",
           got["Altoona School"]["msid"] == "489028" and got["Altoona School"]["status"] == "open")
        ck("a name that also fits another open school is listed for review, keeps its ID and is not verified",
           got["Edward W. Bok Academy"]["msid"] == "481621" and "verified" not in got["Edward W. Bok Academy"]
           and any("481601 BOK ACADEMY" in (x["official"] or "") for x in res["details"]["review"]))
        ck("unresolved entries name the closest official school, and what a removed ID belongs to",
           any(x["school"].startswith("Polk Virtual") and "7004 POLK VIRTUAL FRANCHISE" in x["closest"]
               for x in res["details"]["unresolved"])
           and any(x["that_id_is"] == "ORANGE COUNTY PREPARATORY ACADEMY CHARTER" for x in res["details"]["unresolved"])
           and res["details"]["removed"]["Orange County Virtual School (OCVS)"] == "480206")
        ck("never twice: two schools wanting one ID both stay unresolved",
           sum(1 for s in json.loads(sj.read_text(encoding="utf-8"))["schools"]
               if s["msid"] == "489001") == 0)
        ck("sibling campuses: a near-match to 'X' when 'X at Lockmar' exists goes to review",
           got["Pine Cove Classical Academy - Palm Bay"]["msid"] == "48XXXX"
           and any(x["school"] == "Pine Cove Classical Academy - Palm Bay" for x in res["details"]["review"]))
        ck("record levels: a level-less name with levels [HS] matches the HIGH row",
           got["Cornerstone Charter Academy"]["msid"] == "480146")
        ck("record levels: a K-8 never matches a HIGH row",
           not _compatible(_tokens("Cove K-8"), _tokens("COVE HIGH"),
                           _school_levels({"school_name": "Cove K-8", "levels": ["ES", "MS"]})))
        real = [s["msid"] for s in got.values() if s["msid"] != "48XXXX"]
        ck("no MSID appears twice after reconcile", len(real) == len(set(real)))
        ck("verified stamped on confirmed/corrected schools only",
           got["Conway Middle School"].get("verified") == "2026-12-21"
           and "verified" not in got["Orange County Virtual School (OCVS)"])
        ck("provenance line written", "Checked 2026-12-21" in
           json.loads(sj.read_text(encoding="utf-8"))["authority"]["msid_provenance"])
        once = sj.read_text(encoding="utf-8")
        reconcile(sj, rows, "2026-12-21", confirm=True, max_changed=1.0)
        ck("same file, same day: a second run does not change a byte", sj.read_text(encoding="utf-8") == once)

        ck("settled: a placeholder with an id_note is never matched, even when an exact row exists",
           got["Luminary Middle School"]["msid"] == "48XXXX" and res["noted"] == 1)
        ck("official_name: Florida's name is kept when it differs from ours, and only then",
           got["Maxey Elementary School"].get("official_name") == "WILLIAM S MAXEY ELEMENTARY"
           and "official_name" not in got["Conway Elementary School"])

        # --- safe to re-run: the data above is now verified; feed it files that would hurt it ------
        def variant(rename=None, drop=()) -> list[dict]:
            new = []
            for r0 in rows:
                r1 = {k: v for k, v in r0.items() if k != "_tok" and k not in drop}
                r1["school_name_long"] = (rename or {}).get(r1["school_name_long"], r1["school_name_long"])
                new.append(r1)
            return new

        def saved() -> dict:
            return {s["school_name"]: s for s in json.loads(sj.read_text(encoding="utf-8"))["schools"]}

        doc = json.loads(sj.read_text(encoding="utf-8"))
        doc["schools"].append({"msid": "48XXXX", "school_name": "Alvarez Academy of the Arts", "status": "open"})
        _write(sj, doc)
        res2 = reconcile(sj, variant({"CONWAY MIDDLE": "ALVAREZ ACADEMY OF THE ARTS"}), "2027-01-15", confirm=True)
        got2 = saved()
        ck("renamed by Florida: a verified ID is kept and listed for review, never cleared",
           got2["Conway Middle School"]["msid"] == "481391" and "written" in res2
           and any(x["msid"] == "481391" and "name" in x["why"] for x in res2["details"]["review"]))
        ck("...and its verified date is not refreshed, so the list shows it was not re-confirmed",
           got2["Conway Middle School"]["verified"] == "2026-12-21"
           and got2["Conway Elementary School"]["verified"] == "2027-01-15")
        ck("an unverified school can never take a verified school's ID",
           got2["Alvarez Academy of the Arts"]["msid"] == "48XXXX")
        ck("an everyday name is not a rename: 'Maxey Elementary' is re-confirmed, not listed for review",
           got2["Maxey Elementary School"]["verified"] == "2027-01-15"
           and not any(x["school"] == "Maxey Elementary School" for x in res2["details"]["review"]))
        res2b = reconcile(sj, variant({"WILLIAM S MAXEY ELEMENTARY": "MAXEY ACADEMY OF INNOVATION"}),
                          "2027-02-01", confirm=True)
        ck("...but when Florida renames that school, it is listed, and the ID and old official name stay",
           any(x["msid"] == "481321" and "name" in x["why"] for x in res2b["details"]["review"])
           and not any(x["school"] == "Conway Middle School" for x in res2b["details"]["review"])
           and saved()["Maxey Elementary School"]["msid"] == "481321"
           and saved()["Maxey Elementary School"]["official_name"] == "WILLIAM S MAXEY ELEMENTARY"
           and saved()["Maxey Elementary School"]["verified"] == "2027-01-15")
        doc = json.loads(sj.read_text(encoding="utf-8"))
        next(x for x in doc["schools"] if x["msid"] == "481321")["school_name"] = "Maxey Academy of Innovation"
        _write(sj, doc)
        reconcile(sj, variant({"WILLIAM S MAXEY ELEMENTARY": "MAXEY ACADEMY OF INNOVATION"}), "2027-02-02", confirm=True)
        ck("accepting a rename: set school_name to the new name and the next run confirms it",
           saved()["Maxey Academy of Innovation"]["verified"] == "2027-02-02"
           and "official_name" not in saved()["Maxey Academy of Innovation"])
        doc = json.loads(sj.read_text(encoding="utf-8"))
        next(x for x in doc["schools"] if x["msid"] == "481321")["school_name"] = "Maxey Elementary School"
        _write(sj, doc)
        res2c = reconcile(sj, variant(), "2027-02-03", confirm=True)
        ck("a mild rename is listed too, even when most of the words are the same",
           any(x["msid"] == "481321" for x in res2c["details"]["review"])
           and any(x["msid"] == "480551" for x in reconcile(
               sj, variant({"CONWAY ELEMENTARY": "CONWAY ELEMENTARY STEAM"}), "2027-02-03")["details"]["review"]))
        doc = json.loads(sj.read_text(encoding="utf-8"))
        next(x for x in doc["schools"] if x["msid"] == "481321")["verified"] = None
        _write(sj, doc)
        reconcile(sj, variant(), "2027-02-04", confirm=True)
        ck("deleting `verified` lets the tool decide that school again",
           saved()["Maxey Elementary School"]["verified"] == "2027-02-04"
           and saved()["Maxey Elementary School"]["official_name"] == "WILLIAM S MAXEY ELEMENTARY")
        ck("punctuation is not a rename", not any(x["msid"] == "481321" for x in reconcile(
            sj, variant({"WILLIAM S MAXEY ELEMENTARY": "William S. Maxey Elementary School."}), "2027-02-05")["details"]["review"]))
        doc = json.loads(sj.read_text(encoding="utf-8"))
        next(x for x in doc["schools"] if x["msid"] == "481321")["school_name"] = "Sunshine Preparatory Academy"
        _write(sj, doc)
        ck("a school_name that shares no word with Florida's is listed, not confirmed", any(
            x["school"] == "Sunshine Preparatory Academy" for x in reconcile(sj, variant(), "2027-02-05")["details"]["review"]))
        next(x for x in doc["schools"] if x["msid"] == "481321")["school_name"] = "Maxey Elementary School"
        _write(sj, doc)
        twin = variant() + [{"district": "48", "school": "9551", "school_name_long": "CONWAY ELEMENTARY",
                             "activity_code": "A", "date_opened": "", "date_closed": ""}]
        for r1 in twin:
            if r1["school"] == "551":
                r1.update(activity_code="C", date_closed="06/30/2027")
        res5 = reconcile(sj, twin, "2027-07-01", confirm=True)
        ck("renumbered by Florida: the school is listed with its new number, not quietly marked closed",
           saved()["Conway Elementary School"]["msid"] == "480551"
           and saved()["Conway Elementary School"]["status"] == "open"
           and any("489551" in x["why"] for x in res5["details"]["review"]))
        maxey = variant() + [{"district": "48", "school": "9321", "school_name_long": "WILLIAM S MAXEY ELEMENTARY",
                              "activity_code": "A", "date_opened": "", "date_closed": ""}]
        for r1 in maxey:
            if r1["school"] == "1321":
                r1.update(activity_code="C", date_closed="06/30/2027")
        ck("...also when Florida's name for the school is not the one we use ('Maxey Elementary')",
           any(x["msid"] == "481321" and "489321" in x["why"]
               for x in reconcile(sj, maxey, "2027-07-01")["details"]["review"])
           and any(x["msid"] == "481321" and "489321" in x["why"] for x in reconcile(
               sj, [r1 for r1 in maxey if r1["school"] != "1321"], "2027-07-01")["details"]["review"]))
        doc = json.loads(sj.read_text(encoding="utf-8"))
        doc["schools"].insert(0, {"msid": "480551", "school_name": "Conway Elementary School", "status": "open"})
        _write(sj, doc)
        res6 = reconcile(sj, variant(), "2027-07-01")
        moved = variant()
        next(r1 for r1 in moved if r1["school"] == "1041")["date_closed"] = "07/31/2026"
        ck("a new closing date is listed, not changed in silence", any(
            (x["from"], x["to"], x["effective"]) == ("closed 2026-06-30", "closed", "2026-07-31")
            for x in reconcile(sj, moved, "2027-07-01")["details"]["status_changed"]))
        ck("an entry added twice loses the ID it does not own; the verified one keeps it",
           "blocked" not in res6 and res6["removed"] == 1
           and any("listed here already" in x["that_id_is"] for x in res6["details"]["unresolved"]))
        for x in doc["schools"][:1]:
            x["verified"] = "2026-12-21"
        _write(sj, doc)
        ck("two verified entries with one ID: nothing is written, and both are named",
           "Conway Elementary School and Conway" in reconcile(sj, variant(), "2027-07-01", confirm=True).get("blocked", ""))
        doc["schools"].pop(0)
        cove = {"msid": "486529", "school_name": "Pine Cove Classical Academy - West Side", "status": "open"}
        doc["schools"].append(cove)
        _write(sj, doc)
        res7 = reconcile(sj, variant(), "2027-07-01")
        ck("sibling campuses: an entry already on one of the campuses keeps its ID",
           res7["removed"] == 0 and any(x["msid"] == "486529" and "campuses" in x["why"] for x in res7["details"]["review"]))
        doc["schools"].pop()
        _write(sj, doc)
        ck("brake: a file older than the last check is refused",
           "older than" in reconcile(sj, variant(), "2026-05-01", confirm=True).get("blocked", ""))
        frozen = sj.read_text(encoding="utf-8")
        garbled = variant({r0["school_name_long"]: "ZZ " + r0["school"] for r0 in rows})
        res3 = reconcile(sj, garbled, "2027-08-01", confirm=True)
        ck("brake: a file that no longer matches most schools writes nothing and clears nothing",
           "blocked" in res3 and "written" not in res3 and sj.read_text(encoding="utf-8") == frozen)
        nameless = [{k: v for k, v in r1.items() if k != "school_name_long"} for r1 in variant()]
        ck("brake: a file whose name column is gone is refused outright",
           "error" in reconcile(sj, nameless, "2027-08-01", confirm=True)
           and sj.read_text(encoding="utf-8") == frozen)
        names_only = variant(drop=("activity_code", "date_opened", "date_closed"))
        res4 = reconcile(sj, names_only, "2027-08-01", confirm=True)
        ck("brake: a names-only list (no open/closed column) can preview but never write",
           "blocked" in res4 and "written" not in res4 and sj.read_text(encoding="utf-8") == frozen)
        some = variant()
        for r1 in some[3:]:
            r1["activity_code"] = ""
        res4 = reconcile(sj, some, "2027-08-01", confirm=True)
        ck("brake: ...and neither can a file where most open/closed codes are missing",
           "blocked" in res4 and "written" not in res4 and sj.read_text(encoding="utf-8") == frozen)
        sj.write_text(before, encoding="utf-8")                # the unverified fixture again
        prev = reconcile(sj, names_only, "2027-08-01")
        ck("...and its preview does not move 'Altoona School' onto the Altoona Elementary closed in 1993",
           not any(x["school"] == "Altoona School" for x in prev["details"]["corrected"]))

        # The command line, on a copy of the folder layout: all districts or none, and what it prints.
        global SCHOOLS_DIR
        real_dir, SCHOOLS_DIR = SCHOOLS_DIR, tmp / "sd"
        os.environ["TOS_TODAY"] = "2027-09-01"
        try:
            for alias, num, other in (("ocps", "48", "551"), ("lake", "35", "14")):
                (SCHOOLS_DIR / alias).mkdir(parents=True)
                _write(SCHOOLS_DIR / alias / "schools.json", {"district_number": num, "schools": [
                    {"msid": f"{num}{n:04d}", "school_name": f"School Number{n} Elementary", "status": "open"}
                    for n in range(1, 13)]})
            good = [f"{d}\tX\t{n}\tSCHOOL NUMBER{n} ELEMENTARY\t{'C' if n == 1 else 'A'}\t\t{'06/30/2027' if n == 1 else ''}\tDOE\n"
                    for d in ("48", "35") for n in range(1, 13)]
            src = tmp / "report.tsv"

            def cli(lines, *flags) -> tuple[int, str]:
                import contextlib
                src.write_text(_TSV_HEADER + "".join(lines), encoding="utf-8")
                text = io.StringIO()
                with contextlib.redirect_stdout(text), contextlib.redirect_stderr(io.StringIO()):
                    code = main(["--district", "48,35", "--no-index", "--as-of", "2027-08-31",
                                 "--msid-file", str(src), *flags])
                return code, text.getvalue()

            def disk() -> list[str]:
                return [(SCHOOLS_DIR / a / "schools.json").read_text(encoding="utf-8") for a in ("ocps", "lake")]

            start = disk()
            src.write_text(_TSV_HEADER + "".join(good), encoding="utf-8")
            import contextlib
            try:
                with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                    main(["--reconcile", "--confirm", "--no-index", "--msid-file", str(src), "--district", ""])
                stopped = False
            except SystemExit:
                stopped = True
            ck("an empty --district is an error, never 'all of them'", stopped and disk() == start)
            code, text = cli(good[:12], "--reconcile", "--confirm")            # Lake is missing from the file
            ck("all or nothing: one district refused means none is written, exit code 2",
               code == 2 and disk() == start and "[NOT WRITTEN]" in text and "BLOCKED" in text)
            real_replace, swaps = os.replace, []

            def second_fails(a, b):
                swaps.append(b)
                if len(swaps) == 2:
                    raise PermissionError("in use")
                real_replace(a, b)
            os.replace = second_fails
            try:
                code, text = cli(good, "--reconcile", "--confirm")
            finally:
                os.replace = real_replace
            ck("all or nothing: a file that cannot be written means none is changed, and no half-written file stays",
               code == 2 and disk() == start and "could not be written" in text and "[WRITTEN]" not in text
               and len(list(SCHOOLS_DIR.rglob("*"))) == 4)

            class Closed(io.StringIO):
                def write(self, s):
                    raise BrokenPipeError
            import contextlib
            try:
                with contextlib.redirect_stdout(Closed()), contextlib.redirect_stderr(io.StringIO()):
                    main(["--district", "48,35", "--no-index", "--as-of", "2027-08-31", "--msid-file", str(src),
                          "--reconcile", "--confirm"])
            except BrokenPipeError:
                pass
            ck("all or nothing: when nobody reads the output (| head), every district is still written",
               all(a != b for a, b in zip(disk(), start)))
            for a, was in zip(("ocps", "lake"), start):
                (SCHOOLS_DIR / a / "schools.json").write_text(was, encoding="utf-8")
            code, text = cli(good, "--match", "--apply", "--confirm", "--force")
            ck("the 2026-06 flags run the same check, and every status change is printed by name",
               code == 0 and disk() != start and text.count("  STATUS  ") == 2
               and "480001 School Number1 Elementary: open -> closed 2027-06-30" in text)
        finally:
            SCHOOLS_DIR = real_dir
            del os.environ["TOS_TODAY"]

        # Schools the list lacks. Two of the names below are entries already: one under the same ID, one not.
        ck("grade codes: K-8, a high school with a pre-K class, a jail's 5-12, adults, and 'no grades'",
           [_grades({"grade_code": c}) for c in ("25", "37", "63", "90", "99", "0", "")]
           == [("K-8", ["ES", "MS"]), ("9-12", ["HS"]), ("5-12", ["MS", "HS"]), ("Adult", []), ("", []), ("", []), ("", [])])
        ck("grade codes: K-6 is elementary, 6-8 and 5-8 are middle, PK alone is PK, 9-Adult is high",
           [_grades({"grade_code": c})[1] for c in ("18", "67", "61", "1", "88")] == [["ES"], ["MS"], ["MS"], ["PK"], ["HS"]])
        ck("names: FLDOE's capitals become a name a teacher recognises",
           [_title(n) for n in ("APOPKA HIGH", "UCP EAST CHARTER", "BRIDGEPREP ACADEMY OF ST. CLOUD MIDDLE-HIGH SCHOOL",
                                "MCKEEL ACADEMY MULBERRY", "CROSS PRAIRIE K-8", "THE POLK COUNTY SHERIFF'S CENTER",
                                "PRE-K ESE SERVICES", "MAYNARD A TRAVISS TECHNICAL ACADEMY",
                                "LINCOLN-MARTI SCHOOLS(ST CLOUD CAMPUS)", "ACADEMY OF ST.CLOUD", "JEAN O'DELL LEARNING CENTER", "OCPS ACADEMY")]
           == ["Apopka High School", "UCP East Charter School", "Bridgeprep Academy of St. Cloud Middle-High School",
               "McKeel Academy Mulberry", "Cross Prairie K-8", "The Polk County Sheriff's Center",
               "Pre-K ESE Services", "Maynard A. Traviss Technical Academy", "Lincoln-Marti Schools (St. Cloud Campus)",
               "Academy of St. Cloud", "Jean O'Dell Learning Center", "OCPS Academy"])
        fields = ("district", "school", "school_name_long", "activity_code", "grade_code", "physical_address", "physical_city",
                  "charter_schl_stat", "schl_func_setting", "primary_serv_type", "magnet_status", "magnet_specialty")
        many = [dict(zip(fields, ("35", str(n), f"SCHOOL NUMBER{n} ELEMENTARY", "A", "8", "1 A ST", "TAVARES", "Z", "Z", "R", "Z", "Z")))
                for n in range(1, 13)]
        new = [dict(zip(fields, v)) for v in (
            ("35", "101", "NEW LAKE HIGH", "A", "85", "1 B ST", "SAINT CLOUD", "Z", "Z", "R", "P", "D"),
            ("35", "102", "NEW LAKE CHARTER", "A", "25", "1 B ST", "TAVARES", "R", "Z", "B", "Z", "Z"),
            ("35", "7004", "LAKE VIRTUAL FRANCHISE", "A", "28", "1 B ST", "TAVARES", "Z", "V", "R", "Z", "Z"),
            ("35", "104", "LAKE K-8", "A", "27", "1 B ST", "TAVARES", "Z", "Z", "R", "Z", "Z"),
            ("35", "105", "SCHOOL NUMBER3 ELEMENTARY", "A", "8", "1 B ST", "TAVARES", "Z", "Z", "R", "Z", "Z"),      # an entry's name
            ("35", "106", "FUTURE HIGH", "F", "85", "1 B ST", "TAVARES", "Z", "Z", "R", "Z", "Z"),
            ("35", "107", "OLD HIGH", "C", "85", "1 B ST", "TAVARES", "Z", "Z", "R", "Z", "Z"),
            ("35", "108", "ELEMENTARY - N LAKE", "A", "8", "", "", "Z", "Z", "R", "Z", "Z"),                          # nowhere yet
            ("35", "109", "NO GRADES CENTER", "A", "99", "1 B ST", "TAVARES", "Z", "Z", "O", "Z", "Z"),
            ("35", "9001", "LAKE DISTRICT OFFICE", "A", "28", "1 B ST", "TAVARES", "Z", "Z", "O", "Z", "Z"),
            ("35", "9998", "HOME EDUC PROGRAM", "A", "28", "1 B ST", "TAVARES", "Z", "H", "O", "Z", "Z"))]
        lk = tmp / "lake.json"
        _write(lk, {"district_number": "35", "completeness": "seed", "authority": {}, "schools": [
            {"msid": f"35{n:04d}", "district_name": "Lake", "school_name": f"School Number{n} Elementary", "status": "open"} for n in range(1, 13)]})
        res = reconcile(lk, many + new, "2027-08-31", confirm=True)
        doc = json.loads(lk.read_text(encoding="utf-8"))
        ck("missing: the open schools the list lacks are named, and only those: not a planned or closed one, one without "
           "an address or grades, the district office or home education",
           [x["msid"] for x in res["details"]["missing"]] == ["350101", "350102", "350104", "350105", "357004"])
        ck("...nothing is added unasked, and the file calls itself partial",
           len(doc["schools"]) == 12 and doc["completeness"] == "partial" and "5 open schools are not in" in doc["authority"]["msid_provenance"])
        res = reconcile(lk, many + new, "2027-08-31", confirm=True, add_missing=True)
        doc = json.loads(lk.read_text(encoding="utf-8"))
        by = {s["msid"]: s for s in doc["schools"]}
        ck("--add-missing adds them, but not one whose name an entry already has (a renumbered school)",
           sorted(set(by) - {f"35{n:04d}" for n in range(1, 13)}) == ["350101", "350102", "350104", "357004"]
           and res["added"] == 4 and res["missing"] == 1 and doc["completeness"] == "partial")
        ck("an added school has what FLDOE's codes say: type, levels, charter, magnet, town, and the district's name",
           [(by[i]["type"], by[i]["levels"], by[i]["charter"]) for i in ("350101", "350102", "350104", "357004")]
           == [("traditional", ["HS"], False), ("charter", ["ES", "MS"], True), ("combination", ["ES", "MS"], False),
               ("virtual", ["ES", "MS", "HS"], False)]
           and by["350101"]["locale"] == "St. Cloud" and by["350101"]["programs"][0]["focus"] == "International Baccalaureate"
           and by["350101"]["district_name"] == "Lake" and by["350101"]["verified"] == "2027-08-31")
        once = lk.read_text(encoding="utf-8")
        reconcile(lk, many + new, "2027-08-31", confirm=True)
        ck("...and a second run on the same file does not change a byte", lk.read_text(encoding="utf-8") == once)
        res = reconcile(lk, many + [r for r in new if r["school"] not in ("105", "108")], "2027-08-31", confirm=True, add_missing=True)
        ck("...a second run adds nothing, confirms what was added, and calls the list complete once nothing is missing",
           res["added"] == 0 and res["missing"] == 0 and res["confirmed"] == 16 and json.loads(lk.read_text(encoding="utf-8"))["completeness"] == "complete")
        lk.write_text(once, encoding="utf-8")
        res = reconcile(lk, [{k: v for k, v in r.items() if k != "grade_code"} for r in many + new], "2027-08-31", confirm=True, add_missing=True)
        ck("a file without grade codes cannot say what is missing: nothing is added, and the list is not complete",
           res["missing"] is None and res["added"] == 0 and json.loads(lk.read_text(encoding="utf-8"))["completeness"] == "partial")
        res = reconcile(lk, many[:4] + new, "2027-08-31", confirm=True, add_missing=True)
        ck("the brake still holds: a file that lost most schools adds nothing either",
           "blocked" in res and json.loads(lk.read_text(encoding="utf-8"))["schools"] == json.loads(once)["schools"])

        lk.write_text(once, encoding="utf-8")
        doc = json.loads(once)
        doc["schools"] = doc["schools"][:12]
        _write(lk, doc)
        res = reconcile(lk, many[2:] + new, "2027-08-31", max_changed=0.15, add_missing=True)
        ck("...and schools being added do not raise the limit: 2 of 12 lost is over 15%, whatever is added",
           "2 of 12 schools" in res.get("blocked", ""))

        # A list must never call itself complete because a school could not be judged.
        def row(n, name="ODD SCHOOL", **change) -> dict:
            return {**dict(zip(fields, ("35", str(n), name, "A", "8", "1 C ST", "TAVARES", "Z", "Z", "R", "Z", "Z"))), **change}

        def tried(*extra, base=many, entries=(), **kw) -> tuple[dict, dict]:
            """(result, file) of a run on the 12 plain schools, plus `entries` in the list and `extra` rows in the report."""
            data = json.loads(once)
            data["schools"] = data["schools"][:12] + [{"district_name": "Lake", "status": "open", "verified": "2027-08-01", **e} for e in entries]
            data["completeness"] = "complete"
            _write(lk, data)
            res = reconcile(lk, [dict(r) for r in base] + list(extra), "2027-08-31", confirm=True, **{"add_missing": True, **kw})
            return res, json.loads(lk.read_text(encoding="utf-8"))
        for what, change in (("a grade code this tool does not know", {"grade_code": "130"}), ("a blank grade code", {"grade_code": ""}),
                             ("a blank charter code", {"charter_schl_stat": ""}), ("a blank activity code", {"activity_code": ""}),
                             ("grade code 0, not assigned yet", {"grade_code": "00"}), ("no address yet", {"physical_address": "N/A", "physical_city": "N/A"}),
                             ("a charter code this tool does not know", {"charter_schl_stat": "X"}), ("a setting it does not know", {"schl_func_setting": "Q"}),
                             ("a service type it does not know", {"primary_serv_type": "X"}), ("a magnet code it does not know", {"magnet_status": "X"})):
            res, doc = tried(row(201, **change))
            ck(f"not counted, but said so, and the list is not complete: {what}",
               [x["msid"] for x in res["details"]["unjudged"]] == ["350201"] and res["added"] == 0 and doc["completeness"] == "partial")
        data = json.loads(once)
        _write(lk, {**data, "schools": data["schools"][:12], "not_schools": {"350201": "a number without a school (looked up 2027-08-30)"}})
        res = reconcile(lk, many + [row(201, physical_address="", date_opened="07/01/2027")], "2027-08-31", confirm=True)
        ck("...until a person sets it aside with a reason: still printed, no longer counted",
           "open since 2027-07-01" in res["details"]["unjudged"][0]["why"] and "looked up" in res["details"]["unjudged"][0]["why"]
           and json.loads(lk.read_text(encoding="utf-8"))["completeness"] == "complete")
        res = reconcile(lk, many + [row(201, grade_code="130")], "2027-08-31", confirm=True)
        now = json.loads(lk.read_text(encoding="utf-8"))
        ck("...a set-aside does not cover a code the tool does not know: the list is partial again, the line stays, and the printout says so",
           now["completeness"] == "partial" and now.get("not_schools") and not res["details"]["stale"] and "does not cover" in res["details"]["unjudged"][0]["why"])
        aside = {"350201": "a number without a school (looked up 2027-08-30)"}
        _write(lk, {**data, "schools": data["schools"][:12], "not_schools": dict(aside)})
        res = reconcile(lk, many + [row(201)], "2027-08-31")
        ck("...once Florida fills it in, it is missing again, and a preview says the line would go but keeps it",
           res["missing"] == 1 and "counts as a school now" in res["details"]["stale"]["350201"] and json.loads(lk.read_text(encoding="utf-8"))["not_schools"] == aside)
        res = reconcile(lk, many + [row(201)], "2027-08-31", confirm=True, add_missing=True)
        left = json.loads(lk.read_text(encoding="utf-8"))
        ck("...and when it is added, its line goes with it and its reason is printed, so the file passes the data check",
           res["added"] == 1 and "not_schools" not in left and left["completeness"] == "complete"
           and res["details"]["stale"]["350201"] == "it has an entry now (the line said: a number without a school (looked up 2027-08-30))")
        _write(lk, {**data, "schools": data["schools"][:12], "not_schools": dict(aside)})
        res = reconcile(lk, many + [row(201, physical_address="", activity_code="C", date_closed="06/30/2027")], "2027-08-31", confirm=True)
        ck("...a set-aside ID that Florida has closed is taken out too", "closed it" in res["details"]["stale"]["350201"]
           and "not_schools" not in json.loads(lk.read_text(encoding="utf-8")))
        for what, rows_now, strays in (("Florida's file does not have (dropped, or mistyped)", many, ["350201"]),
                                       ("Florida now calls planned", many + [row(201, physical_address="", activity_code="F")], [])):
            _write(lk, {**data, "schools": data["schools"][:12], "not_schools": dict(aside)})
            res = reconcile(lk, rows_now, "2027-08-31", confirm=True)
            ck(f"...but a line for an ID that {what} is never deleted", not res["details"]["stale"] and res["details"]["strays"] == strays
               and json.loads(lk.read_text(encoding="utf-8"))["not_schools"] == aside)
        for bad in (["350201"], "350201", {"350201": True}, {"350201": " "}, {"35-0201": "why"}, {"350201 ": "why"}, {"480201": "why"}):
            _write(lk, {**data, "schools": data["schools"][:12], "not_schools": bad})
            res = reconcile(lk, many + [row(201, physical_address="")], "2027-08-31", confirm=True)
            ck(f"`not_schools` written as {json.dumps(bad)}: refused in plain words, nothing written", "must look like" in res.get("blocked", "")
               and json.loads(lk.read_text(encoding="utf-8"))["not_schools"] == bad)
        ck("...and Excel's 8.0 is a grade code of 8", tried(row(201, grade_code="8.0"))[1]["schools"][-1]["grades"] == "PK-5")
        for what, base in (("a renamed column", [{("street" if k == "physical_address" else k): v for k, v in r.items()} for r in many]),
                           ("an emptied column", [{**r, "charter_schl_stat": ""} for r in many]),
                           ("codes that make no sense", [{**r, "grade_code": "8X"} for r in many])):
            res, doc = tried(row(201), base=base) if what != "a renamed column" else tried(base=base)
            ck(f"{what}: it cannot say what is missing, says that, adds nothing, and the file no longer says complete",
               res["missing"] is None and res["cannot"] and res["added"] == 0 and len(doc["schools"]) == 12
               and doc["completeness"] == "partial" and "could not be checked" in doc["authority"]["msid_provenance"])
        res, doc = tried(row(201, date_closed="06/30/2026"), row(202, "NEXT YEAR SCHOOL", date_closed="06/30/2028"))
        ck("a school called open with a closing date in the past is left for a person; a date to come is not",
           [(x["msid"], x["added"]) for x in res["details"]["missing"]] == [("350201", False), ("350202", True)] and doc["completeness"] == "partial")
        res, _ = tried(row(201, "TWIN ACADEMY"), row(202, "TWIN ACADEMY"))
        ck("two new schools with one name: both are added, and the second says so",
           res["added"] == 2 and "same name as 350201" in res["details"]["missing"][1]["ask"] and not res["details"]["missing"][0]["ask"])
        plain = {"msid": "350001", "school_name": "School Number1 Elementary"}
        for key, value in (("former_names", ["Old Oak Elementary"]), ("school_display_name", "Old Oak Elementary"), ("part_of", "Old Oak Elementary (OOE)")):
            data = json.loads(once)
            data["schools"] = [{**s, **({key: value} if s["msid"] == plain["msid"] else {})} for s in data["schools"][:12]]
            _write(lk, data)
            res = reconcile(lk, many + [row(201, "OLD OAK ELEMENTARY")], "2027-08-31", add_missing=True)
            ck(f"a new school whose name an entry has as {key} is left for a person", res["added"] == 0 and res["missing"] == 1)
        shared = [{"msid": f"35700{n}", "school_name": f"Lake Online ({w})", "official_name": "A LAKE VIRTUAL SCHOOL"} for n, w in ((4, "Franchise"), (6, "Courses"))]
        two = [row(7004, "A LAKE VIRTUAL SCHOOL", activity_code="C", date_closed="06/30/2027"), row(7006, "A LAKE VIRTUAL SCHOOL")]
        res, doc = tried(*two, entries=shared)
        ck("two entries share Florida's name and one closes: it is marked closed, not taken for a renumbered school",
           res["review"] == 0 and [s["status"] for s in doc["schools"][-2:]] == ["closed", "open"])
        pair = [{"msid": "350201", "school_name": "Oak Academy", "official_name": "OAK ACADEMY HIGH"},
                {"msid": "350202", "school_name": "Oak Academy K-8", "official_name": "OAK ACADEMY"}]
        res, doc = tried(row(201, "OAK ACADEMY HIGH", activity_code="C", date_closed="06/30/2027"), row(202, "OAK ACADEMY"), entries=pair)
        ck("...also when Florida's name for the one that stays is our name for the one that closes",
           res["review"] == 0 and [s["status"] for s in doc["schools"][-2:]] == ["closed", "open"])
        mine = {"msid": "350201", "school_name": "Odd School", "type": "traditional", "levels": ["ES"], "grades": "PK-5", "charter": False}
        res, doc = tried(row(201, grade_code="27", charter_schl_stat="R"), entries=[{**mine, "source": _FROM_CODES}])
        ck("facts that came from FLDOE's codes: a change is named, and the entry is left as it is",
           res["details"]["facts"][0]["changes"] == ["grades PK-5 -> PK-8", "levels ['ES'] -> ['ES', 'MS']", "charter False -> True",
                                                     "type traditional -> charter"] and doc["schools"][-1]["grades"] == "PK-5" and res["review"] == 0)
        for what, change, want in (("a code this tool does not know", {"grade_code": "130"}, "grade code 130"), ("no grades any more", {"grade_code": "99"}, "no grades"),
                                   ("readable codes beside a blank one", {"grade_code": "27", "charter_schl_stat": "", "physical_address": ""}, "grades PK-5 -> PK-8")):
            res, _ = tried(row(201, **change), entries=[{**mine, "source": _FROM_CODES}])
            ck(f"...also {what}", want in "; ".join(res["details"]["facts"][0]["changes"]))
        ck("...and a school whose codes did not change is not named", not tried(row(201), entries=[{**mine, "source": _FROM_CODES}])[0]["details"]["facts"])
        for col in ("grade_code", "charter_schl_stat"):
            less = lambda r: {k: v for k, v in r.items() if k != col}
            res, _ = tried(less(row(201)), entries=[{**mine, "source": _FROM_CODES}], base=[less(r) for r in many])
            ck(f"...and a column the whole file lacks ({col}) says nothing about one school", res["cannot"] and not res["details"]["facts"])
        for what, change, want in (("a charter code this tool does not know", {"charter_schl_stat": "X"}, "CHARTER_SCHL_STAT X, which this tool does not know"),
                                   ("a service type that went blank", {"primary_serv_type": ""}, "nothing under PRIMARY_SERV_TYPE")):
            res, _ = tried(row(201, **change), entries=[{**mine, "source": _FROM_CODES}])
            ck(f"...{what} is named, and is not read as a change of type", res["details"]["facts"][0]["changes"] == [want])
        ck("...not for an entry whose facts come from somewhere else",
           not tried(row(201, grade_code="27"), entries=[{**mine, "source": "The school's website"}])[0]["details"]["facts"])
        res, _ = tried(row(201, "BRAND NEW NAME"), entries=[mine])
        ck("a name that differs without an official_name on file is not blamed on Florida alone",
           "or ours was edited" in res["details"]["review"][0]["why"])
        apart = {"msid": "350201", "school_name": "PSI High", "official_name": "PATHWAYS CENTER"}
        res, _ = tried(row(201, "PATHWAYS CENTER"), entries=[apart])
        ck("a name that shares no word with Florida's is asked about, with the way to settle it", "id_evidence" in res["details"]["review"][0]["why"])
        res, doc = tried(row(201, "PATHWAYS CENTER", activity_code="C", date_closed="06/30/2027"), entries=[{**apart, "id_evidence": "The district's page."}])
        ck("...and once that is done it is one school: its closing is recorded", res["review"] == 0 and doc["schools"][-1]["status"] == "closed")
        _write(lk, {"district_number": "35", "district_name": "Lake County", "authority": {}, "schools": []})
        reconcile(lk, many, "2027-08-31", confirm=True, add_missing=True)
        ck("an empty list takes the district's name from the file", {s["district_name"] for s in json.loads(lk.read_text(encoding="utf-8"))["schools"]} == {"Lake County"})
        odd = tmp / "odd.tsv"
        odd.write_bytes("DISTRICT\tSCHOOL\tSCHOOL_NAME_LONG\tACTIVITY_CODE\r\n35\t1\t\"BUDDY SMITH MIDDLE\tA\r\n35\t2\t\"HALL, \"\"BUD\"\" MIDDLE\"\tA\r\n"
                        "35\t3\tJOS\u00c9 MART\u00cd ACADEMY\tA\r\n".encode("cp1252"))
        ck("reading: a stray quote mark swallows nothing, Excel's quotes come off, Windows-1252 letters survive",
           [_school_col(r) for r in load_msid_csv(odd)] == ['"BUDDY SMITH MIDDLE', 'HALL, "BUD" MIDDLE', "JOS\u00c9 MART\u00cd ACADEMY"])
        lk.write_text(once, encoding="utf-8")
        doc = json.loads(once)
        doc["schools"] = doc["schools"][:12]
        real_dir, SCHOOLS_DIR = SCHOOLS_DIR, tmp / "sd3"
        os.environ["TOS_TODAY"] = "2027-09-01"
        try:
            import contextlib
            (SCHOOLS_DIR / "lake").mkdir(parents=True)
            _write(SCHOOLS_DIR / "lake" / "schools.json", doc)
            src = tmp / "codes.tsv"
            src.write_text("\t".join(f.upper() for f in fields) + "\n" + "".join("\t".join(r[f] for f in fields) + "\n" for r in many + new),
                           encoding="utf-8")

            def run(*flags) -> str:
                text = io.StringIO()
                with contextlib.redirect_stdout(text), contextlib.redirect_stderr(io.StringIO()):
                    main(["--reconcile", "--district", "35", "--no-index", "--as-of", "2027-08-31", "--msid-file", str(src), *flags])
                return text.getvalue()
            seen, dry, old = run("--confirm"), run("--add-missing"), run("--add-missing", "--confirm", "--as-of", "2027-08-01")
            added = run("--add-missing", "--confirm")
            ck("nothing is called added unless it was: not by a preview, nor by a refused run",
               all("  ADDED  " not in x and x.count("  WOULD ADD  ") == 4 and "0 added, 5 missing" in x for x in (dry, old)) and "BLOCKED" in old)
            ck("the command line names what is missing, adds it only when told to, and says which one it left for a person",
               seen.count("  MISSING  ") == 5 and "  ADDED  " not in seen and "0 added, 5 missing" in seen
               and added.count("  ADDED  ") == 4 and "  ADDED  350101 New Lake High School (9-12, St. Cloud)" in added
               and "has this name too" in added and "4 added, 1 missing" in added)
        finally:
            SCHOOLS_DIR = real_dir
            del os.environ["TOS_TODAY"]

        # --fetch against a local stub: the cookie handshake, then the report; a non-report refused
        no_proxy = os.environ.get("no_proxy")
        os.environ["no_proxy"] = "127.0.0.1"                    # a school network's proxy must not see the stub
        body = (_TSV_HEADER + "48\tORANGE\t551\tCONWAY ELEMENTARY\tA\t\t\tDOE\n").encode("utf-8")

        class Stub(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path.endswith("/"):
                    self.send_response(200)
                    self.send_header("Set-Cookie", "CFID=1; Path=/")
                    self.end_headers()
                    self.wfile.write(b"<html>home</html>")
                elif "CFID=1" in (self.headers.get("Cookie") or ""):
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(body)
                else:
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(b"<html>session expired</html>")

            def log_message(self, *a):
                pass

        srv = http.server.HTTPServer(("127.0.0.1", 0), Stub)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{srv.server_address[1]}/EDS/MasterSchoolID/"
        try:
            got_path = fetch_msid(base=base, cache_dir=tmp / "cache")
            ck("--fetch: cookie handshake, then the report is saved",
               got_path.read_bytes() == body)

            def no_cookie(self):
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"<html>not a report</html>")
            Stub.do_GET = no_cookie
            try:
                fetch_msid(base=base, cache_dir=tmp / "cache2")
                ck("--fetch: refuses a page that is not the report", False)
            except SystemExit:
                ck("--fetch: refuses a page that is not the report",
                   not (tmp / "cache2" / "SchoolVerification.tsv").exists())
        finally:
            srv.shutdown()
            srv.server_close()
            if no_proxy is None:
                del os.environ["no_proxy"]
            else:
                os.environ["no_proxy"] = no_proxy
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    print(f"msid_lookup self-test: {fails} failure(s)")
    return 1 if fails else 0


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def _today() -> str:
    return os.environ.get("TOS_TODAY") or date.today().isoformat()      # the variable is for tests


def _valid_date(d: str) -> bool:
    try:
        return bool(re.fullmatch(r"\d{4}-\d{2}-\d{2}", d)) and bool(date.fromisoformat(d))
    except ValueError:
        return False


def _print_result(d: str, res: dict, state: str) -> None:
    """The summary line, then one line for everything that changed or that a person must look at.
    The harvest runners copy these lines, so keep their first words."""
    done = bool(res.get("written"))           # nothing was added by a preview or a refused run, so do not say so
    lacks = "unknown" if res["missing"] is None else res["missing"] + (0 if done else res["added"])
    print(f"District {d}: {res['confirmed'] + res['corrected']} matched of {res['total']} "
          f"({res['confirmed']} confirmed, {res['corrected']} corrected, {res['status_changed']} "
          f"status changes, {res['review']} for review, {res['unresolved']} unresolved, "
          f"{res['noted']} with no single ID; {res['added'] if done else 0} added, {lacks} missing) {state}")
    gone = res["details"]["removed"]
    for x in res["details"]["corrected"]:
        print(f"  CHANGED  {x['school']}: {x['from']} -> {x['to']} (Florida: {x['official']})")
    for x in res["details"]["status_changed"]:
        print(f"  STATUS  {x['msid']} {x['school']}: {x['from']} -> {x['to']} {x['effective'] or ''}".rstrip())
    for x in res["details"]["review"]:
        lost = f"; its ID {gone[x['school']]} was removed" if x["school"] in gone else ""
        print(f"  REVIEW  {x['msid']} {x['school']}: {x['why']}{lost} "
              f"(Florida: {x['official']} [{x['official_status']}])")
    for x in res["details"]["unresolved"]:
        lost = f"ID {gone[x['school']]} removed (it is {x['that_id_is']}); " if x["school"] in gone else ""
        print(f"  NO MATCH  {x['school']}: {lost}closest {x['closest']}")
    for x in res["details"]["facts"]:
        print(f"  FACTS  {x['msid']} {x['school']}: Florida's codes now say {'; '.join(x['changes'])}")
    for x in res["details"]["missing"]:
        print(f"  {'MISSING' if not x['added'] else 'ADDED' if done else 'WOULD ADD'}  {x['msid']} {x['school']} "
              f"({x['grades']}, {x['town']})" + (f": {x['ask']}" if x["ask"] else ""))
    for x in res["details"]["unjudged"]:
        print(f"  NOT COUNTED  {x['msid']} {x['school']}: {x['why']}")
    for i, why in res["details"]["stale"].items():
        print(f"  SET ASIDE  {i}: no longer. Its line in `not_schools` {'was' if done else 'would be'} taken out, because {why}")
    for i in res["details"]["strays"]:
        print(f"  SET ASIDE  {i}: Florida's file has no such ID in this district. Check the number in `not_schools`; if Florida "
              "dropped the ID, delete the line")
    if res["cannot"]:
        print(f"  NOT CHECKED  which open schools are missing: {res['cannot']}")
    if "blocked" in res:
        print(f"  BLOCKED  {res['blocked']}")


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--fetch", action="store_true", help="Download the School Verification Report")
    p.add_argument("--reconcile", action="store_true",
                   help="ID-first check of every school against the report (dry-run unless --confirm)")
    p.add_argument("--add-missing", action="store_true",
                   help="with --reconcile: also add the open schools the list lacks")
    p.add_argument("--as-of", help="date the report was downloaded; stamped as `verified` "
                                   "(default: the file's own date)")
    p.add_argument("--inspect", action="store_true",
                   help="Show detected columns + column mapping + a match preview (no writes). "
                        "Run this FIRST to confirm the parser understands your MSID file.")
    p.add_argument("--stats", action="store_true", help="Also print every result as JSON")
    p.add_argument("--confirm", action="store_true", help="Actually write changes")
    p.add_argument("--district", help="District number(s), comma-separated (e.g. 48,59)")
    p.add_argument("--threshold", type=float, default=0.65, help="Jaccard match threshold 0-1 (default 0.65)")
    p.add_argument("--max-changed", type=float, default=0.10,
                   help="write nothing when more than this share of a district's schools "
                        "would change or could not be re-confirmed (0 to 1, default 0.10)")
    p.add_argument("--msid-file", help="MSID source file (default: the cached report)")
    p.add_argument("--no-index", action="store_true",
                   help="do not rebuild the offline index after writing schools.json")
    p.add_argument("--self-test", action="store_true", help="offline checks (no network, no writes)")
    for old in ("--match", "--apply", "--force"):       # the 2026-06 flow: these now mean --reconcile
        p.add_argument(old, action="store_true", help=argparse.SUPPRESS)
    args = p.parse_args(argv)

    if args.self_test:
        return self_test()
    if args.fetch:
        dest = fetch_msid()
        print(f"Cached: {dest}")
        return 0
    if not 0 <= args.max_changed <= 1:
        p.error("--max-changed is a share between 0 and 1")
    if args.add_missing and args.inspect:
        p.error("--add-missing goes with --reconcile")
    if args.match or args.apply or args.force:
        print("--match, --apply and --force now run the same check as --reconcile; --force has no other effect.",
              file=sys.stderr)

    cache_file = Path(args.msid_file) if args.msid_file else CACHE_FILE
    if not cache_file.exists():
        print(f"MSID source not found at {cache_file}. Run --fetch first, or pass --msid-file.",
              file=sys.stderr)
        return 1
    as_of = args.as_of or min(date.fromtimestamp(cache_file.stat().st_mtime).isoformat(), _today())
    if not _valid_date(as_of) or as_of > _today():
        p.error("--as-of must be a real date, YYYY-MM-DD, and not in the future")

    msid_rows = load_msid_csv(cache_file)
    print(f"Loaded {len(msid_rows)} MSID rows from {cache_file} (as of {as_of})", file=sys.stderr)
    districts = list(DISTRICT_NAMES) if args.district is None else \
        [d.strip().zfill(2) for d in args.district.split(",") if d.strip()]
    if not districts:
        p.error("--district is empty; leave it out to check every district")

    if args.inspect:
        cols = list(msid_rows[0].keys()) if msid_rows else []
        print("\n=== DETECTED COLUMNS (normalized) ===")
        print(cols)
        print("\n=== COLUMN MAPPING the tool will use ===")
        sample = msid_rows[0] if msid_rows else {}
        print(f"  district -> _district_col() = {_district_col(sample)!r}")
        print(f"  school   -> _school_col()   = {_school_col(sample)!r}")
        print(f"  msid     -> _msid_col()     = {_msid_col(sample)!r}")
        print(f"  status   -> _official_status() = {_official_status(sample)!r}")
        absent = [k.upper() for k in _NEEDS if k not in sample]
        print(f"  codes for a new school: {'NOT in this file: ' + ', '.join(absent) if absent else 'all there'}")
        for d in districts:
            dist_rows = [r for r in msid_rows if _district_col(r).zfill(2) == d]
            print(f"\n=== DISTRICT {d}: {len(dist_rows)} MSID rows found ===")
            for r in dist_rows[:5]:
                print(f"  {_msid_col(r)}  {_school_col(r)}")
            path = _district_folder(d)
            if path:
                prev = reconcile(path, msid_rows, as_of, threshold=args.threshold)
                print(f"  reconcile preview: {prev.get('confirmed')} confirmed, {prev.get('corrected')} "
                      f"corrected, {prev.get('review')} for review, {prev.get('unresolved')} unresolved")
        return 0

    # Check every district first, and write only when none was refused: a damaged file must not leave
    # some districts written and others not.
    found, refused = [], 0
    for d in districts:
        path = _district_folder(d)
        if path is None:
            print(f"District {d}: no schools.json found")
            refused += 1
            continue
        res = reconcile(path, msid_rows, as_of, threshold=args.threshold, max_changed=args.max_changed,
                        add_missing=args.add_missing)
        refused += "error" in res or "blocked" in res
        found.append((d, path, res))
    write = args.confirm and not refused
    new = {path: res.pop("new_text", "") for _, path, res in found}
    if write:
        # Write before printing: whoever reads the output may stop early ("| head"), and that ends this
        # process at its next print.
        try:
            _write_all(new)
        except OSError as exc:
            print(f"  BLOCKED  the new files could not be written ({exc}). Nothing was changed, in any district.")
            return 2
        for _, _, res in found:
            res["written"] = True
        if not args.no_index:           # an index source changed: rebuild so offline.db + manifest stay fresh
            rebuild_index(ROOT)
    for d, path, res in found:
        if "error" in res:
            print(f"District {d}: {res['error']}")
            continue
        if args.stats:
            print(json.dumps(res, indent=2, ensure_ascii=False))
        _print_result(d, res, "[WRITTEN]" if res.get("written") else "[BLOCKED]" if "blocked" in res else
                      "[NOT WRITTEN]" if args.confirm else "[dry-run]")
    if refused:
        print(f"  BLOCKED  {refused} of {len(districts)} districts refused, so nothing "
              f"{'was' if args.confirm else 'would be'} written for any of them. Fix the file, or run the "
              "others on their own with --district.")

    return 2 if (refused and args.confirm) else 0        # 2 = refused; nothing was written, nothing lost


if __name__ == "__main__":
    raise SystemExit(main())
