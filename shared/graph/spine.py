#!/usr/bin/env python3
"""Context-confirmation spine (offline, stdlib) — RFC-F001 V2 workstream G (LIGHT shell).

Unifies what the ecosystem knows about ONE teacher's situation into a single snapshot + a light
relationship graph, and produces a confirmation checklist (user-truth vs inference) so the teacher can
confirm/correct before any of it drives behavior. This is the *light* spine the plan calls for — it
composes the existing engines (teacher-profile F4, schools F3, staff F5, context) — NOT the full
knowledge-graph + national-scaling engine, which stays a later vision.

Honest by construction: every node/edge carries provenance + confidence; teacher-stated outranks
crawled/inferred; unresolved links are gaps, not guesses; human_review_required stays true.

Usage:
  python3 shared/graph/spine.py --snapshot                 # unified situation snapshot (JSON)
  python3 shared/graph/spine.py --graph                    # nodes + edges (light relationship graph)
  python3 shared/graph/spine.py --confirm                  # confirmation checklist (what to verify)
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "shared"))
sys.path.insert(0, str(ROOT / "canonical-sources" / "schools"))
sys.path.insert(0, str(ROOT / "shared" / "staff"))

PROFILE_LOCAL = ROOT / "shared" / "context" / "profiles" / "teacher.local.json"
PROFILE_EXAMPLE = ROOT / "shared" / "context" / "profiles" / "teacher.example.json"


def _load_profile() -> tuple[dict, str]:
    path = PROFILE_LOCAL if PROFILE_LOCAL.exists() else PROFILE_EXAMPLE
    return json.loads(path.read_text(encoding="utf-8")), str(path.relative_to(ROOT))


def _listed(district: str | None = None) -> list[dict]:
    """The schools on the list, of one district or of all. A teacher pack ships the finished search index but not the
    school files: there they come from the index."""
    try:
        import schools  # type: ignore
        return schools.schools(district)
    except ImportError:
        pass
    sys.path.insert(0, str(ROOT / "tools"))
    import offline_index  # type: ignore
    out = []
    for r in offline_index._q("schools", [], "", [("district", district)] if district else [], 100000):
        status, _, since = r["status"].partition(" ")
        out.append({**r, "status": status, "status_effective": since, "_district_key": r["district"],
                    "former_names": [n for n in r["aka"].split("; ") if n], "programs": [{"program_name": p} for p in r["programs"].split("; ") if p]})
    return out


def _school_gap(msid: str | None) -> tuple[str, str]:
    """Why there is no school to show, and what to do."""
    look = 'look the school up by name: python3 tools/offline_index.py --school "<name>"'
    if not msid:
        return "no school ID is saved", look + ", and save its ID with it. A private school has none: leave it empty"
    try:
        _listed()
    except Exception:
        return "this copy has no list of schools, so the saved ID was not checked", look
    return f"{msid} is not the ID of a school on the list", look + ", and save its six-digit ID"


def _resolve_school(msid: str | None) -> dict | None:
    """A placeholder (DDXXXX) never resolves: several schools share it. An ID that only an entry's note lists (one
    campus of a school with several official IDs) resolves to that entry."""
    if not re.fullmatch(r"[0-9]{6}", str(msid or "").strip()):
        return None
    try:
        every = _listed()
    except Exception:
        return None
    msid = str(msid).strip()
    own = [s for s in every if s.get("msid") == msid]
    noted = [s for s in every if _no_id(s) and msid in re.findall(r"\b[0-9]{6}\b", s.get("id_note") or "")]
    return own[0] if len(own) == 1 else noted[0] if not own and len(noted) == 1 else None


def _no_id(school: dict) -> bool:
    return not re.fullmatch(r"[0-9]{6}", school.get("msid") or "")


_SAME = {"hs": "high", "ms": "middle", "es": "elementary", "elem": "elementary", "jr": "junior", "sr": "senior",
         "mt": "mount", "st": "saint", "street": "saint", "ft": "fort", "acad": "academy", "ctr": "center",
         "prep": "preparatory", "tech": "technical"}


def _words(name: str | None) -> list[str]:
    """The name's words in order, the way people vary them: "Boone HS" is "Boone High School", "Hunters" is
    "Hunter's", "NE Roberts" is "N.E. Roberts"."""
    n = re.sub(r"[^a-z0-9]+", " ", re.sub(r"['\u2019]", "", (name or "").lower()))
    n = re.sub(r"\b([a-z]) (?=[a-z]\b)", r"\1", n)             # runs of initials
    n = re.sub(r"\bk (\d+)\b", r"k\1", n)                      # "K-8" is "K8"
    return [_SAME.get(w, w) for w in n.split() if w not in ("school", "the", "of")]


def _names(school: dict) -> list[str]:
    return [n for n in [school.get("school_name"), school.get("school_display_name"), school.get("official_name"),
                        school.get("part_of"), *(school.get("former_names") or [])] if n]


def _others(school: dict) -> list[dict]:
    """The other open schools of this district that have an ID to save."""
    return [s for s in _listed(school.get("_district_key")) if s.get("msid") != school.get("msid")
            and s.get("status") == "open" and not _no_id(s)]


def _exactly(school: dict, saved_name: str | None) -> dict | None:
    """The one other open school that is called exactly the saved name, when this one is not: "Cornerstone Charter
    Academy" is a high school, and until December 2026 this list gave it the ID of "Cornerstone Academy Charter
    School". An old, everyday or official name of the other school counts only when no name of this one contains the
    saved name: if one does, it is a question of which (see _also), not a wrong ID."""
    mine = _words(saved_name)
    if not mine or mine in map(_words, _names(school)):
        return None
    others = _others(school)
    hits = [s for s in others if mine == _words(s.get("school_name"))]
    if not hits and not any(set(mine) <= set(_words(n)) for n in _names(school)):
        hits = [s for s in others if mine in map(_words, _names(s))]
    return hits[0] if len(hits) == 1 else None


def _campus_of(school: dict, saved_name: str | None) -> bool:
    """The saved name is a campus without an ID of its own, whose note says to use this school's ID."""
    mine = _words(saved_name)
    return any(_no_id(s) and mine in map(_words, _names(s)) and str(school.get("msid")) in (s.get("id_note") or "")
               for s in _listed(school.get("_district_key")))


def _also(school: dict, saved_name: str | None) -> list[dict]:
    """The other open schools of this district that the saved name fits as well as this one: "Edward W. Bok Academy"
    is short for a South and a North, and "Orange County Virtual School" is four state IDs. None when the saved
    name is this school's own."""
    mine = _words(saved_name)
    if not mine or school.get("status") != "open":
        return []
    others = _others(school)
    # An everyday or former name that another open school carries too does not tell the two apart.
    shared = {n for s in others for n in _names(s)[1:]} | {school.get("part_of")}
    if mine in map(_words, [school.get("school_name"), *(n for n in _names(school) if n not in shared)]):
        return []
    return [s for s in others if any(set(mine) <= set(_words(n)) for n in _names(s))]


def _why_it_fits(s: dict, saved_name: str | None) -> str:
    """"Orange Technical College - East Campus (485852)", plus the name that made it fit when that is not its own."""
    mine = set(_words(saved_name))
    via = "" if mine <= set(_words(s.get("school_name"))) else next(
        f", also known as {n}" for n in _names(s) if mine <= set(_words(n)))
    return f"{s.get('school_name')} ({s.get('msid')}{via})"


def _school_doubts(school: dict, saved_name: str | None, msid: str | None) -> list[str]:
    """What a teacher should look at about a saved school that does resolve. State IDs were corrected
    in December 2026, so an ID saved before that can now belong to a differently named school."""
    if msid != school.get("msid"):
        # Known only from an entry's note: one of several official IDs, some of them closed, or an ID this
        # entry had before another one turned out to fit as well. The note says which; the teacher decides.
        return [f"{msid} is one of several state IDs for {school.get('school_name')}. {school.get('id_note', '')}"]
    out = []
    mine, other = set(_words(saved_name)), _exactly(school, saved_name)
    if _campus_of(school, saved_name):
        pass                                               # saved the way the campus's note says
    elif other:
        out.append(f"the saved ID belongs to {school.get('school_name')}; {other['school_name']} is listed with "
                   f"the ID {other['msid']}")
        # The saved name can also be short for the saved school ("Orange Technical College" for its West Campus): say how to keep the ID.
        if school.get("status") == "open" and any(mine <= set(_words(n)) for n in _names(school)):
            out[-1] += f". If the saved ID is right, save the school as {school.get('school_name')!r} and this goes away; if not, save {other['msid']}"
    elif mine and not any(mine <= set(_words(n)) or set(_words(n)) <= mine for n in _names(school)):
        out.append(f"the saved ID belongs to {school.get('school_name')}, and the profile says {saved_name}")
    elif also := _also(school, saved_name):
        out.append(f"{saved_name} fits more than one school here. The saved ID is {school.get('school_name')}; the others are "
                   + ", ".join(_why_it_fits(s, saved_name) for s in also[:8]) + (f" and {len(also) - 8} more" if len(also) > 8 else "")
                   + f". If the saved ID is right, save the school as {school.get('school_name')!r} and this goes away; if not, "
                   "save the right one")
    if school.get("status") not in (None, "open"):
        out.append(f"{school.get('school_name')} is {school.get('status')}"
                   + (f" since {school['status_effective']}" if school.get("status_effective") else "")
                   + (f". {school['id_note']}" if school.get("id_note") else ""))
    return out


def _resolve_handoffs(profile: dict) -> list[dict]:
    try:
        import staff  # type: ignore
        store, src = staff.load_store()
    except Exception:
        store, src = {"staff": []}, "unavailable"
    out = []
    for h in profile.get("handoffs", []):
        role = h.get("counterparty_role")
        people = [p for p in store.get("staff", []) if p.get("role") == role]
        out.append({"what": h.get("what"), "direction": h.get("direction"), "counterparty_role": role,
                    "resolved": [{"display_name": p.get("display_name"), "authorized": p.get("authorized")} for p in people],
                    "directory_source": src,
                    "gap": None if people else f"no '{role}' in directory"})
    return out


def snapshot() -> dict:
    profile, psrc = _load_profile()
    teacher = profile.get("teacher", {})
    school = _resolve_school(teacher.get("school_msid"))
    handoffs = _resolve_handoffs(profile)
    roles = profile.get("roles", [])
    # Confidence rollup: teacher-stated facts are high; unresolved/crawled lower the floor.
    floor = "high"
    if any(r.get("provenance") not in ("teacher_stated", None) for r in roles):
        floor = "medium"
    if any(h["gap"] for h in handoffs):
        floor = "medium" if floor == "high" else floor
    return {
        "engine": "context-spine", "mode": "light_shell",
        "profile_source": psrc,
        "teacher": {"display_name": teacher.get("display_name"), "district": teacher.get("district"),
                    "school_msid": teacher.get("school_msid")},
        "school": ({"msid": school.get("msid"), "name": school.get("school_name"),
                    "status": school.get("status"),
                    "doubts": _school_doubts(school, teacher.get("school_name"), str(teacher.get("school_msid")).strip()),
                    "programs": [p.get("program_name") for p in school.get("programs", [])]}
                   if school else dict(zip(("resolved", "gap", "action"), (False, *_school_gap(teacher.get("school_msid")))))),
        "roles": [{"role": r.get("role"), "primary": r.get("primary", False),
                   "provenance": r.get("provenance"), "confidence": r.get("confidence")} for r in roles],
        "handoffs": handoffs,
        "preferences": profile.get("preferences", {}),
        "confidence_floor": floor,
        "human_review_required": True,
    }


def graph(snap: dict | None = None) -> dict:
    snap = snap or snapshot()
    nodes, edges = [], []
    t = snap["teacher"]["display_name"] or "teacher"
    nodes.append({"id": f"teacher:{t}", "type": "teacher", "label": t})
    if snap["school"].get("name"):
        sid = f"school:{snap['school']['msid']}"
        nodes.append({"id": sid, "type": "school", "label": snap["school"]["name"]})
        edges.append({"from": f"teacher:{t}", "rel": "works_at", "to": sid})
        for prog in snap["school"].get("programs", []):
            pid = f"program:{prog}"
            nodes.append({"id": pid, "type": "program", "label": prog})
            edges.append({"from": sid, "rel": "offers", "to": pid})
    for r in snap["roles"]:
        rid = f"role:{r['role']}"
        nodes.append({"id": rid, "type": "role", "label": r["role"], "confidence": r.get("confidence")})
        edges.append({"from": f"teacher:{t}", "rel": "has_role", "to": rid})
    for h in snap["handoffs"]:
        cid = f"role:{h['counterparty_role']}"
        nodes.append({"id": cid, "type": "counterparty_role", "label": h["counterparty_role"]})
        edges.append({"from": f"teacher:{t}", "rel": f"hands_off_{h['direction']}", "to": cid,
                      "what": h["what"], "resolved": bool(h["resolved"]), "gap": h["gap"]})
        for p in h["resolved"]:
            nid = f"person:{p['display_name']}"
            nodes.append({"id": nid, "type": "person", "label": p["display_name"], "authorized": p.get("authorized")})
            edges.append({"from": cid, "rel": "filled_by", "to": nid})
    # de-dup nodes by id
    seen, uniq = set(), []
    for n in nodes:
        if n["id"] not in seen:
            seen.add(n["id"]); uniq.append(n)
    return {"nodes": uniq, "edges": edges, "node_count": len(uniq), "edge_count": len(edges),
            "human_review_required": True}


def confirmation_checklist(snap: dict | None = None) -> dict:
    """What the teacher should confirm/correct: anything not teacher_stated/high, or an unresolved link."""
    snap = snap or snapshot()
    items = []
    for r in snap["roles"]:
        if r.get("provenance") != "teacher_stated" or r.get("confidence") != "high":
            items.append({"field": f"role: {r['role']}", "why": f"provenance={r.get('provenance')} "
                          f"confidence={r.get('confidence')}", "action": "confirm or correct"})
    if not snap["school"].get("name"):
        items.append({"field": "school", "why": snap["school"].get("gap", "unresolved"),
                      "action": snap["school"].get("action", "")})
    items += [{"field": "school", "why": why, "action": "look the school up again and confirm it"}
              for why in snap["school"].get("doubts") or []]
    for h in snap["handoffs"]:
        if h["gap"]:
            items.append({"field": f"handoff: {h['what']} -> {h['counterparty_role']}", "why": h["gap"],
                          "action": "provide the person (authorized source) or confirm role-only"})
    return {"profile_source": snap["profile_source"], "to_confirm": items, "count": len(items),
            "note": "teacher-stated facts need no confirmation; this lists inferences + unresolved links",
            "human_review_required": True}


def self_test() -> int:
    """Offline: the saved-school check, on made-up schools and on every real one."""
    fails = 0

    def ck(name: str, msid: str, saved: str, *want: str, also: str = "") -> None:
        """`want`: words the first doubt must contain; none = no doubt at all. `also`: words of a second one."""
        nonlocal fails
        school = _resolve_school(msid)
        got = _school_doubts(school, saved, msid) if school else ["unresolved"]
        ok = len(got) == 1 + bool(also) and all(w in got[0] for w in want) and also in got[-1] if want else got == []
        fails += not ok
        print(("PASS " if ok else "FAIL ") + name + ("" if ok else f": {got}"))

    import schools  # type: ignore
    # Made-up schools, so that no change in Florida's list can fail these: each stands for a real case.
    made_up = [{"_district_key": "x", "status": "open", "programs": [], **x} for x in (
        {"msid": "999001", "school_name": "Walter R. Dune High School"},
        {"msid": "999002", "school_name": "Fisher's Creek Elementary School"},
        {"msid": "999003", "school_name": "Dr. N.E. Marsh Elementary School"},
        {"msid": "999004", "school_name": "Ivey Lane K-8"},
        {"msid": "999005", "school_name": "Garden Street Elementary School"},
        {"msid": "999006", "school_name": "Bright Lakes Academy"},                              # had the ID of the next one's K-8
        {"msid": "999007", "school_name": "Bright Lakes Academy Preparatory High School"},
        {"msid": "999008", "school_name": "Keystone Academy Charter School"},                   # the same words, another school
        {"msid": "999009", "school_name": "Keystone Charter Academy"},
        {"msid": "999010", "school_name": "Bay Elementary School"},
        {"msid": "999011", "school_name": "Bay High School"},
        {"msid": "999012", "school_name": "Fern Woods Elementary School", "status": "closed", "status_effective": "2026-06-30"},
        {"msid": "999013", "school_name": "Citrus Center STEAM Academy", "former_names": ["Citrus Center Elementary School"]},
        {"msid": "999014", "school_name": "Citrus Center Elementary School"},                   # took over that name
        {"msid": "99XXXX", "school_name": "Two Sites Academy", "id_note": "Two IDs: 999097 North, 999096 South, closed."},
        {"msid": "99XXXX", "school_name": "Bay High 9th Grade Center", "id_note": "A campus of Bay High (999011)."},
        {"msid": "99XXXX", "school_name": "Tide Lab (Marine Science Incubator)", "id_note": "A program at Bay High's 9th Grade Center (Bay High is 999011)."},
        {"msid": "999091", "school_name": "Zeta Online Franchise", "part_of": "Zeta Online School"},
        {"msid": "999092", "school_name": "Zeta Online Course Offerings", "part_of": "Zeta Online School"},
        {"msid": "999093", "school_name": "Zeta Online Program", "part_of": "Zeta Online School", "status": "closed", "status_effective": "2025-07-01"},
        {"msid": "999094", "school_name": "Quill Academy North", "former_names": ["Quill Academy of Dunes"]},
        {"msid": "999095", "school_name": "Quill Academy South", "official_name": "QUILL ACADEMY", "former_names": ["Quill Academy of Dunes"]},
        {"msid": "999090", "school_name": "Quill Park High School"},
        {"msid": "999088", "school_name": "Trade College"},
        {"msid": "999089", "school_name": "Trade College East", "former_names": ["Trade College - Quill Park Campus"]})]
    real = schools.schools
    every = real()
    noisy = [s["school_name"] for s in every if s.get("status") == "open" and not _no_id(s) for schools.schools in
             [lambda district=None: [x for x in every if district in (None, x["_district_key"])]] if _school_doubts(s, s["school_name"], s["msid"])]
    fails += bool(noisy)
    print(("PASS " if not noisy else "FAIL ") + "every open school on the real list: nothing to confirm under its own name" + (f": {noisy}" if noisy else ""))
    schools.schools = lambda district=None: made_up
    try:
        ck("the right school: nothing to confirm", "999001", "Walter R. Dune High School")
        ck("...nor under the short name people use", "999001", "Dune HS")
        ck("...nor with other punctuation", "999002", "Fishers Creek Elementary")
        ck("...nor with initials written together", "999003", "NE Marsh Elementary")
        ck("...nor with K8 for K-8", "999004", "Ivey Lane K8")
        ck("...nor with St., Prep or Tech", "999005", "Garden St. Elementary")
        ck("a school whose old ID is a namesake's now is flagged, with its own ID", "999006", "Bright Lakes Academy Preparatory High School",
           "belongs to Bright Lakes Academy;", "999007")
        ck("...also when the two names have the same words", "999008", "Keystone Charter Academy", "belongs to", "Keystone Charter Academy is listed with the ID 999009",
           "if not, save 999009")
        ck("a short name that is another campus's full name: the right ID is named, and so is the way to keep the saved one", "999089", "Trade College",
           "belongs to Trade College East; Trade College is listed with the ID 999088", "save the school as 'Trade College East' and this goes away")
        ck("...and that settles it", "999089", "Trade College East")
        ck("...but the namesake itself is not", "999009", "Keystone Charter Academy")
        ck("...also when the saved ID's school has closed", "999012", "Bay High School", "belongs to Fern Woods", "999011", also="closed since 2026-06-30")
        ck("...and under a name no school has exactly", "999010", "Bay Senior High School", "the profile says Bay Senior")
        ck("an ID that is another school's now is flagged", "999010", "Bay High School", "belongs to Bay Elementary")
        ck("...also when the saved name is a short one", "999010", "Bay HS", "belongs to Bay Elementary")
        ck("a closed school is flagged, with the date", "999012", "Fern Woods Elementary School", "closed since 2026-06-30")
        ck("a placeholder never resolves", "99XXXX", "Two Sites Academy", "unresolved")
        ck("a former name that a new school has taken over is still this school's too", "999013", "Citrus Center Elementary School")
        ck("an ID known only from an entry's note: the note is read out", "999096", "Two Sites Academy", "one of several", "South, closed")
        ck("a campus without an ID, saved with the ID its note gives: nothing to confirm", "999011", "Bay High 9th Grade Center")
        ck("...also a program there with a name of its own", "999011", "Tide Lab (Marine Science Incubator)")
        ck("...but not with another school's ID", "999010", "Tide Lab (Marine Science Incubator)", "belongs to Bay Elementary", "the profile says Tide Lab")
        ck("...and it is never offered as a school to save", "999011", "Bay", "fits more than one", "others are Bay Elementary School (999010).")
        ck("a name shared by several IDs: which one? The closed one is not offered", "999091", "Zeta Online School",
           "fits more than one", "others are Zeta Online Course Offerings (999092).", "save the school as 'Zeta Online Franchise'")
        ck("...but not once the ID's own name is saved", "999091", "Zeta Online Franchise")
        ck("...nor under a short form of it", "999092", "Zeta Course Offerings")
        ck("a closed one says so", "999093", "Zeta Online School", "closed since 2025-07-01")
        ck("a former name two open schools share tells neither apart", "999094", "Quill Academy of Dunes", "fits more than one", "999095")
        ck("a short name that is Florida's name for the other school: which one, not 'belongs to'", "999094", "Quill Academy", "fits more than one", "South (999095)")
        ck("...but not under the school's full name", "999094", "Quill Academy North")
        ck("a school that fits by an old name: the question says which name", "999090", "Quill Park", "Trade College East (999089, also known as Trade College - Quill Park Campus)")
    finally:
        schools.schools = real

    def yes(name: str, ok: bool) -> None:
        nonlocal fails
        fails += not ok
        print(("PASS " if ok else "FAIL ") + name)
    yes("no ID saved, and an ID that no school has, are two different answers", "no school ID is saved" in _school_gap(None)[0]
        and "private school" in _school_gap("")[1] and "999999 is not the ID" in _school_gap("999999")[0])
    # A copy without the school files (a teacher pack): the finished index answers.
    path, kept = sys.path[:], sys.modules.pop("schools")
    sys.path[:] = [p for p in path if not (Path(p) / "schools.py").exists()]
    sys.path.insert(0, str(ROOT / "tools"))
    import offline_index  # type: ignore
    q = offline_index._q
    offline_index._q = lambda *a: [{"msid": x["msid"], "school_name": x["school_name"], "status": (x["status"] + " " + x.get("status_effective", "")).strip(),
        "aka": "; ".join(_names(x)[1:]), "id_note": x.get("id_note", ""), "district": "99", "programs": ""} for x in made_up]
    try:
        ck("without the school files: the right school, nothing to confirm", "999001", "Dune HS")
        ck("...a wrong ID is still flagged", "999010", "Bay High School", "belongs to Bay Elementary", "999011")
        ck("...a closed school too", "999012", "Fern Woods Elementary School", "closed since 2026-06-30")
        ck("...and a shared name", "999091", "Zeta Online School", "fits more than one", "999092")

        def none(*_a):
            raise FileNotFoundError("no index")
        offline_index._q = none
        yes("no school files and no index: it says that it did not check", _resolve_school("999001") is None and "not checked" in _school_gap("999001")[0])
    finally:
        offline_index._q = q
        sys.path[:], sys.modules["schools"] = path, kept
    print(f"spine self-test: {fails} failure(s)")
    return 1 if fails else 0


def main(argv) -> int:
    ap = argparse.ArgumentParser(description="Light context-confirmation spine (offline).")
    ap.add_argument("--snapshot", action="store_true", help="unified situation snapshot")
    ap.add_argument("--graph", action="store_true", help="light relationship graph (nodes + edges)")
    ap.add_argument("--confirm", action="store_true", help="confirmation checklist")
    ap.add_argument("--self-test", action="store_true", help="offline checks of the saved-school check")
    a = ap.parse_args(argv)
    if a.self_test:
        return self_test()
    if a.graph:
        print(json.dumps(graph(), indent=2, ensure_ascii=False))
    elif a.confirm:
        print(json.dumps(confirmation_checklist(), indent=2, ensure_ascii=False))
    else:
        print(json.dumps(snapshot(), indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
