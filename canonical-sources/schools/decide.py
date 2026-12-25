#!/usr/bin/env python3
"""decide - build one decision record for a contested school (school-decisions.json).

Use it when sources disagree about a school's state ID, name or status, or when several official
schools fit one entry. A person decides; this puts the decision, the reason and the reading that was
not chosen into the shape of shared/context/decision.schema.json, so nobody has to guess later.
Policy: shared/context/minority-report.md. Ranks: the `school_identity` claim type in
shared/context/source-roles.json.

  import decide
  rec = decide.record("49", "Example School", claim="Which state ID is 'Example School'?",
                      chosen="490001.", because="the federal list for 2020 has 49-0001 under this name",
                      reviewed="2026-12-24", sources=["FLDOE School Verification Report, 2026-12-24"],
                      others=[("district_site", "490002, per the district directory", "high", "www.example.org, read 2026-12-24")])

then append `rec` to "decisions" in school-decisions.json, set the entry's `decision_id` to
rec["decision_id"], and run: python3 canonical-sources/schools/schools.py --check
A different decision is a new record with a new id; what happens to an entry later is added to its record, with the date. Stdlib only.
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "shared"))

SCOPE = {"fldoe_msid": "state", "nces_ccd": "national", "district_site": "district"}


def record(district_number: str, name: str, *, claim: str, chosen: str, because: str, reviewed: str,
           sources: list, others=(), readings=(), open_questions=(), confidence: str = "high",
           source: str = "fldoe_msid", ask: bool = False) -> dict:
    """One decision record.

    because    what decided it, in plain words. Always a person's reason, never "the highest rank".
    sources    everything the decision rests on, with the day each was read.
    others     what a DIFFERENT source says: (source, text, how much it would change: high / medium /
               low, citation). These go through the repo's resolver, which ranks the sources; a
               decision for the lower-ranked source is refused.
    readings   another reading of the SAME evidence: (text, why the two cannot be merged).
    open_questions  what is still unknown: (statement, who or what would settle it, effect if wrong).
    ask        an office or a person outside this repo has to answer before this is settled."""
    from context import sot_resolver
    cands = [{"interpretation": chosen, "source": source, "scope": SCOPE.get(source), "source_id": sources[0],
              "confidence": confidence, "verified": True}]
    for src, text, weight, cite in others:
        if src == source:
            raise ValueError(f"{name}: {src} cannot disagree with itself; use `readings`")
        cands.append({"interpretation": text, "source": src, "scope": SCOPE.get(src), "source_id": cite, "materiality": weight})
    rec = sot_resolver.resolve(claim, "school_identity", cands)
    if rec["decision_log"]["chosen_interpretation"] != chosen:
        raise ValueError(f"{name}: a higher-ranked source says otherwise: {rec['decision_log']['chosen_interpretation']}")
    log = rec["decision_log"]
    log["why_it_won"] = because[:1].upper() + because[1:].rstrip(".") + "." + (
        f" By source: {log['winning_source']} outranks {', '.join(sorted({o[0] for o in others}))} for this claim type."
        if others else "")
    log["supporting_source_ids"] = list(sources)
    rec["decision_id"] = f"dec-school-{district_number}-" + re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
    rec["failed_to_merge"] = [{"interpretation_a": chosen, "interpretation_b": text, "why_not_mergeable": why}
                              for text, why in readings]
    rec["residual_uncertainty"] = [{"statement": q, "what_would_resolve_it": how, "impact_if_wrong": impact}
                                   for q, how, impact in open_questions]
    rec["minority_report_required"] = bool(rec["conflicts"] or rec["failed_to_merge"])
    rec["escalate"] = ask
    rec["resolved_by"] = f"maintainer review, {reviewed}; sources ranked by shared/context/sot_resolver.py"
    return rec
