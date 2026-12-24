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
import sqlite3
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DB = ROOT / "canonical-sources" / "index" / "offline.db"
MANIFEST = ROOT / "canonical-sources" / "index" / "index-manifest.json"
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


def write_manifest(counts: dict) -> None:
    """Commit-tracked source-fingerprint for the gitignored offline.db (see module docstring).
    Deliberately contains ONLY source-derived, environment-independent data — the per-file sha256s
    and the (deterministic) row counts — and NOT the build timestamp or the fts5/like engine (both
    live in the db's idx_meta). That keeps the committed manifest stable: it changes if and only if a
    source's content changes, so a rebuild with no source change produces no diff and its git history
    means exactly "the index inputs changed here."""
    # POSIX-style keys (forward slashes) so a manifest built on Windows and verified on Linux/CI
    # (or vice-versa) compares equal — str(relative_to) would emit backslashes on Windows and make
    # every path read as changed.
    sources = {p.relative_to(ROOT).as_posix(): {"sha256": _sha256(p), "bytes": p.stat().st_size}
               for p in source_files()}
    MANIFEST.write_text(json.dumps({
        "_comment": "Source-fingerprint manifest for the gitignored offline.db. Written by "
                    "tools/offline_index.py --build; enforced by tools/sync_check.py and "
                    "offline_index.py --verify. If a listed source's sha256 no longer matches, the "
                    "index is STALE — run `python3 tools/offline_index.py --build` and commit this "
                    "file. Contains only source hashes + deterministic counts (no timestamp/engine) "
                    "so it changes iff a source changes. Nothing fabricated.",
        "artifact": DB.relative_to(ROOT).as_posix(),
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
                "current": [], "reason": "manifest missing (committed baseline absent) — "
                "restore it or run `--build` && commit index-manifest.json"}
    try:
        man = json.loads(MANIFEST.read_text(encoding="utf-8"))
    except Exception as e:
        return {"built": False, "stale": True, "changed": [], "added": [], "removed": [],
                "current": [], "reason": f"manifest unreadable ({e.__class__.__name__}) — "
                "run `--build` && commit index-manifest.json"}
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


def _fingerprint(files: dict) -> str:
    """One hash over {source path: sha256} and over this builder: new data or a new index layout
    both make an existing db out of date."""
    try:
        builder = _sha256(Path(__file__))
    except OSError:                       # a compiled copy has no .py beside it
        builder = "compiled"
    h = hashlib.sha256(builder.encode("ascii") + b"\n")
    for rel in sorted(files):
        h.update(f"{rel}\0{files[rel]}\n".encode("utf-8"))
    return h.hexdigest()


OLD_DB = ("sources match the manifest, but offline.db was built from OLDER data — run --build "
          "(a lookup, or the tool server at start-up, rebuilds it by itself).")


def fingerprint() -> str:
    """What a db built right now, from the source files on disk, would record."""
    return _fingerprint({p.relative_to(ROOT).as_posix(): _sha256(p) for p in source_files()})


def packaged(man: dict | None = None) -> bool:
    """A shipped copy (Desktop bundle, teacher pack): it carries the db and the manifest but not all
    of the sources, and it is not a git checkout. Nothing can be rebuilt there."""
    man = man or read_manifest() or {}
    return not (ROOT / ".git").exists() and any(not (ROOT / rel).exists() for rel in man.get("sources", {}))


def db_current() -> bool | None:
    """Was offline.db built from the data beside it? In a checkout that is the source files on disk;
    in a packaged copy it is the manifest that shipped with it. A db that cannot be read (cut short,
    damaged) counts as not current. None = cannot tell: no db, a db another program has locked, or a
    source file that cannot be read."""
    if not DB.exists():
        return None
    man = read_manifest()
    try:
        want = (_fingerprint({rel: x.get("sha256", "") for rel, x in man["sources"].items()})
                if packaged(man) else fingerprint())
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
    the old data while --verify said "fresh". Builds beside the db and swaps it in, so a reader sees
    the old index or the new one, never half of one. Returns True if it rebuilt. Never raises,
    whatever goes wrong: an old answer with a warning beats no answer."""
    fresh = DB.with_name(f"offline.new.{os.getpid()}.db")       # two rebuilds at once never share a file
    try:
        if db_current() is not False:
            return False
        if packaged():
            print("[offline_index] this copy's index does not match the data it shipped with; "
                  "install it again.", file=sys.stderr)
            return False
        for left in DB.parent.glob("offline.new.*.db"):         # a rebuild that was killed
            if time.time() - left.stat().st_mtime > 600:
                left.unlink(missing_ok=True)
        import contextlib
        with contextlib.redirect_stdout(sys.stderr):          # stdout may be a protocol wire
            build(fresh)
        os.replace(fresh, DB)
        print("[offline_index] the index was older than the data; rebuilt it.", file=sys.stderr)
        return True
    except Exception as exc:
        print(f"[offline_index] the index is older than the data and could not be rebuilt "
              f"({exc.__class__.__name__}: {exc}); run: python3 tools/offline_index.py --build", file=sys.stderr)
        return False
    finally:
        try:
            fresh.unlink(missing_ok=True)
        except OSError:
            pass


def verify(as_json: bool = False) -> int:
    rep = drift_report()
    old_db = db_current() is False
    if as_json:
        print(json.dumps({**rep, "db_current": db_current()}, indent=2))
    elif rep.get("reason"):
        print(f"index freshness: {rep['reason']}")
    elif rep["stale"]:
        print("index STALE vs canonical-sources/index/index-manifest.json — run --build && commit:")
        for k in ("changed", "added", "removed"):
            if rep[k]:
                print(f"  {k}: {', '.join(rep[k])}")
    elif old_db:
        print(OLD_DB)
    else:
        note = "" if DB.exists() else "  (note: sources match, but offline.db is not built here — run --build)"
        print("index fresh — all sources match the manifest." + note)
    return 1 if (rep.get("stale") or old_db) else 0


# --------------------------------------------------------------------------- build
def build(target: Path | None = None) -> int:
    """Build the index into offline.db and write the manifest. With `target`, build the same index
    into that file and leave the manifest alone: an automatic rebuild (ensure_current) must never
    touch a committed file."""
    db = target or DB
    db.parent.mkdir(parents=True, exist_ok=True)
    db.unlink(missing_ok=True)
    conn = sqlite3.connect(db)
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
        # `status` carries its date ("closed 2026-06-30"). `aka` holds display, official and former names
        # and IS searched, so "Cypress Park" finds Sally Ride Elementary. `id_note` is the line a teacher needs
        # when a school merged, reopened under a new ID, or covers several official IDs.
        conn.execute(f"CREATE {V} schools {using}(msid UNINDEXED, school_name, status UNINDEXED, aka, "
                     f"id_note UNINDEXED, district UNINDEXED, "
                     f"type UNINDEXED, levels UNINDEXED, grades UNINDEXED, locale, programs)" if fts else
                     "CREATE TABLE schools (msid TEXT, school_name TEXT, status TEXT, aka TEXT, id_note TEXT, district TEXT, type TEXT, levels TEXT, grades TEXT, locale TEXT, programs TEXT)")
        n = 0
        for sf in _school_files():
            doc = json.loads(sf.read_text(encoding="utf-8"))
            dnum = str(doc.get("district_number", ""))
            for s in doc.get("schools", []):
                progs = ", ".join(
                    (p.get("program_name", "") if isinstance(p, dict) else str(p))
                    for p in s.get("programs", []))
                name, status = s.get("school_name", ""), s.get("status", "") or ""
                if status != "open" and s.get("status_effective"):
                    status += " " + s["status_effective"]
                aka = "; ".join(dict.fromkeys(
                    n for n in [s.get("school_display_name"), s.get("official_name"),
                                *(s.get("former_names") or [])] if n and n != name))
                conn.execute("INSERT INTO schools VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                             (s.get("msid", ""), name, status, aka, s.get("id_note", "") or "", dnum,
                              s.get("type", ""), ",".join(s.get("levels", [])), s.get("grades", ""),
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
        conn.execute("INSERT INTO idx_meta VALUES ('fingerprint', ?)", (fingerprint(),))
        conn.commit()
    finally:
        conn.close()
    total = sum(counts.values())
    if target is not None:
        print(f"Built {db.name} [{engine}] — {total} rows: {counts}")
        return 0
    # commit-tracked fingerprint of exactly what we just indexed (the freshness baseline)
    write_manifest(counts)
    print(f"Built {DB.relative_to(ROOT)} [{engine}] — {total} rows: {counts}; "
          f"wrote {MANIFEST.relative_to(ROOT)}")
    return 0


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
        raise FileNotFoundError("index not built — run: python3 tools/offline_index.py --build")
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
            import re as _re
            # PREFIX match (token*) so "fraction" also matches "fractions"/"fractional" — FTS5
            # unicode61 does not stem, and exact-token match silently misses inflected forms.
            match = " ".join(f'"{t}"*' for t in _re.findall(r"[A-Za-z0-9.]+", text))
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


def compact_schools(rows: list[dict]) -> list[dict]:
    """Drop `aka` and `id_note` when empty (nearly always), so an ordinary school row stays short."""
    return [{k: v for k, v in r.items() if v or k not in ("aka", "id_note")} for r in rows]


def self_test() -> int:
    """Offline. Builds the real corpus twice into a temp folder; touches nothing in the repo."""
    import shutil
    import tempfile
    global DB, MANIFEST, ROOT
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

    real_db, real_manifest, real_root = DB, MANIFEST, ROOT
    tmp = Path(tempfile.mkdtemp(prefix="index-st-"))
    try:
        DB = tmp / "db" / "offline.db"
        MANIFEST = tmp / "index-manifest.json"        # lists what is on disk here, so this also runs in a packaged copy
        MANIFEST.write_text(json.dumps({"sources": {p.relative_to(ROOT).as_posix(): {"sha256": _sha256(p)}
                                                    for p in source_files()}}), encoding="utf-8")
        before = MANIFEST.read_bytes()
        ck("no db here: cannot tell, so nothing is rebuilt", db_current() is None and ensure_current() is False)
        import contextlib
        import io
        with contextlib.redirect_stdout(io.StringIO()):
            build(DB)
        ck("a build into another file is current, and does not rewrite the committed manifest",
           db_current() is True and ensure_current() is False and MANIFEST.read_bytes() == before)
        meta("UPDATE idx_meta SET value='built-from-older-data' WHERE key='fingerprint'")
        ck("an index built from older data is noticed", db_current() is False)

        def refresh() -> tuple[bool, str, str]:
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                did = ensure_current()
            return did, out.getvalue(), err.getvalue()

        old_bytes, real_replace = DB.read_bytes(), os.replace

        def refuse(*_a):
            raise PermissionError("in use")
        os.replace = refuse
        try:
            did, out, err = refresh()
        finally:
            os.replace = real_replace
        ck("a rebuild that fails raises nothing, keeps the old index, says so, and leaves no file behind",
           not did and "could not be rebuilt" in err and DB.read_bytes() == old_bytes
           and [f.name for f in DB.parent.iterdir()] == ["offline.db"])
        killed = DB.parent / "offline.new.1.db"
        killed.write_bytes(b"left by a killed rebuild")
        os.utime(killed, (time.time() - 3600,) * 2)
        did, out, err = refresh()
        ck("...and rebuilt on the next lookup: the manifest untouched, a killed rebuild's file cleared away",
           did and db_current() is True and [f.name for f in DB.parent.iterdir()] == ["offline.db"]
           and MANIFEST.read_bytes() == before)
        ck("a rebuild writes nothing to stdout (it can be the tool server's protocol wire)", out == "" and err)
        meta("DELETE FROM idx_meta WHERE key='fingerprint'")
        ck("an index from before this check existed counts as out of date", db_current() is False)
        DB.write_bytes(b"cut short")
        ck("an index that cannot be read (cut short, damaged) is rebuilt too",
           db_current() is False and refresh()[0] and db_current() is True)
        same_data, real_sha = fingerprint(), _sha256
        globals()["_sha256"] = lambda p: "another builder" if p == Path(__file__) else real_sha(p)
        try:
            ck("a changed index builder counts as out of date even when no data changed",
               fingerprint() != same_data and db_current() is False)
        finally:
            globals()["_sha256"] = real_sha
        # A packaged copy: no .git, and the manifest lists sources that are not in it.
        man = {"sources": {"not/in/this/copy.json": {"sha256": "0", "bytes": 0}}}
        MANIFEST.write_text(json.dumps(man), encoding="utf-8")
        ROOT = tmp
        ck("a packaged copy whose index does not match its manifest says so, and is never rebuilt",
           packaged() and db_current() is False and refresh()[0] is False and "install it again" in refresh()[2])
        meta("UPDATE idx_meta SET value='" + _fingerprint({"not/in/this/copy.json": "0"}) + "' WHERE key='fingerprint'")
        ck("a packaged copy whose index matches its manifest is current", db_current() is True)
    finally:
        DB, MANIFEST, ROOT = real_db, real_manifest, real_root
        shutil.rmtree(tmp, ignore_errors=True)
    print(f"offline_index self-test: {fails} failure(s)")
    return 1 if fails else 0


# --------------------------------------------------------------------------- stats + token quantification
def _bytes_to_tokens(b: int) -> int:
    return round(b / CHARS_PER_TOKEN)


def stats() -> int:
    if not DB.exists():
        print("index not built — run --build", file=sys.stderr)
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
    rep = drift_report()
    fresh = ("no manifest (run --build)" if not rep.get("built")
             else "STALE — run --build" if rep["stale"] else OLD_DB if db_current() is False else "fresh")
    print(f"\nfreshness: {fresh} (vs {MANIFEST.relative_to(ROOT)})")
    return 0


def main(argv) -> int:
    ap = argparse.ArgumentParser(description="Unified offline index — zero-token reference lookups")
    ap.add_argument("--build", action="store_true")
    ap.add_argument("--stats", action="store_true")
    ap.add_argument("--verify", action="store_true",
                    help="check the index sources against index-manifest.json; exit 1 if stale")
    ap.add_argument("--course"); ap.add_argument("--school"); ap.add_argument("--standards")
    ap.add_argument("--private", help="search private/independent schools (AISF, etc.)")
    ap.add_argument("--resource", help="toolkit resource links for a standard code")
    ap.add_argument("--source", help="search the data-source endpoint index")
    ap.add_argument("--district"); ap.add_argument("--grade"); ap.add_argument("--subject")
    ap.add_argument("--limit", type=int, default=10)
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--self-test", action="store_true",
                    help="offline checks of the out-of-date-index rebuild (temp folder only)")
    a = ap.parse_args(argv)

    if a.self_test:
        return self_test()
    if a.build:
        return build()
    if a.verify:
        return verify(as_json=a.json)
    if a.stats:
        return stats()
    ensure_current()        # after an update, never answer from an index older than the data
    rows, label = None, ""
    try:
        if a.course is not None:
            rows = _q("courses", ["course_number", "title"], a.course, [], a.limit); label = "courses"
        elif a.school is not None:
            filt = [("district", a.district)] if a.district else []
            rows = compact_schools(_q("schools", ["school_name", "aka", "locale", "programs"],
                                      a.school, filt, a.limit)); label = "schools"
        elif a.private is not None:
            rows = _q("private_schools", ["school_name", "head"], a.private, [], a.limit); label = "private_schools"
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
    except FileNotFoundError as e:
        print(str(e), file=sys.stderr); return 1
    if a.json:
        print(json.dumps({"index": label, "count": len(rows), "results": rows,
                          "advisory": "verify standards/courses on CPALMS"}, indent=2))
    else:
        print(f"{len(rows)} {label} match(es):")
        for r in rows:
            # An id_note must arrive whole: "reopened as ..." cut short is worse than no note.
            print("  " + "  ".join(f"{k}={v}" for k, v in r.items() if v)[:480 if label == "schools" else 200])
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
