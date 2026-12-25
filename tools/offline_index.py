#!/usr/bin/env python3
"""Unified offline index — deterministic, zero-token lookups over all canonical FL reference data.

WHY (token reduction): the reference corpora are huge — FL standards (~1.9 MB), the course-code
directory (~1 MB), school directories, toolkit content. Putting any of it in an LLM prompt costs
thousands–hundreds-of-thousands of tokens PER CALL (and risks hallucination if the model recalls
from memory instead). This builds a local SQLite FTS5 index so a skill answers "what's the course
code for Precalculus Honors?" or "which standards does this toolkit cover?" with a tool call that
returns a handful of exact rows — the model never ingests the corpus. Pure stdlib, fully offline.

INDEXED (all from committed canonical-sources / shared data — nothing fabricated):
  standards          shared/standards/resources/florida/data/*.json        (FL B.E.S.T./NGSSS codes)
  courses            canonical-sources/references/fl-course-codes.json      (4,607 FL course codes)
  schools            canonical-sources/schools/*/schools.json               (Central FL schools)
  toolkit_resources  canonical-sources/references/toolkit-content/*.json    (standard -> CPALMS links)
  data_sources       canonical-sources/registries/fldoe-data-sources.json   (authoritative endpoints)

The DB (canonical-sources/index/offline.db) is a REGENERABLE, gitignored build artifact — never
committed; rebuild from the canonical JSON with --build. Results are advisory + carry provenance.

FRESHNESS: because the db is gitignored, --build also writes a COMMITTED source-fingerprint,
canonical-sources/index/index-manifest.json (sha256 of every source file it read). `--verify` (and
the tools/sync_check.py drift guard) compare the live sources to that manifest and flag the index as
STALE if any source changed since the last build — so editing a source without rebuilding is caught
in CI and on a fresh clone, not silently served from an out-of-date index.

CLI:
  python3 tools/offline_index.py --build                       # rebuild db + write the manifest
  python3 tools/offline_index.py --build --drop-missing        # the same after removing a source on purpose
  python3 tools/offline_index.py --verify                      # exit 1 if the index is stale
  python3 tools/offline_index.py --self-test                   # offline checks of the stale-index rebuild
  python3 tools/offline_index.py --stats                       # row counts + token-savings + freshness
  python3 tools/offline_index.py --course "Precalculus"
  python3 tools/offline_index.py --school "Boone" --district 48
  python3 tools/offline_index.py --standards "fractions" --grade 3
  python3 tools/offline_index.py --resource SC.5.P.10.1        # toolkit links for a standard
  python3 tools/offline_index.py --source assessment
  python3 tools/offline_index.py --course "Algebra" --json
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sqlite3
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DB_REL, MANIFEST_REL = "canonical-sources/index/offline.db", "canonical-sources/index/index-manifest.json"
DB, MANIFEST = ROOT / DB_REL, ROOT / MANIFEST_REL
STD_DATA = ROOT / "shared" / "standards" / "resources" / "florida" / "data"
COURSES = ROOT / "canonical-sources" / "references" / "fl-course-codes.json"
SCHOOLS = ROOT / "canonical-sources" / "schools"
TOOLKITS = ROOT / "canonical-sources" / "references" / "toolkit-content"
TOOLKIT_CATALOG = TOOLKITS.parent / "fl-instructional-toolkits.json"
DSOURCES = ROOT / "canonical-sources" / "registries" / "fldoe-data-sources.json"

CHARS_PER_TOKEN = 4  # standard rough estimate for English/JSON


def _fts5_ok(conn) -> bool:
    try:
        conn.execute("CREATE VIRTUAL TABLE _p USING fts5(x)")
        conn.execute("DROP TABLE _p")
        return True
    except sqlite3.OperationalError:
        return False


# --------------------------------------------------------------------- source inputs
# ONE authoritative enumeration of the files build() reads, so the fingerprint manifest
# can never list a different set than what is actually indexed. build() iterates these
# same helpers below; the freshness guard hashes exactly what build() consumed.
def _standards_files() -> list[Path]:
    return [f for f in sorted(STD_DATA.glob("*.json")) if f.name != "index.json"] if STD_DATA.exists() else []


def _school_files() -> list[Path]:
    return sorted(SCHOOLS.glob("*/schools.json")) if SCHOOLS.exists() else []


def _private_files() -> list[Path]:
    d = SCHOOLS / "private"
    return sorted(d.glob("*.json")) if d.exists() else []


def _toolkit_content_files() -> list[Path]:
    return sorted(TOOLKITS.glob("*.json")) if TOOLKITS.exists() else []


def source_files() -> list[Path]:
    """Every committed source file the index is built from — the exact fingerprint set."""
    files = (_standards_files() + _school_files() + _private_files() + _toolkit_content_files())
    for single in (TOOLKIT_CATALOG, COURSES, DSOURCES):  # single-file inputs (catalog supplies toolkit subjects)
        if single.exists():
            files.append(single)
    return files


def _sha256(p: Path) -> str:
    # Normalize CRLF -> LF before hashing so a Windows checkout (git `autocrlf=true` turns the
    # LF-committed sources into CRLF in the working tree) fingerprints IDENTICALLY to the
    # LF-committed manifest. Without this, every text source reads as "changed" on Windows and the
    # freshness gate false-fails for the whole clone. No-op on LF checkouts (bytes unchanged).
    return hashlib.sha256(p.read_bytes().replace(b"\r\n", b"\n")).hexdigest()


def _sources() -> dict:
    """{path: {sha256, bytes}} of every source file on disk now. POSIX-style keys (forward slashes) so a
    manifest built on Windows and verified on Linux/CI (or vice-versa) compares equal: str(relative_to)
    would emit backslashes on Windows and make every path read as changed."""
    return {p.relative_to(ROOT).as_posix(): {"sha256": _sha256(p), "bytes": p.stat().st_size}
            for p in source_files()}


def write_manifest(counts: dict, sources: dict) -> None:
    """Commit-tracked source-fingerprint for the gitignored offline.db (see module docstring).
    Deliberately contains ONLY source-derived, environment-independent data — the per-file sha256s
    and the (deterministic) row counts — and NOT the build timestamp or the fts5/like engine (both
    live in the db's idx_meta). That keeps the committed manifest stable: it changes if and only if a
    source's content changes, so a rebuild with no source change produces no diff and its git history
    means exactly "the index inputs changed here."""
    MANIFEST.write_text(json.dumps({
        "_comment": "Source-fingerprint manifest for the gitignored offline.db. Written by "
                    "tools/offline_index.py --build; enforced by tools/sync_check.py and "
                    "offline_index.py --verify. If a listed source's sha256 no longer matches, the "
                    "index is STALE — run `python3 tools/offline_index.py --build` and commit this "
                    "file. Contains only source hashes + deterministic counts (no timestamp/engine) "
                    "so it changes iff a source changes. Nothing fabricated.",
        "artifact": DB_REL,
        "counts": counts, "sources": sources, "human_review_required": True,
    }, indent=2) + "\n", encoding="utf-8")


def read_manifest() -> dict | None:
    if not MANIFEST.exists():
        return None
    try:
        return json.loads(MANIFEST.read_text(encoding="utf-8"))
    except Exception:
        return None


def drift_report() -> dict:
    """Compare the live source files against the committed manifest. Needs neither the db nor a
    prior build — reads only committed files, so it is deterministic in CI and on a fresh clone.

    A missing or unreadable manifest is itself a drift condition (stale=True): the manifest is a
    COMMITTED artifact, so its absence means someone deleted it or a write was truncated — either
    way the guard's baseline is gone and must fail loudly, never pass silently."""
    if not MANIFEST.exists():
        return {"built": False, "stale": True, "changed": [], "added": [], "removed": [],
                "current": [], "reason": fix_hint("manifest missing (committed baseline absent): restore it")}
    try:
        man = json.loads(MANIFEST.read_text(encoding="utf-8"))
    except Exception as e:
        return {"built": False, "stale": True, "changed": [], "added": [], "removed": [],
                "current": [], "reason": fix_hint(f"manifest unreadable ({e.__class__.__name__}): restore it")}
    recorded = man.get("sources", {})
    current = {p.relative_to(ROOT).as_posix(): _sha256(p) for p in source_files()}
    changed, removed, unchanged = [], [], []
    for rel, base in recorded.items():
        if rel not in current:
            removed.append(rel)
        elif current[rel] != base.get("sha256"):
            changed.append(rel)
        else:
            unchanged.append(rel)
    added = [rel for rel in current if rel not in recorded]
    stale = bool(changed or added or removed)
    return {"built": True, "stale": stale, "changed": sorted(changed),
            "added": sorted(added), "removed": sorted(removed), "current": sorted(unchanged)}


def _fingerprint(sources: dict) -> str:
    """One hash over the source files' hashes and over this builder: new data or a new index layout
    both make an existing db out of date."""
    try:
        builder = _sha256(Path(__file__))
    except OSError:                       # a compiled copy has no .py beside it
        builder = "compiled"
    h = hashlib.sha256(builder.encode("ascii") + b"\n")
    for rel in sorted(sources):
        h.update(f"{rel}\0{sources[rel].get('sha256', '')}\n".encode("utf-8"))
    return h.hexdigest()


OLD_DB = ("sources match the manifest, but offline.db was built from OLDER data — run --build "
          "(a lookup, or the tool server at start-up, rebuilds it by itself).")
REBUILD = "python3 tools/offline_index.py --build"


def fingerprint() -> str:
    """What a db built right now, from the source files on disk, would record."""
    return _fingerprint(_sources())


def missing_sources() -> list[str]:
    """Files the manifest lists that are not here. A shipped copy (Desktop bundle, teacher pack) carries
    the db but not all of its sources; so do a sparse checkout and one where a file was deleted. An index
    built from what is left would silently lose whole tables, so none is built there unless a person asks
    for exactly that (--build --drop-missing). Without a readable manifest, a whole group of sources that
    is not here says the same."""
    man = read_manifest()
    if man is not None:
        return [rel for rel in man.get("sources", {}) if not (ROOT / rel).exists()]
    groups = {STD_DATA: _standards_files(), SCHOOLS: _school_files(), SCHOOLS / "private": _private_files(),
              TOOLKITS: _toolkit_content_files(), **{f: f.exists() for f in (TOOLKIT_CATALOG, COURSES, DSOURCES)}}
    return [path.relative_to(ROOT).as_posix() for path, here in groups.items() if not here]


def fix_hint(problem: str = "the index does not match the data beside it") -> str:
    """The problem, and what to do about it in THIS copy: --build is wrong advice where sources are missing."""
    gone = len(missing_sources())
    return f"{problem}; run: {REBUILD}" if not gone else (
        f"{problem}, and {gone} of the files it is built from {'is' if gone == 1 else 'are'} not here. An installed "
        f"copy: install it again. A git checkout: restore the files, or run {REBUILD} --drop-missing if you removed "
        "them on purpose")


def _in_git() -> bool:
    return (ROOT / ".git").exists()


def freshness() -> tuple[bool, str]:
    """(fine or not, one line): the sources, the manifest and the db together, for --verify, --stats and
    doctor_env. An installed copy never holds all the sources; there, an index that matches its manifest is
    as fresh as it can be."""
    rep, current = drift_report(), db_current()
    if rep.get("reason"):
        return False, rep["reason"]
    if rep["removed"] and not (rep["changed"] or rep["added"] or _in_git()) and current:
        return True, (f"index fresh: it matches its manifest ({len(rep['removed'])} of its source files are not part "
                      "of this copy).")
    if rep["stale"]:
        return False, "; ".join(f"{k}: {', '.join(rep[k])}" for k in ("changed", "added", "removed") if rep[k])
    if current is False:
        return False, OLD_DB
    return True, "index fresh — all sources match the manifest." + (
        "" if DB.exists() else "  (note: sources match, but offline.db is not built here — run --build)")


def db_current() -> bool | None:
    """Was offline.db built from the data beside it? That is the source files on disk; where some are
    not here (missing_sources), the manifest speaks for those. A db that cannot be read (cut short,
    damaged) counts as not current. None = cannot tell: no db, no readable manifest, a db another
    program has locked, or a source file that cannot be read."""
    man = read_manifest()
    if not DB.exists() or man is None:
        return None
    try:
        gone = missing_sources()
        want = _fingerprint({**_sources(), **{rel: man["sources"][rel] for rel in gone}})
    except OSError:
        return None
    try:
        conn = sqlite3.connect(DB)
        try:
            row = conn.execute("SELECT value FROM idx_meta WHERE key='fingerprint'").fetchone()
        finally:
            conn.close()
    except sqlite3.Error as exc:
        return None if "locked" in str(exc) else False
    return bool(row) and row[0] == want


def ensure_current() -> bool:
    """Rebuild a db that is older than the data beside it: the state `git pull` leaves behind, where
    the sources and the manifest are new but the gitignored db is not, so every lookup kept serving
    the old data while --verify said "fresh". Returns True if it rebuilt. Never raises, whatever goes
    wrong: an old answer with a warning beats no answer. Reports on stderr only: stdout may be a
    protocol wire."""
    try:
        current = db_current()
        if current is None and DB.exists() and read_manifest() is None:
            print(f"[offline_index] {MANIFEST.name} is missing or damaged, so nobody can tell whether this index is "
                  "current. Restore it, or install this copy again.", file=sys.stderr)
        if current is not False:
            return False
        if missing_sources():
            print(f"[offline_index] {fix_hint()}.", file=sys.stderr)
            return False
        _swap_in()
        print("[offline_index] the index was older than the data; rebuilt it.", file=sys.stderr)
        return True
    except Exception as exc:
        print(f"[offline_index] the index is older than the data and could not be rebuilt "
              f"({exc.__class__.__name__}: {exc}); run: python3 tools/offline_index.py --build", file=sys.stderr)
        return False


def verify(as_json: bool = False) -> int:
    fine, line = freshness()
    rep = drift_report()
    if as_json:
        print(json.dumps({**rep, "db_current": db_current(), "fresh": fine}, indent=2))
    elif fine or line == OLD_DB:
        print(line)
    elif rep.get("reason"):
        print(f"index freshness: {line}")
    else:
        print(f"index STALE vs {MANIFEST_REL}:")
        for part in line.split("; "):
            print(f"  {part}")
        print(fix_hint("the index is out of date") + (", then commit the manifest" if _in_git() else ""))
    return 0 if fine else 1


# --------------------------------------------------------------------------- build
def _swap_in() -> tuple[dict, str, dict]:
    """Build a new index beside offline.db and put it in its place when it is finished, so a lookup that
    runs meanwhile reads the old index or the new one, never half of one. Every build goes this way:
    when --build still wrote offline.db in place, a lookup at that moment took the half-written file for
    an old index, swapped its own over it, and both broke."""
    DB.parent.mkdir(parents=True, exist_ok=True)
    for left in DB.parent.glob("offline.new.*"):              # a build that was killed
        try:
            if time.time() - left.stat().st_mtime > 600:
                left.unlink(missing_ok=True)
        except OSError:                                         # another build just finished with it
            pass
    fresh = DB.with_name(f"offline.new.{os.getpid()}.db")       # two builds at once never share a file
    try:
        built = _build_into(fresh)
        # Versions that built in place could be killed half-way and leave this; SQLite would then "repair"
        # the new index with the old journal, and empty it.
        for tail in ("-journal", "-wal", "-shm"):
            DB.with_name(DB.name + tail).unlink(missing_ok=True)
        os.replace(fresh, DB)
        return built
    finally:
        try:
            fresh.unlink(missing_ok=True)
        except OSError:
            pass


def build(drop_missing: bool = False) -> int:
    """--build: rebuild offline.db, then write the committed manifest from the same hashes. Where sources
    are missing it refuses: in an installed copy the db is the only copy of that data, and the manifest
    written afterwards would call the emptied index fresh."""
    gone = missing_sources()
    if gone and not drop_missing:
        print("Not built. " + fix_hint("Building now would drop data from the index") + ". Not here: "
              + ", ".join(gone[:3]) + (f" and {len(gone) - 3} more" if len(gone) > 3 else ""), file=sys.stderr)
        return 1
    try:
        counts, engine, sources = _swap_in()
    except PermissionError as exc:
        print(f"offline.db could not be replaced ({exc}). Close the program that is using it and run --build again.",
              file=sys.stderr)
        return 1
    write_manifest(counts, sources)
    print(f"Built {DB_REL} [{engine}] — {sum(counts.values())} rows: {counts}; wrote {MANIFEST_REL}")
    return 0


def _build_into(db: Path) -> tuple[dict, str, dict]:
    """Write a complete index into `db`: (row counts, engine, the source hashes it stands for). Prints
    nothing. The hashes are taken BEFORE the first file is read: a source that changes during the build
    then leaves an index that counts as out of date, never old text under a new hash."""
    sources = _sources()
    db.unlink(missing_ok=True)
    conn = sqlite3.connect(db)
    conn.execute("PRAGMA journal_mode=MEMORY")                  # no journal file to leave behind if killed
    fts = _fts5_ok(conn)
    V = "VIRTUAL TABLE" if fts else "TABLE"
    using = "USING fts5" if fts else ""
    counts = {}
    try:
        # ---- standards ----
        # `detail` holds the labelled text the parser keeps beside the statement (clarifications,
        # examples, remarks). It is tokenized, not UNINDEXED: that text used to sit inside
        # `statement` and was searchable by accident, and dropping it from the index would have cost
        # ~39% of the corpus's searchable word-instances without any visible failure.
        conn.execute(f"CREATE {V} standards {using}(code, statement, detail, subject UNINDEXED, "
                     f"grade UNINDEXED, type UNINDEXED, source_file UNINDEXED)" if fts else
                     "CREATE TABLE standards (code TEXT, statement TEXT, detail TEXT, subject TEXT, grade TEXT, type TEXT, source_file TEXT)")
        n = 0
        for f in _standards_files():
            doc = json.loads(f.read_text(encoding="utf-8"))
            subj = doc.get("subject")
            for s in doc.get("standards", []):
                detail = " ".join(v for v in (s.get(k) or "" for k in
                                              ("clarifications", "examples", "remarks")) if v)
                conn.execute("INSERT INTO standards VALUES (?,?,?,?,?,?,?)",
                             (s.get("code", ""), s.get("statement", ""), detail, subj or "",
                              s.get("grade", ""), s.get("type", ""), f.name))
                n += 1
        counts["standards"] = n

        # ---- courses ----
        conn.execute(f"CREATE {V} courses {using}(course_number, title, path UNINDEXED, link UNINDEXED)" if fts else
                     "CREATE TABLE courses (course_number TEXT, title TEXT, path TEXT, link TEXT)")
        n = 0
        if COURSES.exists():
            for c in json.loads(COURSES.read_text(encoding="utf-8")).get("courses", []):
                conn.execute("INSERT INTO courses VALUES (?,?,?,?)",
                             (c.get("course_number", ""), c.get("title", ""), c.get("path", ""), c.get("link", "")))
                n += 1
        counts["courses"] = n

        # ---- schools ----
        # `status` carries its date ("closed 2026-06-30"). `aka` holds display, group, official and former names
        # and IS searched, so "Cypress Park" finds Sally Ride Elementary. `id_note` is the line a teacher needs
        # when a school merged, reopened under a new ID, or covers several official IDs. A name with an apostrophe
        # is there without it too: Florida writes EAGLES NEST, and so do teachers. Likewise "NE Roberts" for "N.E. Roberts".
        conn.execute(f"CREATE {V} schools {using}(msid UNINDEXED, school_name, status UNINDEXED, aka, "
                     f"id_note UNINDEXED, district UNINDEXED, "
                     f"type UNINDEXED, levels UNINDEXED, grades UNINDEXED, locale, programs)" if fts else
                     "CREATE TABLE schools (msid TEXT, school_name TEXT, status TEXT, aka TEXT, id_note TEXT, district TEXT, type TEXT, levels TEXT, grades TEXT, locale TEXT, programs TEXT)")
        n, known = 0, {}
        for sf in _school_files():
            doc = json.loads(sf.read_text(encoding="utf-8"))
            dnum = str(doc.get("district_number", ""))
            known[dnum] = [_county(doc.get("district_name", "")), sf.parent.name]
            for s in doc.get("schools", []):
                progs = ", ".join(
                    (p.get("program_name", "") if isinstance(p, dict) else str(p))
                    for p in s.get("programs", []))
                name, status = s.get("school_name", ""), s.get("status", "") or ""
                if status != "open" and s.get("status_effective"):
                    status += " " + s["status_effective"]
                aka = [n for n in [s.get("school_display_name"), s.get("part_of"), s.get("official_name"),
                                   *(s.get("former_names") or [])] if n]
                aka = "; ".join(dict.fromkeys(n for n in aka + [_bare(n) for n in [name, *aka]] if n != name))
                kind = s.get("type", "") + (", charter" if s.get("charter") and s.get("type") != "charter" else "")
                conn.execute("INSERT INTO schools VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                             (s.get("msid", ""), name, status, aka, s.get("id_note", "") or "", dnum,
                              kind, ",".join(s.get("levels", [])), s.get("grades", ""),
                              s.get("locale", "") or "", progs))
                n += 1
        counts["schools"] = n

        # ---- private_schools (AISF + other private directories; no FLDOE MSID) ----
        conn.execute(f"CREATE {V} private_schools {using}(school_name, association UNINDEXED, "
                     f"accreditation UNINDEXED, head UNINDEXED, source UNINDEXED)" if fts else
                     "CREATE TABLE private_schools (school_name TEXT, association TEXT, accreditation TEXT, head TEXT, source TEXT)")
        n = 0
        for pf in _private_files():
            doc = json.loads(pf.read_text(encoding="utf-8"))
            assoc = doc.get("association", "")
            for s in doc.get("members", []) + doc.get("schools", []):
                conn.execute("INSERT INTO private_schools VALUES (?,?,?,?,?)",
                             (s.get("school_name", ""), assoc, s.get("accreditation", "") or "",
                              s.get("head", "") or "", doc.get("source", "")))
                n += 1
        counts["private_schools"] = n

        # ---- toolkit_resources (standard -> CPALMS resource links, page-level proximity) ----
        conn.execute(f"CREATE {V} toolkit_resources {using}(standard, toolkit UNINDEXED, subject UNINDEXED, "
                     f"page UNINDEXED, links UNINDEXED)" if fts else
                     "CREATE TABLE toolkit_resources (standard TEXT, toolkit TEXT, subject TEXT, page TEXT, links TEXT)")
        n = 0
        subj_by_id = {}
        if TOOLKIT_CATALOG.exists():
            subj_by_id = {r["id"]: r.get("subject")
                          for r in json.loads(TOOLKIT_CATALOG.read_text(encoding="utf-8")).get("resources", [])}
        for tf in _toolkit_content_files():
            doc = json.loads(tf.read_text(encoding="utf-8"))
            tid = doc.get("id", tf.stem)
            for pg in doc.get("content", []):
                links = pg.get("links", [])
                for code in pg.get("standards", []):
                    conn.execute("INSERT INTO toolkit_resources VALUES (?,?,?,?,?)",
                                 (code, tid, subj_by_id.get(tid, "") or "", str(pg.get("page", "")),
                                  " | ".join(links[:8])))
                    n += 1
        counts["toolkit_resources"] = n

        # ---- data_sources ----
        conn.execute(f"CREATE {V} data_sources {using}(id, url UNINDEXED, label, category, status UNINDEXED)" if fts else
                     "CREATE TABLE data_sources (id TEXT, url TEXT, label TEXT, category TEXT, status TEXT)")
        n = 0
        if DSOURCES.exists():
            for s in json.loads(DSOURCES.read_text(encoding="utf-8")).get("sources", []):
                conn.execute("INSERT INTO data_sources VALUES (?,?,?,?,?)",
                             (s.get("id", ""), s.get("url", ""), s.get("label") or "",
                              s.get("category", ""), s.get("status", "")))
                n += 1
        counts["data_sources"] = n

        built_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        engine = "fts5" if fts else "like_fallback"
        conn.execute("CREATE TABLE idx_meta (key TEXT PRIMARY KEY, value TEXT)")
        conn.execute("INSERT INTO idx_meta VALUES ('built_at', ?)", (built_at,))
        conn.execute("INSERT INTO idx_meta VALUES ('engine', ?)", (engine,))
        conn.execute("INSERT INTO idx_meta VALUES ('counts', ?)", (json.dumps(counts),))
        conn.execute("INSERT INTO idx_meta VALUES ('districts', ?)", (json.dumps(known),))
        conn.execute("INSERT INTO idx_meta VALUES ('fingerprint', ?)", (_fingerprint(sources),))
        conn.commit()
    finally:
        conn.close()
    return counts, engine, sources


# --------------------------------------------------------------------------- query
# SQL identifiers (table/column names) cannot be bound as parameters, so every interpolated
# identifier is restricted to this allow-list (table) or to the table's real columns (filters/search
# cols). Search TEXT is always bound as a parameter — never interpolated — so there is no injection
# surface even though the SQL is assembled as f-strings.
_TABLES = {"standards", "courses", "schools", "private_schools", "toolkit_resources", "data_sources"}


def _q(table, search_cols, text, filters, limit):
    if table not in _TABLES:
        raise ValueError(f"unknown table: {table!r}")
    if not DB.exists():
        raise FileNotFoundError(fix_hint("index not built"))
    conn = sqlite3.connect(DB)
    try:
        engine = conn.execute("SELECT value FROM idx_meta WHERE key='engine'").fetchone()
        engine = engine[0] if engine else "like_fallback"
        # column names — also the allow-list for any column identifier interpolated below
        cur = conn.execute(f"SELECT * FROM {table} LIMIT 0")  # nosemgrep  (table allow-listed above; identifier cannot be a bound param)
        colnames = [d[0] for d in cur.description]
        valid = set(colnames)
        where, params = [], []
        for col, val in (filters or {}):
            if col not in valid:
                raise ValueError(f"unknown filter column: {col!r}")
            where.append(f"{col} = ?"); params.append(val)
        if text and engine == "fts5":
            # PREFIX match (token*) so "fraction" also matches "fractions"/"fractional" — FTS5
            # unicode61 does not stem, and exact-token match silently misses inflected forms.
            match = " ".join(f'"{t}"*' for t in re.findall(r"[A-Za-z0-9.]+", text))
            sql = f"SELECT * FROM {table} WHERE {table} MATCH ?"
            params = [match] + params
            if where:
                sql += " AND " + " AND ".join(where)
            sql += f" ORDER BY bm25({table}) LIMIT ?"
        else:
            if text:
                cols = [c for c in search_cols if c in valid] or sorted(valid)
                where.insert(0, "(" + " OR ".join(f"{c} LIKE ?" for c in cols) + ")")
                params = [f"%{text}%"] * len(cols) + params
            sql = f"SELECT * FROM {table}"
            if where:
                sql += " WHERE " + " AND ".join(where)
            sql += " LIMIT ?"
        params.append(limit)
        # identifiers allow-listed above; all values bound via ? -> no injection surface
        return [dict(zip(colnames, r)) for r in conn.execute(sql, params).fetchall()]  # nosemgrep  (identifiers allow-listed; all values bound via ? -> no injection surface)
    finally:
        conn.close()


def _bare(name: str) -> str:
    """The name without apostrophes, and with initials written together: "N.E. Roberts" -> "NE Roberts"."""
    return re.sub(r"\b([A-Z])\. ?([A-Z])\.", r"\1\2", re.sub("['\u2019]", "", name))


def _county(name: str) -> str:
    """"Orange" from "Orange County Public Schools"."""
    return re.sub(r"\s+(county|public|schools?|district)\b.*$", "", name.strip(), flags=re.I)


_DISTRICT_WORDS = {"county", "co", "public", "school", "schools", "district", "board", "of", "the", "number", "no", "florida", "fl"}


def which_district(value: str, known: dict[str, list[str]]) -> str:
    """The number in `known` ({"48": ["Orange", "ocps"]}) that a person means by 48, 048, Orange, "48 Orange", "Orange
    County, FL", "School District of Osceola County" or ocps. Every word has to belong to it: "Orange City" is a town in
    Volusia, "Lake Wales" one in Polk. An unknown one is an error, because a filter that matches nothing looks like a
    school that does not exist."""
    given, short = value, re.search(r"\(([A-Za-z]{2,6})\)\s*$", value)
    if short and short[1].upper() == "".join(w[0] for w in re.findall(r"[A-Za-z]+", value[:short.start()]) if w.lower() not in ("of", "the")).upper():
        value = value[:short.start()]                      # "(SCPS)" after "Seminole County Public Schools": its initials say nothing new
    words = [w for w in re.findall(r"[a-z0-9]+", value.lower()) if w not in _DISTRICT_WORDS]
    said, digits = " ".join(w for w in words if not w.isdigit()), {w.lstrip("0") for w in words if w.isdigit()}
    for number, names in known.items():
        theirs = [" ".join(re.findall(r"[a-z0-9]+", n.lower())) for n in names]
        if words and digits <= {number.lstrip("0")} and (not said or said in theirs or set(said.split()) <= set(" ".join(theirs).split())):
            return number
    raise ValueError(f"unknown district {given!r}. This list covers " + ", ".join(f"{n} {known[n][0]}" for n in sorted(known))
                     + ". Give the number or the name")


def district_number(value: str) -> str:
    """which_district() for the districts in the index."""
    if not DB.exists():                                    # connecting would create an empty one
        raise FileNotFoundError(fix_hint("index not built"))
    conn = sqlite3.connect(DB)
    try:
        row = conn.execute("SELECT value FROM idx_meta WHERE key='districts'").fetchone()
    finally:
        conn.close()
    return which_district(value, json.loads(row[0])) if row else value.strip().zfill(2)      # none: an older index


# What people write, and what the names in the list have. HS, MS and ES are read as the level first: as typed, "Viera
# ES" finds whatever has a word that begins with "es". The others are tried only when a search finds nothing ("Sr."
# stays in "John F. Turner Sr. Elementary", and is "Senior" in Florida's names of high schools).
_LEVELS = {"hs": "high", "ms": "middle", "es": "elementary"}
_LONG = {**_LEVELS, "saint": "st", "ft": "fort", "mt": "mount", "jr": "junior", "sr": "senior", "acad": "academy", "ctr": "center"}


def search_schools(text: str, district: str | None = None, limit: int = 10) -> tuple[list[dict], int]:
    """(the best `limit` rows, how many match). Six digits are a state ID. Otherwise: the school with exactly this name,
    then those that carry it as an everyday, group or former name, then names that contain it as typed (their own name
    before another one), then the rest; open before closed in each. "Apopka HS" and "Blankner K8" are read as written out."""
    filters = [("district", district_number(district))] if district else []
    cols = ["school_name", "aka", "locale", "programs"]
    rows = _q("schools", cols, "", [*filters, ("msid", text.strip())], 10) if re.fullmatch(r"\d{6}", text.strip()) else []
    want = text
    for words in (_LEVELS, {}, _LONG) if not rows else ():
        want = re.sub(r"\w+", lambda m: words.get(m[0].lower(), m[0]), text)
        both = (want, re.sub(r"\bk(\d+)\b", r"K-\1", want, flags=re.I), re.sub(r"\bk-(\d+)\b", r"K\1", want, flags=re.I))
        for spelled in dict.fromkeys(both):                # "K8" and "K-8" are one word, written two ways
            rows += [r for r in _q("schools", cols, spelled, filters, 100000) if r not in rows]
        if rows:
            break

    def plain(name: str) -> str:
        words = re.findall(r"[a-z0-9]+", re.sub("['\u2019]", "", name.lower()))
        return re.sub(r"\bk (\d+)\b", r"k\1", " ".join(w for w in words if w not in ("school", "the")))      # "K-8" is "K8"
    want = plain(want)

    def rank(r: dict) -> tuple[int, bool]:
        aka = [f for n in r["aka"].split("; ") for f in (n, re.sub(r"\s*\([^()]*\)$", "", n))]
        tier = (0 if plain(r["school_name"]) == want else 1 if want in map(plain, aka) else
                2 if f" {want}" in f" {plain(r['school_name'])}" else 3 if any(f" {want}" in f" {plain(n)}" for n in aka) else 4)
        return tier, r["status"] != "open"
    rows.sort(key=rank)                                    # stable: within a rank the index's own order stays
    return compact_schools(rows[:limit]), len(rows)


def compact_schools(rows: list[dict]) -> list[dict]:
    """Drop `aka` and `id_note` when empty (nearly always), so an ordinary school row stays short."""
    return [{k: v for k, v in r.items() if v or k not in ("aka", "id_note")} for r in rows]


def _test_search(ck) -> None:
    """The part of self_test() about finding schools: on the index just built, for every school in it."""
    global DB
    conn = sqlite3.connect(DB)
    every = [dict(zip(("msid", "school_name", "aka", "district", "status"), r)) for r in
             conn.execute("SELECT msid, school_name, aka, district, status FROM schools")]
    conn.close()
    lost = [s["school_name"] for s in every if s["status"] == "open"
            and [r["school_name"] for r in search_schools(s["school_name"], s["district"], 1)[0]] != [s["school_name"]]]
    ck("search: every open school comes first for its own full name", every and not lost or print(lost) is not None)
    lost = [s["school_name"] for s in every if s["school_name"] not in [r["school_name"] for r in search_schools(s["school_name"], s["district"])[0]]]
    ck("search: every entry, open or closed, is found under its own name", not lost or print(lost) is not None)
    groups: dict[tuple[str, str], set[str]] = {}
    for s in every:
        for n in s["aka"].split("; "):
            if n and s["status"] == "open":
                groups.setdefault((n, s["district"]), set()).add(s["msid"])
    cut = [n for (n, _d), ids in groups.items() if 1 < len(ids) <= 10 and not ids <= {r["msid"] for r in search_schools(n)[0]}]
    ck("search: a name several schools carry finds all of them, without a district and at the default limit", not cut or print(cut) is not None)
    own = {(s["school_name"], s["district"]) for s in every}
    late = [n for n, d in {(n, s["district"]) for s in every if s["status"] != "open" for n in s["aka"].split("; ")} & set(groups) - own
            if search_schools(n, d, 1)[0][0]["status"] != "open"]
    ck("search: under a name that open and closed schools share, an open one comes first", not late or print(late) is not None)
    quoted = [s for s in every if "'" in s["school_name"] and s["status"] == "open"]
    ck("search: a name typed without its apostrophe is found", quoted and all(
        s["msid"] in {r["msid"] for r in search_schools(s["school_name"].replace("'", ""), s["district"])[0]} for s in quoted))
    one = next(s for s in every if s["msid"].isdigit() and s["status"] == "open")
    ck("search: six digits are a state ID", [r["msid"] for r in search_schools(one["msid"])[0]] == [one["msid"]])
    few, total = search_schools("Elementary", "48", 3)
    short = [(s, re.sub(r" (High|Middle|Elementary) School$", lambda m: f" {m[1][0]}S", s["school_name"])) for s in every if s["status"] == "open"]
    short = [s["school_name"] for s, n in short if n != s["school_name"] and s["msid"] not in {r["msid"] for r in search_schools(n, s["district"], 50)[0]}]
    ck("search: 'Apopka HS' finds Apopka High School, and so for every High, Middle and Elementary", not short or print(short) is not None)
    # Two made-up schools: the search engine's own order would put the short entry first.
    conn = sqlite3.connect(DB)
    cols = [d[0] for d in conn.execute("SELECT * FROM schools LIMIT 0").description]
    for row in ({"msid": "990001", "school_name": "Zzyx East Charter School", "aka": "Zzyx Quillon Early Academy"},
                {"msid": "990002", "school_name": "Zzyx Quillon Community Academy of the Arts and Sciences at Long Harbor",
                 "locale": "Long Harbor Township", "programs": "Arts; Sciences; Long Harbor Studies"},
                {"msid": "990003", "school_name": "Zzyx Lakeside K8 Academy"}, {"msid": "990004", "school_name": "Zzyx Harbor K-8 School"}):
        conn.execute("INSERT INTO schools VALUES (?,?,?,?,?,?,?,?,?,?,?)", [{"status": "open", "district": "99", **row}.get(c, "") for c in cols])
    conn.commit()
    got = [r["msid"] for r in search_schools("Zzyx Quillon")[0]]
    k8 = [[r["msid"] for r in search_schools(q)[0]] for q in ("Zzyx Lakeside K8 Academy", "zzyx lakeside k8")]
    both = [{r["msid"] for r in search_schools(q, None, 100000)[0]} for q in ("K8", "k-8")], [r["msid"] for r in search_schools("Zzyx Harbor K8")[0]]
    conn.execute("DELETE FROM schools WHERE district = '99'")
    conn.commit()
    conn.close()
    ck("search: among names that contain what was typed, a school's own name comes before another one's old name", got == ["990002", "990001"])
    ck("search: a name that really has K8 in it is found as typed", k8 == [["990003"]] * 2)
    ck("search: K8 and K-8 are one word: each finds the schools written either way", all({"990003", "990004"} <= found for found in both[0]) and both[1] == ["990004"])
    real_index, DB = DB, DB.with_name("none.db")
    try:
        search_schools("Elementary", "48")
        ck("search: no index is an error, and none is created by looking", False)
    except FileNotFoundError:
        ck("search: no index is an error, and none is created by looking", not DB.exists())
    DB = real_index
    ck("search: it says how many match, not how many it shows", len(few) == 3 and total > 50)
    ck("search: a district by number, by name and by folder is one district", total == search_schools("Elementary", "Orange County", 1)[1]
       == search_schools("Elementary", "ocps", 1)[1] and district_number("5") == district_number("Brevard") == "05")
    try:
        search_schools("Elementary", "Miami-Dade")
        ck("search: a district this list does not cover is an error, not zero schools", False)
    except ValueError as e:
        ck("search: a district this list does not cover is an error, not zero schools", "48 Orange" in str(e))
    known = {"05": ["Brevard", "brevard"], "35": ["Lake", "lake"], "48": ["Orange", "ocps"], "49": ["Osceola", "osceola"]}

    def means(value: str) -> str | None:
        try:
            return which_district(value, known)
        except ValueError:
            return None
    ck("a district as people write it, and as the error message lists it", [means(v) for v in ("48 Orange", "048", "District 48", "Orange, FL",
       "OCPS", "Orange County Public Schools (OCPS)", "School District of Osceola County, FL", "School Board of Brevard County", "05 Brevard",
   "Lake County Schools (LCS)", "School District of Osceola County (SDOC)", "Orange OCPS")] == ["48"] * 6 + ["49", "05", "05", "35", "49", "48"])
    ck("...but a town is not a district, and a number and a name must agree", [means(v) for v in (
       "Orange City", "Lake Wales", "49 Orange", "48 49", "", "county", "4", "Miami-Dade", "Orange Lake", "Lake County (OCPS)", "Orange (Osceola)", "Orange County (CA)")] == [None] * 12)


def self_test() -> int:
    """Offline. Builds the real corpus a few times into a temp folder; touches nothing in the repo."""
    import contextlib
    import io
    import shutil
    import tempfile
    global DB, MANIFEST
    fails = 0

    def ck(name: str, ok: bool) -> None:
        nonlocal fails
        print(("PASS " if ok else "FAIL ") + name)
        fails += 0 if ok else 1

    def meta(sql: str) -> None:
        conn = sqlite3.connect(DB)
        conn.execute(sql)
        conn.commit()
        conn.close()

    def refresh() -> tuple[bool, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            did = ensure_current()
        return did, out.getvalue(), err.getvalue()

    def files() -> list[str]:
        return sorted(f.name for f in DB.parent.iterdir())

    @contextlib.contextmanager
    def patched(obj, name: str, new):
        was = getattr(obj, name)
        setattr(obj, name, new)
        try:
            yield was
        finally:
            setattr(obj, name, was)

    me = sys.modules[__name__]
    real_db, real_manifest = DB, MANIFEST
    tmp = Path(tempfile.mkdtemp(prefix="index-st-"))
    try:
        DB = tmp / "db" / "offline.db"
        MANIFEST = tmp / "index-manifest.json"        # lists what is on disk here, so this also runs in a packaged copy
        listed = {"sources": _sources()}
        MANIFEST.write_text(json.dumps(listed), encoding="utf-8")
        before = MANIFEST.read_bytes()
        ck("no db here: cannot tell, so nothing is rebuilt", db_current() is None and ensure_current() is False)
        _swap_in()
        ck("a fresh index is current, and building it does not rewrite the committed manifest",
           db_current() is True and ensure_current() is False and MANIFEST.read_bytes() == before)
        (DB.parent / "offline.db-journal").write_bytes(b"left by a killed build of an older version")
        _swap_in()
        ck("a journal an older version's killed build left is gone, so SQLite can't roll it into the new index",
           files() == ["offline.db"] and db_current() is True)
        full = DB.read_bytes()
        if _school_files():
            _test_search(ck)
        else:
            print("SKIP the search checks: this copy has no school files to build an index from")
        meta("UPDATE idx_meta SET value='built-from-older-data' WHERE key='fingerprint'")
        ck("an index built from older data is noticed", db_current() is False)

        old_bytes = DB.read_bytes()

        def refuse(*_a):
            raise PermissionError("in use")
        with patched(os, "replace", refuse):
            did, out, err = refresh()
            with contextlib.redirect_stderr(io.StringIO()) as told:
                code = build()
        ck("a rebuild that fails raises nothing, keeps the old index, says so, and leaves no file behind",
           not did and "could not be rebuilt" in err and DB.read_bytes() == old_bytes and files() == ["offline.db"])
        ck("...and --build says the index is in use, exits 1 and leaves the manifest alone",
           code == 1 and "could not be replaced" in told.getvalue() and MANIFEST.read_bytes() == before)
        for name in ("offline.new.1.db", "offline.new.1.db-journal"):
            (DB.parent / name).write_bytes(b"left by a killed rebuild")
            os.utime(DB.parent / name, (time.time() - 3600,) * 2)
        did, out, err = refresh()
        ck("...and rebuilt on the next lookup: the manifest untouched, a killed rebuild's files cleared away",
           did and db_current() is True and files() == ["offline.db"] and MANIFEST.read_bytes() == before)
        ck("a rebuild writes nothing to stdout (it can be the tool server's protocol wire)", out == "" and err)
        meta("DELETE FROM idx_meta WHERE key='fingerprint'")
        ck("an index from before this check existed counts as out of date", db_current() is False)
        DB.write_bytes(b"cut short")
        ck("an index that cannot be read (cut short, damaged) is rebuilt too",
           db_current() is False and refresh()[0] and db_current() is True)

        # A lookup in the middle of --build: it must read the finished old index, and break nothing.
        seen = []

        def lookup_meanwhile(conn):                    # _fts5_ok: the first step after the new file is opened
            fts = first_step(conn)
            seen.append((files(), db_current(), refresh()[0], len(_q("standards", ["statement"], "fractions", None, 5))))
            return fts
        with patched(me, "_fts5_ok", lookup_meanwhile) as first_step:
            _swap_in()
        ck("a lookup during a build reads the whole old index, and the build still finishes",
           seen and seen[0][0] == ["offline.db", f"offline.new.{os.getpid()}.db"] and seen[0][1] is True
           and seen[0][2] is False and seen[0][3] > 0 and db_current() is True and files() == ["offline.db"])

        # A source that changes while the index is being built.
        with patched(me, "_sha256", _sha256) as real_sha:
            first = source_files()[0]

            def edit_meanwhile(conn):
                me._sha256 = lambda p: "edited" if p == first else real_sha(p)
                return first_step(conn)
            with patched(me, "_fts5_ok", edit_meanwhile) as first_step:
                _swap_in()
            ck("a source changed during the build: the index counts as out of date, so the next lookup rebuilds it",
               db_current() is False)
            me._sha256 = real_sha
            ck("...and without the change it is current", db_current() is True)
            me._sha256 = lambda p: "another builder" if p == Path(__file__) else real_sha(p)
            ck("a changed index builder counts as out of date even when no data changed", db_current() is False)

        # Copies that do not hold every source: a bundle or pack (with or without a .git folder in it), a
        # sparse checkout, a deleted file. The index there is the only copy of that data.
        gone = "not/in/this/copy.json"
        MANIFEST.write_text(json.dumps({"sources": {**listed["sources"], gone: {"sha256": "0"}}}), encoding="utf-8")
        held = DB.read_bytes()
        did, out, err = refresh()
        ck("sources missing, index does not match: it is left as it is, with a line saying what to do",
           missing_sources() == [gone] and db_current() is False and not did
           and "install it again" in err and DB.read_bytes() == held)
        meta("UPDATE idx_meta SET value='" + _fingerprint({**listed["sources"], gone: {"sha256": "0"}})
             + "' WHERE key='fingerprint'")
        ck("sources missing, index matches the manifest: current, and nothing is said", db_current() is True
           and refresh() == (False, "", ""))

        def told(run) -> tuple[int, str]:
            out = io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
                code = run()
            return code, out.getvalue()
        with patched(me, "_in_git", lambda: False):
            code, said = told(verify)
            ck("--verify in an installed copy: fresh, and no word about --build", code == 0 and "fresh" in said
               and "--build" not in said)
        with patched(me, "_in_git", lambda: True):
            code, said = told(verify)
            ck("--verify in a checkout with a deleted source: stale, and it names the file and both ways out",
               code == 1 and gone in said and "restore the files" in said and "--drop-missing" in said)
        held, listing = DB.read_bytes(), MANIFEST.read_bytes()
        code, said = told(build)
        ck("--build where sources are missing refuses, names them, and changes neither the index nor the manifest",
           code == 1 and gone in said and "install it again" in said and DB.read_bytes() == held
           and MANIFEST.read_bytes() == listing)
        with patched(me, "_sha256", _sha256) as real_sha:
            me._sha256 = lambda p: "edited" if p == first else real_sha(p)
            ck("sources missing and another one edited: the lookup says the index does not hold the edit",
               db_current() is False and "does not match" in refresh()[2])
        code, said = told(lambda: build(drop_missing=True))
        ck("--build --drop-missing goes ahead, and the manifest no longer lists the file", code == 0
           and missing_sources() == [] and gone not in (read_manifest() or {})["sources"] and db_current() is True)
        DB.write_bytes(full)
        MANIFEST.write_text('{"sources": {', encoding="utf-8")
        did, out, err = refresh()
        ck("a damaged manifest: the index is left as it is, and the lookup says it cannot tell",
           db_current() is None and not did and "missing or damaged" in err and DB.read_bytes() == full)
        with patched(me, "_school_files", lambda: []):
            code, said = told(build)
            ck("...and where a whole group of sources is not here either, --build refuses", code == 1
               and "canonical-sources/schools" in said and DB.read_bytes() == full)
    finally:
        DB, MANIFEST = real_db, real_manifest
        shutil.rmtree(tmp, ignore_errors=True)
    print(f"offline_index self-test: {fails} failure(s)")
    return 1 if fails else 0


# --------------------------------------------------------------------------- stats + token quantification
def _bytes_to_tokens(b: int) -> int:
    return round(b / CHARS_PER_TOKEN)


def stats() -> int:
    if not DB.exists():
        print(fix_hint("index not built"), file=sys.stderr)
        return 1
    conn = sqlite3.connect(DB)
    counts = json.loads(conn.execute("SELECT value FROM idx_meta WHERE key='counts'").fetchone()[0])
    conn.close()
    # corpus sizes (what the model would otherwise have to ingest)
    def dsize(*paths):
        t = 0
        for p in paths:
            if p.is_dir():
                t += sum(f.stat().st_size for f in p.glob("**/*.json"))
            elif p.exists():
                t += p.stat().st_size
        return t
    corpora = {
        "standards": dsize(STD_DATA),
        "courses": dsize(COURSES),
        "schools": dsize(*[p for p in SCHOOLS.glob("*/schools.json")]),
        "toolkit_resources": dsize(TOOLKITS),
        "data_sources": dsize(DSOURCES),
    }
    print(json.dumps({"db": str(DB.relative_to(ROOT)), "rows": counts}, indent=2))
    print("\nTOKEN-SAVINGS (corpus you DON'T load vs a typical lookup):")
    print(f"  {'dataset':18} {'rows':>6} {'corpus_KB':>10} {'corpus_tokens':>14} {'typical_lookup_tokens':>22} {'reduction':>10}")
    tot_corpus = 0
    for k in counts:
        b = corpora.get(k, 0); tot_corpus += b
        ctok = _bytes_to_tokens(b)
        lookup = 250  # a typical 5-row result ~ 250 tokens
        red = (1 - lookup / ctok) * 100 if ctok else 0
        print(f"  {k:18} {counts[k]:>6} {b/1024:>10.1f} {ctok:>14,} {lookup:>22,} {red:>9.1f}%")
    print(f"  {'-'*18}")
    print(f"  whole corpus tokens ≈ {_bytes_to_tokens(tot_corpus):,}  ·  a lookup returns ≈250 → "
          f"~{(1-250/_bytes_to_tokens(tot_corpus))*100:.2f}% reduction per reference need")
    fine, line = freshness()
    print(f"\nfreshness: {line if fine or line == OLD_DB else 'STALE — ' + line} (vs {MANIFEST_REL})")
    return 0


def main(argv) -> int:
    ap = argparse.ArgumentParser(description="Unified offline index — zero-token reference lookups")
    ap.add_argument("--build", action="store_true")
    ap.add_argument("--drop-missing", action="store_true",
                    help="with --build: go ahead although files the manifest lists are missing, and drop their data")
    ap.add_argument("--stats", action="store_true")
    ap.add_argument("--verify", action="store_true",
                    help="check the index sources against index-manifest.json; exit 1 if stale")
    ap.add_argument("--course"); ap.add_argument("--school"); ap.add_argument("--standards")
    ap.add_argument("--private", help="search private/independent schools (AISF, etc.)")
    ap.add_argument("--resource", help="toolkit resource links for a standard code")
    ap.add_argument("--source", help="search the data-source endpoint index")
    ap.add_argument("--district", help="with --school: 48, Orange or ocps"); ap.add_argument("--grade"); ap.add_argument("--subject")
    ap.add_argument("--limit", type=int, default=10)
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--self-test", action="store_true",
                    help="offline checks of the out-of-date-index rebuild (temp folder only)")
    a = ap.parse_args(argv)

    if a.self_test:
        return self_test()
    if a.build:
        return build(drop_missing=a.drop_missing)
    if a.verify:
        return verify(as_json=a.json)
    if a.stats:
        return stats()
    ensure_current()        # after an update, never answer from an index older than the data
    rows, label, total = None, "", 0
    try:
        if a.course is not None:
            rows = _q("courses", ["course_number", "title"], a.course, [], a.limit); label = "courses"
        elif a.school is not None:
            rows, total = search_schools(a.school, a.district, max(1, a.limit)); label = "schools"
        elif a.private is not None:
            rows = _q("private_schools", ["school_name", "head"], a.private, [], 100000); label = "private_schools"
            rows, total = rows[:max(1, a.limit)], len(rows)
            if a.district:
                print("(--district does not apply to the private-school directory)", file=sys.stderr)
        elif a.standards is not None:
            filt = [(c, v) for c, v in [("subject", a.subject), ("grade", a.grade)] if v]
            # `detail` is searched but not returned: a hit inside a clarification should surface the
            # standard, while the row still shows the benchmark sentence.
            rows = _q("standards", ["code", "statement", "detail"], a.standards, filt, a.limit)
            # `detail` is SEARCHED but not RETURNED. A hit inside a clarification must still surface
            # its standard, but echoing the clarification back would blow the low-token budget that
            # is this index's entire reason to exist (~100-350 tokens per query).
            rows = [{k: v for k, v in r.items() if k != "detail"} for r in rows]
            label = "standards"
        elif a.resource is not None:
            rows = _q("toolkit_resources", ["standard"], a.resource, [], a.limit); label = "toolkit_resources"
        elif a.source is not None:
            rows = _q("data_sources", ["id", "label", "category"], a.source, [], a.limit); label = "data_sources"
        else:
            ap.print_help(); return 0
    except (FileNotFoundError, ValueError) as e:
        print(str(e), file=sys.stderr); return 1
    more = max(0, total - len(rows))
    if a.json:
        print(json.dumps({"index": label, "count": len(rows), **({"more": more} if more else {}), "results": rows,
                          "advisory": "verify standards/courses on CPALMS"}, indent=2))
    else:
        print(f"{max(total, len(rows))} {label} match(es)" + (f", the first {len(rows)} shown. " + ("Add --district, type" if label == "schools"
              else "Type") + " more of the name, or raise --limit" if more else "") + ":")
        for r in rows:
            # An id_note must arrive whole: "reopened as ..." cut short is worse than no note.
            print("  " + "  ".join(f"{k}={v}" for k, v in r.items() if v)[:480 if label == "schools" else 200])
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
