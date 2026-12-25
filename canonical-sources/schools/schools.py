#!/usr/bin/env python3
"""Schools + programs index (offline, stdlib) — RFC-F001 V2 workstream C.

Loads district school/program indexes from canonical-sources/schools/<district>/schools.json and answers questions
about them: list/filter schools (by level, type, status), find magnet/choice programs, look up a school
by MSID or name, and surface what's stale. Public NON-PII data only — the authoritative school list is
the FLDOE MSID file; magnet/choice programs come from the district site. Open/close + program changes are
monitored by the source-currency engine (canonical-sources/registries/<district>-schools.json); this engine just reads
the committed snapshot and is honest about `completeness` (seed / partial / complete).

Usage:
  python3 canonical-sources/schools/schools.py --list                          # all schools (all districts)
  python3 canonical-sources/schools/schools.py --district ocps --level MS      # filter
  python3 canonical-sources/schools/schools.py --magnet                        # schools with magnet/choice programs
  python3 canonical-sources/schools/schools.py --status closed                 # e.g. recently closed/consolidated
  python3 canonical-sources/schools/schools.py --find "high school"            # name/MSID lookup
  python3 canonical-sources/schools/schools.py --stats                         # coverage + counts (+ completeness)
  python3 canonical-sources/schools/schools.py --check                         # data integrity (CI runs this)
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import date
from pathlib import Path

HERE = Path(__file__).resolve().parent


def _districts() -> list[Path]:
    return sorted(p for p in HERE.glob("*/schools.json"))


def load(district: str | None = None) -> list[dict]:
    """Return the loaded district index dicts (optionally one district by folder name)."""
    out = []
    for path in _districts():
        if district and path.parent.name != district:
            continue
        data = json.loads(path.read_text(encoding="utf-8"))
        data["_district_key"] = path.parent.name
        data["_path"] = str(path.relative_to(HERE.parent.parent))
        out.append(data)
    return out


def schools(district: str | None = None) -> list[dict]:
    rows = []
    for idx in load(district):
        for s in idx.get("schools", []):
            s = dict(s)
            s["_district"] = idx.get("district_name")
            s["_district_key"] = idx["_district_key"]
            s["_completeness"] = idx.get("completeness", "seed")
            # Volusia's file lists programs as plain names; every reader expects objects.
            s["programs"] = [p if isinstance(p, dict) else {"program_name": str(p)} for p in s.get("programs") or []]
            rows.append(s)
    return rows


def by_msid(msid: str | None) -> dict | None:
    """The one school with this state ID. A placeholder (DDXXXX) or a blank never resolves: several
    schools share each placeholder, so the first match would be somebody else's school."""
    msid = str(msid or "").strip()
    if not re.fullmatch(r"[0-9]{6}", msid):
        return None
    hits = [s for s in schools() if s.get("msid") == msid]
    return hits[0] if len(hits) == 1 else None


def listed_in(msid: str | None) -> dict | None:
    """The entry without an ID of its own whose note lists this state ID: 480065 is one campus of
    "UCP Charter School - Orlando". Used when by_msid() finds no entry of its own."""
    msid = str(msid or "").strip()
    if not re.fullmatch(r"[0-9]{6}", msid):
        return None
    hits = [s for s in schools() if not re.fullmatch(r"[0-9]{6}", s.get("msid") or "")
            and msid in re.findall(r"\b[0-9]{6}\b", s.get("id_note") or "")]
    return hits[0] if len(hits) == 1 else None


DECISIONS = HERE / "school-decisions.json"
STATUSES = ("open", "closed", "planned", "consolidated", "renamed")


def decisions() -> list[dict]:
    """The decision records, each with its minority report (shape: shared/context/decision.schema.json)."""
    return json.loads(DECISIONS.read_text(encoding="utf-8")).get("decisions", []) if DECISIONS.exists() else []


def _misfit(x, sch: dict, at: str = "") -> list[str]:
    """Where `x` breaks a JSON schema: the keywords decision.schema.json uses, so no dependency."""
    kinds = {"object": dict, "array": list, "string": str, "boolean": bool, "null": type(None)}
    want = [sch["type"]] if isinstance(sch.get("type"), str) else sch.get("type") or []
    if want and not isinstance(x, tuple(kinds[k] for k in want)):
        return [f"{at or 'the record'} is not {' or '.join(want)}"]
    if ("enum" in sch and x not in sch["enum"]) or ("const" in sch and x != sch["const"]):
        return [f"{at} has the value {x!r}, which is not allowed"]
    out = []
    if isinstance(x, dict):
        props = sch.get("properties", {})
        out += [f"{at + '.' if at else ''}{k} is missing" for k in sch.get("required", []) if k not in x]
        if sch.get("additionalProperties") is False:
            out += [f"{k} is not a known field" for k in x if k not in props]
        for k in x:
            out += _misfit(x[k], props.get(k, {}), f"{at + '.' if at else ''}{k}")
    elif isinstance(x, list):
        for i, y in enumerate(x):
            out += _misfit(y, sch.get("items", {}), f"{at}[{i}]")
    return out


def _is_date(d) -> bool:
    try:
        return bool(re.fullmatch(r"\d{4}-\d{2}-\d{2}", d or "")) and bool(date.fromisoformat(d))
    except (TypeError, ValueError):
        return False


def check() -> list[str]:
    """Problems in the committed school data, as plain sentences; empty means clean. In June 2026,
    55 state IDs sat on two or more schools and nothing noticed."""
    problems, records, linked = [], {}, set()
    schema = json.loads((HERE.parent.parent / "shared" / "context" / "decision.schema.json").read_text(encoding="utf-8"))
    for d in decisions():
        ref = d.get("decision_id")
        if ref in records:
            problems.append(f"decision {ref} is there twice; a correction needs an id of its own")
        records[ref] = d
        problems += [f"decision {ref}: {m}" for m in _misfit(d, schema)]
        if bool(d.get("minority_report_required")) != bool(d.get("conflicts") or d.get("failed_to_merge")):
            problems.append(f"decision {ref}: minority_report_required does not match what it records")
    for idx in load():
        key, dist, seen = idx["_district_key"], str(idx.get("district_number", "")).zfill(2), {}
        for s in idx.get("schools", []):
            name, msid, ref = s.get("school_name", "?"), str(s.get("msid") or ""), s.get("decision_id")
            if re.fullmatch(r"[0-9]{6}", msid):
                if msid[:2] != dist:
                    problems.append(f"{key}: {name} has ID {msid}, which is not a district-{dist} ID")
                seen.setdefault(msid, []).append(name)
            elif msid != f"{dist}XXXX":
                problems.append(f"{key}: {name} has a malformed ID {s.get('msid')!r}")
            else:
                if not (s.get("id_note") or "").strip():
                    problems.append(f"{key}: {name} has no ID and no id_note saying why")
                if not ref:
                    problems.append(f"{key}: {name} has no ID and no decision record")
            if not isinstance(s.get("msid"), str):
                problems.append(f"{key}: {name} has an ID that is not text ({s.get('msid')!r}); no lookup would find it")
            if s.get("status") == "open" and s.get("status_effective"):
                problems.append(f"{key}: {name} is open but has a closing date, {s['status_effective']}")
            if s.get("status") not in STATUSES:
                problems.append(f"{key}: {name} has an unknown status {s.get('status')!r}")
            if s.get("verified") and not _is_date(s["verified"]):
                problems.append(f"{key}: {name} has a verified date that does not exist: {s['verified']}")
            if s.get("status") in ("closed", "consolidated") and not _is_date(s.get("status_effective")):
                problems.append(f"{key}: {name} is {s['status']} without a valid date")
            if ref:
                linked.add(ref)
                names = [n for n in [name, s.get("school_display_name"), s.get("part_of"), *(s.get("former_names") or [])] if isinstance(n, str)]
                if ref not in records:
                    problems.append(f"{key}: {name} points to decision {ref}, which is not in {DECISIONS.name}")
                elif not any(n and n in records[ref].get("claim", "") for n in names):
                    problems.append(f"{key}: {name} points to decision {ref}, which is about another school")
        groups = [s.get("part_of") for s in idx.get("schools", []) if s.get("part_of") is not None]
        problems += [f"{key}: part_of is not text: {g!r}" for g in groups if not isinstance(g, str)]
        problems += [f"{key}: only one school is part of {g!r}; its siblings must carry the same words" for g in groups
                     if isinstance(g, str) and groups.count(g) == 1]
        problems += [f"{key}: ID {m} is on {len(names)} schools: {', '.join(names)}" for m, names in seen.items() if len(names) > 1]
        aside = idx.get("not_schools", {})
        if not isinstance(aside, dict):
            problems.append(f'{key}: not_schools must look like {{"{dist}0011": "why it is not a school yet, and when you looked"}}')
        for m, why in aside.items() if isinstance(aside, dict) else ():
            if not re.fullmatch(dist + r"[0-9]{4}", str(m)):
                problems.append(f"{key}: not_schools: {m!r} is not a district-{dist} state ID")
            elif m in seen:
                problems.append(f"{key}: not_schools: {m} is set aside and is also listed as a school; delete its line in not_schools")
            if not isinstance(why, str) or not why.strip():
                problems.append(f"{key}: not_schools: {m} needs its reason as text")
        if by_msid(f"{dist}XXXX") is not None:
            problems.append(f"{key}: the placeholder {dist}XXXX resolves to a school (it must resolve to none)")
        own = next(((m, names[0]) for m, names in seen.items() if len(names) == 1), None)
        if own and (by_msid(own[0]) or {}).get("school_name") != own[1]:
            problems.append(f"{key}: ID {own[0]} does not resolve to {own[1]}")
    for ref, d in records.items():
        chosen = d.get("decision_log", {}).get("chosen_interpretation", "")
        removed = "The entry was removed on " in chosen
        if ref not in linked and not removed and "The entry was split on " not in chosen:
            problems.append(f"decision {ref}: no school points to it, and it does not say its entry was removed or split")
        if ref in linked and removed:
            problems.append(f"decision {ref} says its entry was removed, but a school points to it")
    return problems


def _has_program(s: dict, ptypes: set[str]) -> bool:
    return any((p.get("program_type") in ptypes) for p in s.get("programs", []))


def query(district=None, level=None, type=None, status=None, magnet=False, find=None) -> list[dict]:
    rows = schools(district)
    if level:
        rows = [s for s in rows if level in (s.get("levels") or [])]
    if type:
        rows = [s for s in rows if s.get("type") == type or (type == "charter" and s.get("charter"))]   # a virtual charter is both
    if status:
        rows = [s for s in rows if s.get("status") == status]
    if magnet:
        rows = [s for s in rows if _has_program(s, {"magnet", "choice"})]
    if find:
        flat = lambda n: re.sub("['\u2019]", "", n.lower())       # "Eagles Nest" is "Eagle's Nest"
        q = flat(find)
        rows = [s for s in rows if q == s.get("msid", "") or any(
            q in flat(n) for n in [s.get("school_name", ""), s.get("school_display_name") or "",
                                     s.get("official_name") or "", s.get("part_of") or "", *(s.get("former_names") or [])])]
    return rows


def stats() -> dict:
    out = {"districts": [], "human_review_required": True}
    for idx in load():
        ss = idx.get("schools", [])
        by_status, by_level, programs = {}, {}, 0
        for s in ss:
            by_status[s.get("status", "?")] = by_status.get(s.get("status", "?"), 0) + 1
            for lv in (s.get("levels") or ["?"]):
                by_level[lv] = by_level.get(lv, 0) + 1
            programs += len(s.get("programs", []))
        out["districts"].append({
            "district": idx.get("district_name"), "key": idx["_district_key"],
            "snapshot": idx.get("snapshot"), "completeness": idx.get("completeness", "seed"),
            "schools": len(ss), "programs": programs, "by_status": by_status, "by_level": by_level,
            "note": {"seed": "SEED — populate the full index from FLDOE MSID",
                     "complete": "every open school FLDOE lists under this district's number; programs are not checked"}.get(idx.get("completeness"), "")})
    return out


def _fmt(s: dict) -> str:
    progs = ", ".join(p.get("program_name", "?") for p in s.get("programs", [])) or "-"
    extra = "".join(f"  {k}: {v}" for k, v in (("since", s.get("status") != "open" and s.get("status_effective")),
                                               ("part of", s.get("part_of")),
                                               ("also known as", "; ".join(s.get("former_names") or [])),
                                               ("note", s.get("id_note"))) if v)
    return f"{s.get('msid','?'):8} [{s.get('status','?'):12}] {s.get('school_name','?')}  ({'/'.join(s.get('levels') or [])})  programs: {progs}{extra}"


def main(argv) -> int:
    ap = argparse.ArgumentParser(description="Query the schools + programs index (offline, public non-PII).")
    ap.add_argument("--district", help="48, Orange or ocps")
    ap.add_argument("--level", choices=["PK", "ES", "MS", "HS", "combo"])
    ap.add_argument("--type")
    ap.add_argument("--status", choices=["open", "closed", "planned", "consolidated", "renamed"])
    ap.add_argument("--magnet", action="store_true", help="only schools with a magnet/choice program")
    ap.add_argument("--find", help="name substring or exact MSID")
    ap.add_argument("--list", action="store_true")
    ap.add_argument("--stats", action="store_true")
    ap.add_argument("--check", action="store_true", help="data integrity: exit 1 and list every problem")
    ap.add_argument("--json", action="store_true", help="emit JSON instead of text")
    a = ap.parse_args(argv)

    if a.district:
        sys.path.insert(0, str(HERE.parent.parent / "tools"))
        from offline_index import which_district
        folders = {str(i.get("district_number", "")): [re.sub(r"\s+(County|Public|Schools?)\b.*$", "", i.get("district_name", "")), i["_district_key"]] for i in load()}
        try:
            a.district = folders[which_district(a.district, folders)][1]
        except ValueError as e:                            # "0 school(s)" would read as a district without schools
            print(e, file=sys.stderr)
            return 1
    if not _districts():
        print(json.dumps({"status": "error", "detail": "no district indexes under canonical-sources/schools/*/schools.json"}))
        return 1
    if a.check:
        problems = check()
        print("\n".join(problems) if problems else
              f"school data OK: {len(schools())} schools in {len(_districts())} districts, "
              f"{len(decisions())} decision records.")
        return 1 if problems else 0
    if a.stats:
        print(json.dumps(stats(), indent=2, ensure_ascii=False))
        return 0
    rows = query(a.district, a.level, a.type, a.status, a.magnet, a.find)
    if a.json:
        print(json.dumps({"count": len(rows), "schools": rows, "human_review_required": True}, indent=2, ensure_ascii=False))
    else:
        for s in rows:
            print(_fmt(s))
        print(f"\n{len(rows)} school(s).  (--stats says how complete each district's list of schools is; programs are not checked)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
