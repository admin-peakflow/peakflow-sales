# grizly

Company lead research for any seller, in any country:
**public business registry → company website → Claude → CSV.**

Standard library only (Python 3.11+). No `pip install`, no build.
You need `claude` (Claude Code) on PATH and a Claude subscription token
(`CLAUDE_CODE_OAUTH_TOKEN`, from `claude setup-token`) for the model step. That is
the only credential: an `ANTHROPIC_API_KEY` is never passed to Claude Code, even
if set. Everything else is free public data.

Prefer a browser? `GRIZLY_UI_PASSWORD=… python3 grizly.py ui` starts a web UI on
port 8000: run every step with a button, watch the log live, download the CSVs,
upload input and suppression lists.

Docker is optional and only there for servers where you do not want to install
Node and Claude Code by hand: `Dockerfile`, `docker-compose.yml` and
`docker-run.sh` in this folder, described in [DOCKER.md](DOCKER.md).

```
pull       registry  ──►  CSV with every company in your segment          free
import     any CSV   ──►  same CSV format (countries without an adapter)   free
enrich     website + Claude ──► industry, signals, personalization, contacts  ~$0.02–0.07 / company
classify   rules from your profile ──► tags, needs, ONE offer, score 0–100  free
```

Three pieces, kept apart on purpose:

| Piece | What it holds | Where |
|---|---|---|
| **Profile** | everything about ONE seller: offers, thresholds, routing, scoring, website signals, output format, do-not-contact lists | `profiles/<seller>.toml` |
| **Source** | one public registry turned into canonical rows | `grizly/sources/<cc>_<registry>.py` |
| **Schema** | the canonical columns every step reads and writes | `grizly/schema.py` |

Running the tool for another company means writing a profile, never editing Python.
Covering another country means adding one adapter, never touching rules.

---

## Quick start

```bash
export CLAUDE_CODE_OAUTH_TOKEN=sk-ant-oat01-...   # from `claude setup-token`
python3 grizly.py selftest                      # checks everything, costs nothing

python3 grizly.py pull --region jihomoravsky --limit 100          # default profile
python3 grizly.py enrich --in grizly.csv --limit 3 --dry-run      # websites only, no model
python3 grizly.py enrich --in grizly.csv --limit 20               # real run
```

Another seller, another country:

```bash
python3 grizly.py pull   --profile example --market no --region oslo --limit 50
python3 grizly.py enrich --profile example --in grizly.csv --limit 10
```

One company while debugging:

```bash
python3 grizly.py probe --id 25322214 --name "Holík International s.r.o." --city Zlín
```

The default profile is `$GRIZLY_PROFILE`, else `peakflow`.

---

## Registries

```bash
python3 grizly.py sources
```

| Source | Country | Free / key | Gives | Revenue |
|---|---|---|---|---|
| `cz-ares` | CZ | free, no key | name, CZ-NACE, region, legal form, founded, employee band, officers | estimate (profile) |
| `no-brreg` | NO | free, no key | name, SN code, county, legal form, founded, **exact employees**, **website**, officers | **published accounts** |
| `fr-sirene` | FR | free, no key | name, NAF, region, legal form, founded, employee band, officers, **opt-out flag** | **published (when filed)** |
| `sk-rpo` | SK | free, no key | name, SK NACE, region, legal form, founded, officers, insolvency (RPO monthly export, indexed locally); employee band (RÚZ, often not stated) | **published (RÚZ statements)** |
| `de-gleif` | DE | free, no key | LEI holders only (~244 k active): name, Bundesland, legal form, founded, **insolvency** (insolvenzbekanntmachungen.de, one company per check). **No industry codes**: name keywords instead | — |
| `hu-vies` | HU | free, no key | **import only** (no free listing without CAPTCHA): county, legal form, founded, insolvency/liquidation from VIES (NAV name suffix) + GLEIF | — |

Country notes, all verified live 2026-11-30:

- **Slovakia.** The RPO search API cannot filter by NACE (full-text on the activity
  name, 500-result cap, no paging), so the first `pull` streams the monthly RPO
  export (~950 MB gzip) into `$GRIZLY_CACHE/sk-rpo/` (~3 min, 45 MB) and filters it
  locally; later pulls are instant until the next export. Codes match by prefix on
  the 4-digit SK NACE class (`46` = all wholesale, `46110` is cut to `4611`).
- **Germany.** Neither GLEIF nor the Handelsregister has WZ codes, and the
  Handelsregister allows only 60 retrievals per hour. `--industry` takes German
  name keywords (`Maschinenbau`, `Großhandel*`; whole word, `*` = prefix, write the
  umlauts). Only companies with an LEI are covered, and there are no employees
  or revenue, so revenue-based rules stay unknown until a website signal provides them.
- **Hungary.** Every free company search (e-cegjegyzek, e-beszamolo, KSH, NAV,
  BRIS) sits behind a CAPTCHA. Bring a list with tax numbers:
  `grizly.py import --in list.csv --country HU --map company_id=Adószám --map name=Név --details`.
  `--details` works for any country with a details adapter, never overwriting the file's own values.

Every adapter's verified limits (caps, which filters work, quirks) are in its
module docstring — read them before changing a query. Examples: ARES matches
industry codes exactly and ignores the region filter; Brreg matches prefixes;
SIRENE's region filter matches any branch, not the head office.

**Any other country** (or a list from a fair, a CRM export…):

```bash
python3 grizly.py import --in fair.csv --country DE --map name=Firma --map web=Website
```

Rows without a registry id get a stable `x-<domain>` id. Then `enrich` as usual.

---

## Profiles

A profile is a TOML file. Copy `profiles/example.toml`, then:

```bash
python3 grizly.py profile --profile acme      # validates + runs its [[examples]]
```

| Section | Purpose |
|---|---|
| `[seller]` | name, website (goes into the crawler's User-Agent), `language` of generated text, `currency` of thresholds, optional `context` for the model |
| `[output]` | `columns = "en"` (default) or `"cs"` (legacy Czech headers), `delimiter`, `encoding` |
| `[markets.<key>]` | `source`, `industry_codes` (the registry's own codes), `regions`, `legal_form_classes`, `min_employees`, `language`; `[markets] default = "<key>"` |
| `[[signals]]` | facts the model extracts from the website: `name`, `type` (boolean/integer/number/string), `description`, `quality` (counts toward `enrich_quality`) |
| `[estimate]` | revenue per employee by country and industry prefix, used only when no revenue is published; always flagged |
| `[fx]` | `source = "ecb"` (daily ECB rates, cached) or `"static"` + `rates = { NOK = 11.7 }` (units per EUR) |
| `[rules]` | `exclude_tags`, `no_offer`, `[[rules.tags]]`, `[[rules.needs]]`, `[[rules.offers]]` (first match wins) |
| `[scoring]` | `size_points`, `estimate_factor`, `cap`, `[[scoring.points]]` |
| `[[suppression]]` | do-not-contact CSV (column `company_id` or `ico`) → tag; the tag always excludes |
| `[[examples]]` | input row + expected decision; run by `profile`, `selftest` and the tests |

### Conditions (`when`)

All fields in one `when` must match (AND). Repeat a rule with the same tag for OR.
**An unknown value never passes a comparison** — missing data must not qualify
or disqualify silently. Typos in field or operator names are load errors.

| Field kind | Fields | Operators |
|---|---|---|
| number | `revenue` (published, else estimate; in profile currency), `revenue_actual`, `employees_min`, `employees_max`, `company_age_years`, `industry_code_count`, integer/number signals | `min`, `max`, `lt`, `gt`, `eq`, `known` |
| bool | `revenue_is_estimate`, boolean signals | `is`, `known` |
| text | `country`, `legal_form`, `legal_form_class`, `hq_region_code`, `hq_region`, `hq_city`, `personalization`, `officers`, `web`, `industry`, `lead_offer`, string signals… | `eq`, `in`, `present`, `known`, `prefix` |
| list | `industry_codes`, `registry_flags`, `tags`, `needs` | `any`, `none`, `prefix`, `present` |

`legal_form_class` is the same everywhere: `company`, `sole_trader`, `partnership`,
`cooperative`, `public`, `nonprofit`, `other`. Regions are ISO 3166-2 (`CZ-64`,
`NO-03`, `FR-IDF`). Industry `prefix` ignores dots and letters, so `["62"]`
matches `62100`, `62.010` and `62.01Z`.

```toml
[[rules.tags]]
tag = "TOO_SMALL"
when = { revenue = { known = false }, employees_max = { gt = 0, max = 5 } }

[[rules.offers]]
offer = "CRM"
when = { needs = { any = ["CRM"] } }
size = { basis = "revenue", min = 10_000_000, max = 1_000_000_000 }
```

Changed a threshold? `python3 grizly.py classify --in grizly.csv` re-runs the
rules on the file for free.

---

## What the tool refuses to do

1. **Invent numbers.** What the registry does not say stays empty. The revenue
   estimate is only made when no figure is published, never below
   `estimate.min_employees` (a 7-person wholesaler can turn over 30 or 300
   million), always flagged, and earns only `estimate_factor` of the size points.
2. **Trust the model.** `personalization` without a **verbatim** quote found in
   the page text is dropped; the page it came from goes to
   `personalization_source_url`. Phones and e-mails must appear on the site.
3. **Accept a namesake website.** Two distinctive name words must appear on a
   guessed site (one if the name has one) — `happy.cz` is not HAPPY LYFE THERAPEUTICS.
4. **Contact companies that objected.** A registry opt-out (France:
   `opposition_diffusion_commerciale`) becomes `DO_NOT_CONTACT` for every profile.
   Prospecting law differs per country — the profile owner is responsible for the rest.
5. **Scrape search engines or LinkedIn.** Websites are found by guessing domains
   and verifying the page (optionally Serper.dev with `SERPER_API_KEY`); robots.txt is respected.
6. **Mix failure and doubt.** `enrich_error` = the run failed; `enrich_warnings` =
   finished with reservations. `--dry-run` never sets `enrich_quality`, so a
   real run does not skip the row.

---

## Output

One row per company, key `(country, company_id)`. Contacts go to
`contacts-<file>.csv` (max 3 per company, only published ones, appended across runs).

| Column | Meaning |
|---|---|
| `company_id`, `country`, `source` | registry id (IČO, org.nr., SIREN…), ISO country, adapter |
| `industry_codes`, `industry_scheme` | registry codes (`;`-separated) and their scheme |
| `hq_region_code` | ISO 3166-2 |
| `revenue`, `revenue_currency`, `revenue_year` | published figure |
| `revenue_estimate`, `revenue_estimate_flag` | estimate, only without a published figure |
| `registry_flags` | e.g. `marketing_opt_out` |
| *signals* | whatever the profile defines |
| `personalization`, `personalization_source_url` | one sentence + the page it is proven on |
| `tags`, `needs`, `lead_offer`, `score` | decisions; `lead_offer = NONE` (or the profile's `no_offer`) = do not contact |
| `enrich_quality`, `enrich_warnings`, `enrich_error`, `enrich_cost_usd` | how the enrichment went |

Files from grizly 1.x (Czech headers, `;`, BOM) are read as they are. A profile
with `[output] columns = "cs"` writes the legacy headers back.

### `export`: the files a person works with

    python3 grizly.py export --data /app/data

Reads every CSV under `--data` (recursively; skips `ledger/`, `grizly-cache/`,
`logs/`, `*.before*` backups and its own outputs), counts each company once and writes:

| File | What |
|---|---|
| `leady.csv` | successfully enriched companies with an offer, best score first, contacts inline (`telefon`, `email`, `kontakt`, `dalsi_kontakty`) |
| `insolvence.csv` | companies in the insolvency register, never in `leady.csv` |
| `log.txt` | appended summary per export: leads, insolvent, excluded by rule, failures by reason |

Failed enrichments are not listed, only counted in `log.txt`. Insolvency comes from
the registry (`registry_flags = insolvency`, ARES `stavZdrojeIr`); export re-checks it
live for every lead unless `--no-registry-check`. `enrich` skips insolvent companies.

## Costs

Claude Code runs lean: our instruction is the system prompt, no tools, no MCP
servers, no skills, no settings or hooks, no CLAUDE.md, no saved session.
Measured 2026-11-22: fixed overhead ~1 200 tokens instead of ~40 700; a company
with 6 pages (27 000 chars) costs **~$0.07** on Sonnet, less when pages are short.

- Cap per company `GRIZLY_BUDGET` (default $0.15).
- Cache in `grizly-cache/`: the same pages and the same question cost nothing.
  The key includes the profile's prompt, so a changed profile never reuses old answers.
- `grizly-cost.jsonl`: one line per company with what was spent in that run.
- Progress is written every 10 companies; a restart resumes from the output file.

## Configuration

| Variable | Default | Meaning |
|---|---|---|
| `CLAUDE_CODE_OAUTH_TOKEN` | — | subscription token for `enrich`, the only credential used |
| `GRIZLY_UI_USER` | `peakflow` | web UI login |
| `GRIZLY_UI_PASSWORD` | — | web UI password, required for `ui` (12+ characters) |
| `GRIZLY_FEED_TOKEN` | — | bearer token (24+ chars) that lets runs started outside the UI report progress to `POST /api/external`; shown read-only under "Běhy mimo UI" |
| `GRIZLY_EXPORT_TOKEN` | — | bearer token (24+ chars) for the read-only data export `GET /api/export/files` and `/api/export/file?path=` (used by the BigQuery sync); a separate token because it can read lead data |
| `GRIZLY_PROFILE` | `peakflow` | default profile |
| `SERPER_API_KEY` | — | optional website search |
| `GRIZLY_MODEL` | `sonnet` | model for `claude -p` |
| `GRIZLY_WORKERS` | `3` | companies in parallel |
| `GRIZLY_BUDGET` | `0.15` | USD cap per company |
| `GRIZLY_CACHE` | `grizly-cache` | cache directory |
| `GRIZLY_LOG` | `grizly-cost.jsonl` | cost log |

## Adding a country

1. Create `grizly/sources/<cc>_<registry>.py` with a `Source` subclass
   (`grizly/sources/base.py` is the contract): `regions()`, `search()`,
   optionally `details()`, `normalize()`, `selftest()`.
2. **Verify every behaviour against the live API**, not the docs: does the
   industry filter match exactly or by prefix, does the region filter work,
   what is the page cap, where are employees, officers, revenue, opt-outs.
   Write what you found as a table in the module docstring.
3. Record trimmed responses into `tests/fixtures/` (replace people's names) and
   write mapping tests in `tests/test_sources.py`.
4. Add one line to `SOURCES` in `grizly/sources/__init__.py`.
5. `python3 gate.py` must end with `GATE: PASS`.

Candidates: UK Companies House (free key), Denmark CVR, Finland PRH, Estonia
e-Business Register, Poland KRS/REGON.

An adapter that can only enrich (no free listing, like `hu-vies`) sets
`search_unavailable` to the reason; `pull` then stops with that message and
`import --details` is the way in.

## Development

```bash
python3 gate.py      # compile, ruff, mypy --strict, unittest, profiles -> GATE: PASS / FAIL
```

ruff and mypy run through `uvx` when not installed. Tests are offline and free;
`tests/test_rules.py` proves the PeakFlow profile reproduces grizly 1.x
decisions on 5 000 random rows (the 1.x code is kept in `tests/legacy_v1_grizly.py`).

## Docker

For a server where Node and Claude Code should not be installed by hand. Build
once, then run any command; all state stays in `./data`:

```bash
cp .env.example .env                       # CLAUDE_CODE_OAUTH_TOKEN (+ optional SERPER_API_KEY)
mkdir -p data
docker compose build
docker compose run --rm grizly selftest    # free: claude, flags, key, registries
docker compose run --rm grizly pull --region jihomoravsky --limit 100
docker compose run --rm grizly enrich --in grizly.csv --limit 10
```

No compose: `./docker-run.sh enrich --in grizly.csv --limit 10`. Details,
Coolify setup, cron and troubleshooting: [DOCKER.md](DOCKER.md).

## Upgrading from 1.x

- Copy or pull the **whole folder** (`grizly/`, `profiles/`, `grizly.py`), not one file.
- Old commands keep working: `--kraj`, `--nace` and `--ico` are aliases of
  `--region`, `--industry` and `--id`.
- The PeakFlow profile writes the same Czech headers plus new columns
  (`zeme`, `kraj_kod`, `personalizace_zdroj`, `nace_pocet`, `obrat_mena`, …).
- The cache key now includes the prompt, so the first run after the upgrade
  re-asks the model once per company.
- Stricter than 1.x: a guessed website needs two distinctive name words;
  phone numbers shorter than 8 digits are dropped instead of kept unverified.
