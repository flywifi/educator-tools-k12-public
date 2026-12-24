# Schools + programs index (canonical)

A district directory of **schools** and their **magnet/choice programs** — public, NON-PII reference data
the rest of the ecosystem can resolve against (a teacher profile's school, a family-communication letter's
campus, a transfer's destination). It is reference data, not a system of record.

## What's authoritative
- **School list + open/closed status:** the **FLDOE MSID** (Master School Identification) file — canonical
  for every Florida school, its district number (Orange = **48**), level, and status. MSID id = `DDSSSS`
  (2-digit district + 4-digit school).
- **Magnet/choice programs:** the **district** site (for OCPS, *School Choice*). Programs open, pause, and
  get eliminated independently of the school.

## Layout
- `canonical-sources/schools/<district>/schools.json` — the committed snapshot (e.g. `ocps/`). Validates against
  `schools.schema.json`. Carries `completeness: seed | partial | complete` so coverage is never overstated.
- `canonical-sources/schools/schools.py` — offline loader + query (list/filter by level/type/status, magnet lookup,
  MSID/name find, coverage stats), and `--check`, the integrity guard CI runs: no ID on two schools,
  every entry without an ID says why, every decision link resolves, every decision record fits the
  schema and either has its entry or says the entry was removed.
- `canonical-sources/schools/school-decisions.json` — decision records with their minority reports;
  `canonical-sources/schools/decide.py` builds one in the right shape.

## Names, status and IDs
- `school_name` is the name TOS shows. Where it differs from FLDOE's, FLDOE's is kept as
  `official_name` ("WILLIAM S MAXEY ELEMENTARY" for Maxey Elementary School), and the re-check uses
  it to tell a rename from an everyday name. `former_names` and `school_display_name` keep what
  people still call the school. Both lookups search all of these.
- `status` is `open`, `closed`, `planned`, or `consolidated` for a school that lives on inside
  another (`id_note` says where); `status_effective` is the date.
- An entry with no ID of its own (a virtual school with four official programs, a ninth-grade
  campus) keeps the `DDXXXX` placeholder, and `id_note` lists the official IDs. A placeholder never
  resolves to a school (`schools.by_msid`), because several entries share each one.
- `id_evidence` says where a reviewed ID or name came from. When sources disagreed, or several
  official schools fit, `decision_id` points to the decision record and its minority report in
  `school-decisions.json` (`shared/context/minority-report.md`).

## How it stays current
Schools open and close regularly, so the index is **monitored, not assumed**: the source-currency engine
(`tools/source_currency.py` + `canonical-sources/registries/ocps-schools.json`) watches the MSID file and the OCPS
School Choice page and flags `changed / removed_404 / superseded / stale_age`. A flagged change is
**advisory + human-verified** before the index is updated. Bulk population of the full ~200-school index
is a crawl job (`tools/standards_refresh.py` / the traversal crawler — firecrawl renders the JS OCPS
pages); the seed file here exists to exercise the engine until that runs.

## Governance
- **Public, non-PII only.** Never store student data or unconsented staff PII here (staff is the separate,
  gated `shared/staff/` workstream).
- **Provenance.** Every record carries `source` + `verified` (the date it was last checked against the
  authority). Unverified seed values are labelled and must not be relied on.
- **Honest coverage.** `completeness` + `--stats` always disclose that the seed is a sample, not the
  whole district. `human_review_required: true` on programmatic output.
