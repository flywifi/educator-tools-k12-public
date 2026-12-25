<!-- last_reviewed: 2026-12-24 | owner: tooling-maintainer -->
# tools/ — build, guard, and data tooling

Stdlib-first Python utilities for building the TOS, guarding it against drift, and maintaining the
canonical data. All are offline unless noted. Run from the repo root: `python3 tools/<name>.py`.

## Guards & CI (the drift gate)
- `sync_check.py` — **the drift guard / CI hard gate.** Asserts ecosystem invariants (synced-copy
  byte-identity, SKILL.md wiring, MAINTAINER presence, routing/atom integrity, url-provenance, offline
  index freshness, and the doc-drift guards). Exit 0 = clean, 1 = drift report.
- `metrics.py` — regenerates `docs/METRICS.md` from live evidence (skills, ledger, ontology).
  **Generated — do not hand-edit the output.**
- `registry_currency.py` / `source_currency.py` — freshness for committed registries (internal
  content-hash) and external web sources (`canonical-sources/registries/<domain>.json`, e.g.
  `macos-sources`). Citing an external URL in a maintainer-class doc requires registering it in a
  source registry or `url-provenance.json` — enforced as `sync_check.py` check 20.
- `mac_audit.py` — mac-lint: static cross-platform-safety checks (no bare-`python3` child spawns; no
  encoding-less text opens). Also enforced as `sync_check.py` check 19.
- `security_scan.py`, `tos_check.py`, `validate_outputs.py`, `validate_examples.py`,
  `validate_document.py` — governance/quality/output validators.
- `deps_preflight.py`, `doctor_env.py` — dependency + environment preflight. `deps_preflight.py
  --install <capability>` / `--install-all` installs optional capabilities into the isolated
  `.harvest-venv` (wheels-only; never system Python → no macOS/Homebrew PEP 668). **One capability opts out: `mcp_server` is `"isolated": true`** (semgrep pins `mcp<2` and a shared venv silently downgraded the SDK), so it installs into `.harvest-venv-mcp_server` and its interpreter is `--python-path mcp_server`, not the bare form. `--python-path [capability]`
  prints that venv's interpreter for a Claude Desktop MCP `command`/GUI launch.
- `mcp_tooldefs.py` — the MCP tool registry: 9 read-only tools — 8 on every leg (verified-standards search,
  course/school lookup, CPALMS resources, fabrication-blocking code verification,
  citation-mutation check, artifact rule-validation, index honesty) plus `local_capabilities`
  on the local leg (what works offline on this computer) — defined once for every
  transport. Stdlib; `--self-test` is a mutation battery; `--list` prints the surface.
- `mcp_server.py` — the LOCAL stdio MCP server over that registry (Claude Code / Claude
  Desktop). Pure stdlib — teachers install nothing. `--print-config desktop|code` emits exact
  absolute-path config fragments; stdout purity is self-tested (stdout is the wire).
- `mcp_http_server.py` — the HOSTED leg (claude.ai connectors / ChatGPT): streamable-HTTP /mcp
  + REST /v1/* + /openapi.json on one app. Needs `--install mcp_server`; see `deploy/mcp/`.
- `export_actions_schema.py` — generates the Custom GPT Actions OpenAPI + the tool-surface
  snapshot from the registry (`--check` = sync_check check 22). **Check 23** is the companion
  gate the first release lacked: it compares the schema the `mcp` SDK derives for Claude against
  the same registry, the divergence check 22 structurally cannot see.
- `mcp_smoke.py` — one-command PASS/FAIL smoke for the tool surface on the machine it runs on
  (launcher resolution per OS, index state, a live stdio round trip; `--hosted` adds the
  loopback HTTP handshake). Designed to be run on a Mac or Windows box and pasted back.
- `build_mcpb.py` — stages the one-click Claude Desktop extension bundle (`dist/mcpb-staging/`;
  maintainer runs `mcpb pack` on top).

- `watch_issue.py` — opens, updates or closes the tracking issue for `platform-watch` and
  `feed-watch`, so a finding notifies a person (`--self-test` uses a stub `gh`).

## Scaffolding & packaging
- `new_skill.py` — scaffold a skill from `tools/skill-template/` + copy synced refs.
- `package_skill.py` — package a skill for distribution.
- `export_reference_pack.py`, `export_chatgpt.py`, `export_openai.py` — platform export bundles.
- `version.py`, `rollback.py`, `repair_loop.py`, `skill_repair.py` — versioning + repair.
- `build_teacher_pack.py` (`--zip`), `publish_teacher_packs.sh` — the ChatGPT/Codex plugin, the
  Antigravity plugin and the Gem pack; the release workflow zips them and publishes the
  `teacher-packs` branch that `.agents/plugins/marketplace.json` installs from.

## Reference index & standards data
- `offline_index.py` — build/query the gitignored offline reference index; `--build` also writes the
  committed `canonical-sources/index/index-manifest.json` (see that dir's README).
- `parse_fl_standards.py` — parse FL standards into the indexed JSON (rebuilds the index after).
  Emits the benchmark sentence as `statement` plus the labelled fields beside it (`clarifications`,
  `examples`, `remarks`, `complexity`, `date_adopted`, `related_access_points`).
  `--out <dir>` stages a regeneration outside the repo; `--self-test` runs the splitter's probes.
- `audit_overlays.py` — standing offline integrity audit of the CPALMS overlays (runs in CI):
  re-proves every `confirmed` label from the stored texts under the live predicate, checks URL
  routing, id-bleed, retirement completeness, the coverage float that gates blocking behaviour,
  and manifest identity. `--self-test` is a mutation battery proving every check can fail.
- `parse_diff.py` — the gate a staged regeneration must pass before it lands. Aborts if the code set
  moved, or if a new statement is neither a prefix of the old one nor present verbatim in the source
  document. Run it between `parse_fl_standards.py --out` and any commit of `florida/data/`.
- `standards_refresh.py`, `crosswalk.py`, `fl_lookup.py`, `msid_lookup.py` — standards refresh,
  crosswalks, school MSID checks (`--reconcile --confirm` checks every school against FLDOE's
  School Verification Report and rebuilds the index).

## Harvest / ingest orchestrators
- `harvest_all.py`, `ingest_sources.py`, `local_harvest.py`, `field_harvest.py`,
  `acquire.py`, `ocps_resources.py` — acquire + ingest canonical source data (rebuild the index).
- `fetch_resilient.py`, `fetch_cache.py`, `render_fetch.py`, `rate_governor.py` — resilient fetch,
  caching, rendering, and rate governance for the harvesters.

## Benchmarks & feeds
- `run_benchmark.py` — the evidence-gated benchmark harness (`--check`, `--report`).
- `eval_vendor_run.py` — runs recorded eval cases on an OpenAI or Gemini model with the TOS rules
  loaded; judge each answer, then store it with `eval_evidence.py --record --arm <vendor arm>`.
- `make_feed.py`, `feeds_import.py`, `feeds_publish.py`, `feeds_update.py`, `verify_feeds.py`,
  `seed_curator.py`, `seed_probe.py` — content-feed tooling. `feeds_update.py --self-test` proves the
  engine offline (bare-date stamps don't crash it; a promoted feed's first fetch stores the backlog).
  `feeds_publish.py` honors the catalog's `redistribution` switch: with `enforced` on, feeds marked
  `redistribute: false` stay out of the snapshot; with it off (the current setting) it exports them
  and warns. `--self-test` proves both positions; `seed_curator.py --self-test` proves the curator.
  `verify_feeds.py` rejects a feed whose newest item is over `--max-age-days` old (default 365).
  `seed_curator.py --watch` prints the read-only health report the weekly `feed-watch` workflow posts.

## Also in tools/ (not detailed above)
`cpalms_verify.py` + `verify_standards.py` + `audit_overlays.py` + `currency_recheck.py`
(the standards verification chain — see `docs/RUNBOOK-cpalms.md`), `export_plugin_manifest.py`
(generated plugin/marketplace metadata; sync_check check 21), `docintel_run.py`,
`sync_cache.py`, `fetch_diag.py`, `context_demo.py`. Every tool with a `--self-test` is run by
`.github/workflows/ci.yml`; if you add one, add the step in the same commit. `sync_check` check 28
enforces this.

## Non-negotiable invariants
- After editing anything under `shared/` or `protocol-layer/`, run `python3 tools/sync_check.py`.
- Any tool that writes an indexed source must rebuild the offline index and commit the manifest
  (producers do this automatically; the guard catches misses).
- Never hardcode an external URL without declaring it in `tools/url-provenance.json` (check 13).
