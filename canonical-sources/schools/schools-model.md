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
  `schools.schema.json`. `completeness` is `complete` when every open school that FLDOE lists under the
  district's number is there; `msid_lookup.py --reconcile` sets it on every check. It says nothing about programs.
  `not_schools` names open IDs that a person looked up and set aside, with the reason, while Florida has not filled
  their row in; the tool takes a line out again when its ID has an entry, counts as a school or is closed.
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
- Where Florida gives one school several IDs (a virtual school's four programs, a college's three
  campuses), each ID is an entry, and `part_of` holds the everyday name. Every lookup finds them by it.
- An entry with no ID of its own (a ninth-grade campus) keeps the `DDXXXX` placeholder, and `id_note` lists the official IDs. A placeholder never
  resolves to a school (`schools.by_msid`), because several entries share each one.
- `id_evidence` says where a reviewed ID or name came from. When sources disagreed, or several
  official schools fit, `decision_id` points to the decision record and its minority report in
  `school-decisions.json` (`shared/context/minority-report.md`).

## How it stays current
Schools open and close regularly, so the index is **monitored, not assumed**: the source-currency engine
(`tools/source_currency.py` + `canonical-sources/registries/ocps-schools.json`) watches the MSID file and the OCPS
School Choice page and flags `changed / removed_404 / superseded / stale_age`. A flagged change is
**advisory + human-verified** before the index is updated. The list of schools itself is checked with
`tools/msid_lookup.py --fetch`, then `--reconcile` (`HARVESTING.md`): run it each August, when new schools open.
Programs are not part of that check; they come from district and school pages.

## Governance
- **Public, non-PII only.** Never store student data or unconsented staff PII here (staff is the separate,
  gated `shared/staff/` workstream).
- **Provenance.** Every record carries `source` + `verified` (the date it was last checked against the
  authority). Unverified seed values are labelled and must not be relied on.
- **Honest coverage.** `completeness` is computed, never typed in: `complete` means no open school of the
  district's own number was missing on the day in `authority.msid_provenance`. Programs are not covered.
