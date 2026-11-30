"""Germany — GLEIF LEI register (api.gleif.org) for discovery, free, no key,
plus the official insolvency portal (neu.insolvenzbekanntmachungen.de) for flags.

There is no free machine-readable German company register: handelsregister.de
is a JSF form limited to 60 retrievals per hour by its Nutzungsordnung (more is
treated as abuse, §§ 303a/b StGB are cited), Unternehmensregister/Bundesanzeiger
sit behind captchas, OffeneRegister.de is a 2019 dump (db.offeneregister.de
answered 502), OpenCorporates needs a paid token (401 without). GLEIF publishes
every German entity that holds an LEI under CC0, with legal form, register
court + number, address and Bundesland. That is a SUBSET of German companies
(the ones that trade securities/derivatives or bank with LEI-requiring
counterparties): 261 118 DE records, 244 100 ACTIVE, of ~2.3 M in the
Handelsregister. Small trades without an LEI are invisible here.

Verified against production (2026-11-30):

| What                          | Behaviour                                                  |
|-------------------------------|------------------------------------------------------------|
| Industry (WZ 2008 / WZ 2025)  | NOT available — neither in GLEIF nor in the Handelsregister |
|                               | (no WZ there either). `industry_codes` of a query are NAME |
|                               | KEYWORDS (scheme `name-keyword`), matched by               |
|                               | `filter[entity.legalName]`: case-insensitive WHOLE-TOKEN    |
|                               | match (`Maschinenbau` 82 in DE-BY, does not hit            |
|                               | `Sondermaschinenbau`); trailing `*` = token prefix         |
|                               | (`Maschinen*` 50); umlauts must be written (`Bäckerei` 20, |
|                               | `Baeckerei` 0). `*` alone = no keyword (whole region).     |
|                               | A row's `industry_codes` = the keyword(s) it matched.      |
| `filter[entity.addresses.region]` | ISO 3166-2 (`DE-BY` 45 134, ACTIVE 42 328), comma = OR.|
|                               | Matches ANY address (legal or HQ) -> narrowed on the client |
|                               | to the legal seat. `entity.legalAddress.region` and        |
|                               | `postalCode` are rejected ("Filter should contain only     |
|                               | allowed values"); `addresses.postalCode=93*` returns 0.    |
| Missing region                | ~13 % of ACTIVE DE records have no `region` (e.g. many in  |
|                               | Berlin: 15 198 with city Berlin vs 12 715 with DE-BE).      |
|                               | Second pass: `filter[entity.registeredAt]` = the state's    |
|                               | register courts AND `addresses.region=!DE-XX` (only the     |
|                               | delta: RA000217 Charlottenburg -> 2 802). Region then comes |
|                               | from the court (table COURTS, derived live from the modal  |
|                               | Bundesland of each court's records; Homburg/Sonneberg/      |
|                               | Apolda/Bad Salzungen/Sömmerda fixed by hand).              |
| `filter[entity.legalForm]`    | ELF codes, comma = IN (`2HBR` GmbH 149 316 DE records)      |
| `filter[entity.status]`       | `ACTIVE` server-side (INACTIVE = dissolved/merged)         |
| Paging                        | `page[size]` <= 200; page*size <= 10 000 else HTTP 400 ->  |
|                               | cursor paging `page[cursor]=*`, follow `links.next`        |
| Rate limit                    | 60 requests / minute / user (API quick-start), no headers  |
|                               | -> 1.1 s between calls                                     |
| Founded                       | `entity.creationDate`, stored as local midnight in UTC     |
|                               | (`1990-07-18T22:00:00Z` = 1990-07-19) -> shifted back      |
| Register                      | `registeredAt.id` (RA code = Amtsgericht) + `registeredAs` |
|                               | (`HRB 233947 B`, `HRB 32679HB`: suffixes vary)             |
| Liquidation                   | only visible in the name (`i.L.`, `in Liquidation`) -> skipped |
| Employees, officers, revenue, | not in GLEIF -> empty (never guessed)                       |
| website                       |                                                            |
| Insolvency                    | insolvenzbekanntmachungen.de, JSF form (GET for session +   |
|                               | ViewState, POST): search by Registergericht + Registerart + |
|                               | Registernummer (number WITHOUT the `B` suffix) works for    |
|                               | any date range. FAQ 15: "Abfragen sind nur als – ggf.       |
|                               | automatisierter – Einzelabruf zulässig" -> one company per |
|                               | check, never bulk listings; 2 s between requests.          |
|                               | Publications are deleted 6 months after the proceedings    |
|                               | end, so a hit = current or recent proceedings.             |
"""

from __future__ import annotations

import html
import http.cookiejar
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Iterator
from datetime import date, datetime, timedelta
from typing import Any

from grizly.schema import FLAG_INSOLVENCY, blank_company
from grizly.sources.base import Log, Query, Source, SourceError
from grizly.util import age_years

GLEIF = "https://api.gleif.org/api/v1/lei-records"
INSO = "https://neu.insolvenzbekanntmachungen.de"
PAGE = 200
DELAY = 1.1        # GLEIF: 60 requests / minute
INSO_DELAY = 2.0   # insolvency portal: single look-ups only, keep it slow
ALL = "*"

LAENDER = {
    "DE-BW": "Baden-Württemberg", "DE-BY": "Bayern", "DE-BE": "Berlin",
    "DE-BB": "Brandenburg", "DE-HB": "Bremen", "DE-HH": "Hamburg", "DE-HE": "Hessen",
    "DE-MV": "Mecklenburg-Vorpommern", "DE-NI": "Niedersachsen",
    "DE-NW": "Nordrhein-Westfalen", "DE-RP": "Rheinland-Pfalz", "DE-SL": "Saarland",
    "DE-SN": "Sachsen", "DE-ST": "Sachsen-Anhalt", "DE-SH": "Schleswig-Holstein",
    "DE-TH": "Thüringen",
}

# GLEIF ELF code -> (abbreviation used in `legal_form`, class). All 31 German ELF
# codes listed by api.gleif.org/api/v1/entity-legal-forms on 2026-11-30.
ELF: dict[str, tuple[str, str]] = {
    "2HBR": ("GmbH", "company"), "63KS": ("UG", "company"), "6QQB": ("AG", "company"),
    "SGST": ("SE", "company"), "T0YJ": ("KGaA", "company"), "AMKW": ("REIT-AG", "company"),
    "JMVF": ("InvAG", "company"),
    "OL20": ("e.K.", "sole_trader"),
    "8Z6G": ("KG", "partnership"), "40DB": ("OHG", "partnership"),
    "FR3V": ("GbR", "partnership"), "PDNU": ("eGbR", "partnership"),
    "8CM0": ("PartG", "partnership"), "2YZO": ("PartG mbB", "partnership"),
    "JNDX": ("EWIV", "partnership"),
    "AZFE": ("eG", "cooperative"), "US8E": ("Genossenschaft", "cooperative"),
    "SUA1": ("SCE", "cooperative"), "13AV": ("VVaG", "cooperative"),
    "SQKS": ("KdöR", "public"), "XLWA": ("AdöR", "public"), "FEBD": ("Stiftung öR", "public"),
    "YJ4C": ("kirchl. Stiftung öR", "public"), "9JGX": ("Landesinnungsverband", "public"),
    "SCE1": ("gGmbH", "nonprofit"), "YA01": ("gAG", "nonprofit"),
    "QZ3L": ("e.V.", "nonprofit"), "79H0": ("nicht eingetr. Verein", "nonprofit"),
    "D40E": ("Verein alten Rechts", "nonprofit"), "7J3S": ("wirtschaftl. Verein", "nonprofit"),
    "V2YH": ("Stiftung", "nonprofit"),
}
FORM_CLASS = {abbr: cls for abbr, cls in ELF.values()}
QUERY_FORMS = {cls: [code for code, (_, c) in ELF.items() if c == cls]
               for cls in set(FORM_CLASS.values())}

# GLEIF registration authority (Amtsgericht) -> (insolvency-portal register court code,
# Bundesland). Portal codes from the `som_registergericht` select on
# neu.insolvenzbekanntmachungen.de/ap/suche.jsf (Lebach, Suhl: none there).
COURTS: dict[str, tuple[str, str]] = {
    "RA000197": ("R3101", "DE-NW"), "RA000199": ("Y1201", "DE-TH"),
    "RA000200": ("D3101V", "DE-BY"), "RA000201": ("D3201V", "DE-BY"),
    "RA000202": ("Y1101", "DE-TH"), "RA000203": ("R1901", "DE-NW"), "RA000204": ("Y1102", "DE-TH"),
    "RA000205": ("D4102V", "DE-BY"), "RA000206": ("D2102V", "DE-BY"),
    "RA000207": ("P3101", "DE-NI"), "RA000208": ("M1305", "DE-HE"), "RA000209": ("M1202", "DE-HE"),
    "RA000210": ("T2101V", "DE-RP"), "RA000213": ("R2108", "DE-NW"),
    "RA000214": ("Y1301", "DE-TH"), "RA000215": ("D4201V", "DE-BY"),
    "RA000216": ("D4301V", "DE-BY"), "RA000217": ("F1103R", "DE-BE"),
    "RA000218": ("R2101", "DE-NW"), "RA000219": ("R2201", "DE-NW"), "RA000220": ("R3201", "DE-NW"),
    "RA000221": ("P1103", "DE-NI"), "RA000222": ("H1101", "DE-HB"), "RA000224": ("U1206", "DE-SN"),
    "RA000225": ("D4401V", "DE-BY"), "RA000226": ("R2707", "DE-NW"),
    "RA000227": ("G1103", "DE-BB"), "RA000228": ("M1103", "DE-HE"),
    "RA000229": ("D2201V", "DE-BY"), "RA000230": ("R2402", "DE-NW"),
    "RA000231": ("U1104", "DE-SN"), "RA000232": ("R1202", "DE-NW"), "RA000233": ("R3103", "DE-NW"),
    "RA000234": ("R1101", "DE-NW"), "RA000235": ("Y1105", "DE-TH"), "RA000236": ("Y1106", "DE-TH"),
    "RA000238": ("M1602", "DE-HE"), "RA000239": ("R2503", "DE-NW"),
    "RA000240": ("X1112R", "DE-SH"), "RA000241": ("G1207", "DE-BB"),
    "RA000242": ("M1201", "DE-HE"), "RA000243": ("B8536", "DE-BW"), "RA000244": ("M1405", "DE-HE"),
    "RA000245": ("M1603", "DE-HE"), "RA000246": ("M1301", "DE-HE"),
    "RA000247": ("D3304V", "DE-BY"), "RA000249": ("R2507", "DE-NW"),
    "RA000250": ("Y1203", "DE-TH"), "RA000251": ("M1406", "DE-HE"), "RA000252": ("Y1108", "DE-TH"),
    "RA000253": ("P2204", "DE-NI"), "RA000255": ("Y1205", "DE-TH"), "RA000257": ("R2103", "DE-NW"),
    "RA000258": ("R2602", "DE-NW"), "RA000259": ("K1101R", "DE-HH"),
    "RA000260": ("R2404", "DE-NW"), "RA000261": ("M1502", "DE-HE"), "RA000262": ("P2305", "DE-NI"),
    "RA000263": ("Y1109", "DE-TH"), "RA000266": ("Y1302", "DE-TH"), "RA000267": ("P2408", "DE-NI"),
    "RA000268": ("D4501V", "DE-BY"), "RA000269": ("V1102", "DE-SL"),
    "RA000271": ("D5701V", "DE-BY"), "RA000272": ("R2604", "DE-NW"),
    "RA000273": ("Y1206", "DE-TH"), "RA000274": ("T3201V", "DE-RP"),
    "RA000275": ("M1607", "DE-HE"), "RA000276": ("D2304V", "DE-BY"),
    "RA000277": ("X1517R", "DE-SH"), "RA000278": ("R1304", "DE-NW"),
    "RA000279": ("T2210V", "DE-RP"), "RA000280": ("R3306", "DE-NW"),
    "RA000281": ("M1203", "DE-HE"), "RA000282": ("M1608", "DE-HE"), "RA000283": ("R1402", "DE-NW"),
    "RA000284": ("T3304V", "DE-RP"), "RA000285": ("D2404V", "DE-BY"), "RA000286": ("", "DE-SL"),
    "RA000287": ("U1308", "DE-SN"), "RA000288": ("R2307", "DE-NW"), "RA000289": ("M1706", "DE-HE"),
    "RA000290": ("X1721R", "DE-SH"), "RA000291": ("T3104V", "DE-RP"),
    "RA000293": ("P2507", "DE-NI"), "RA000295": ("T2304V", "DE-RP"),
    "RA000296": ("B8535", "DE-BW"), "RA000297": ("M1809", "DE-HE"), "RA000298": ("Y1304", "DE-TH"),
    "RA000299": ("D2505V", "DE-BY"), "RA000300": ("V1104", "DE-SL"),
    "RA000301": ("R1504", "DE-NW"), "RA000302": ("T2214V", "DE-RP"),
    "RA000303": ("Y1110", "DE-TH"), "RA000304": ("D2601V", "DE-BY"),
    "RA000305": ("R2713", "DE-NW"), "RA000306": ("N1105V", "DE-MV"),
    "RA000307": ("V1105", "DE-SL"), "RA000308": ("G1309", "DE-BB"), "RA000309": ("R1102", "DE-NW"),
    "RA000310": ("Y1111", "DE-TH"), "RA000311": ("D3310V", "DE-BY"),
    "RA000313": ("M1114", "DE-HE"), "RA000314": ("P3210", "DE-NI"), "RA000315": ("P3313", "DE-NI"),
    "RA000316": ("V1107", "DE-SL"), "RA000317": ("R2809", "DE-NW"),
    "RA000319": ("D2803V", "DE-BY"), "RA000320": ("X1321R", "DE-SH"),
    "RA000321": ("Y1209", "DE-TH"), "RA000322": ("G1312", "DE-BB"), "RA000324": ("R2204", "DE-NW"),
    "RA000325": ("D3410V", "DE-BY"), "RA000328": ("N1206V", "DE-MV"),
    "RA000329": ("Y1210", "DE-TH"), "RA000331": ("V1109", "DE-SL"), "RA000332": ("V1110", "DE-SL"),
    "RA000333": ("V1111", "DE-SL"), "RA000334": ("V1112", "DE-SL"),
    "RA000336": ("D4608V", "DE-BY"), "RA000337": ("N1308V", "DE-MV"),
    "RA000338": ("R3208", "DE-NW"), "RA000339": ("R2909", "DE-NW"), "RA000342": ("Y1112", "DE-TH"),
    "RA000343": ("Y1113", "DE-TH"), "RA000344": ("Y1307", "DE-TH"), "RA000345": ("P2106", "DE-NI"),
    "RA000346": ("Y1214", "DE-TH"), "RA000347": ("R2706", "DE-NW"), "RA000348": ("W1215", "DE-ST"),
    "RA000349": ("N1209V", "DE-MV"), "RA000350": ("D3413V", "DE-BY"),
    "RA000351": ("B8534", "DE-BW"), "RA000352": ("", "DE-TH"), "RA000353": ("P2613", "DE-NI"),
    "RA000354": ("D2910V", "DE-BY"), "RA000355": ("B8537", "DE-BW"),
    "RA000356": ("V1115", "DE-SL"), "RA000358": ("P2716", "DE-NI"),
    "RA000362": ("D3508V", "DE-BY"), "RA000363": ("Y1114", "DE-TH"),
    "RA000364": ("M1710", "DE-HE"), "RA000365": ("M1906", "DE-HE"),
    "RA000368": ("T2408V", "DE-RP"), "RA000369": ("R1608", "DE-NW"),
    "RA000370": ("D4708V", "DE-BY"), "RA000371": ("T3403V", "DE-RP"),
}
COURTS_BY_STATE: dict[str, list[str]] = {
    state: sorted(ra for ra, (_, s) in COURTS.items() if s == state) for state in LAENDER}

REGISTER = re.compile(r"^\s*(HRA|HRB|GnR|GsR|PR|VR)\s*(\d+)", re.IGNORECASE)
LIQUIDATION = re.compile(r"(\bi\.\s?L\.|\bin Liquidation\b|\bin Abwicklung\b|\bin Insolvenz\b)",
                         re.IGNORECASE)


class GleifSource(Source):
    name = "de-gleif"
    country = "DE"
    currency = "EUR"
    language = "de"
    industry_scheme = "name-keyword"
    id_label = "LEI"
    has_details = True
    provides = ("LEI holders only: name, Bundesland, city, legal form, founded; NO industry "
                "codes (name keywords instead), no employees, officers or revenue; insolvency "
                "via register court + number at insolvenzbekanntmachungen.de")

    def __init__(self, user_agent: str) -> None:
        super().__init__(user_agent)
        self.registers: dict[str, tuple[str, str]] = {}   # LEI -> (RA code, registeredAs)

    def regions(self) -> dict[str, str]:
        return dict(LAENDER)

    def error_message(self, body: str) -> str:
        m = re.search(r'"(?:detail|title)"\s*:\s*"([^"]+)"', body)
        return m.group(1) if m else body[:300]

    # ------------------------------------------------------------------ search

    def search(self, q: Query, log: Log) -> Iterator[dict[str, str]]:
        if q.min_employees:
            log("  GLEIF has no employee data: min_employees is not applied here")
        forms: list[str] = []
        for cls in q.legal_form_classes:
            forms += QUERY_FORMS.get(cls, [])
        base = {"filter[entity.legalAddress.country]": "DE", "filter[entity.status]": "ACTIVE",
                "page[size]": str(PAGE)}
        if forms:
            base["filter[entity.legalForm]"] = ",".join(forms)
        seen: set[str] = set()
        skipped = 0
        for term in q.industry_codes:
            term = term.strip()
            params = dict(base)
            if term and term != ALL:
                params["filter[entity.legalName]"] = term
            for label, extra in self.passes(q.regions):
                for rec in self.pages({**params, **extra}, f"{term} {label}".strip(), log):
                    lei = str(rec.get("id") or "")
                    entity = (rec.get("attributes") or {}).get("entity") or {}
                    if not lei or lei in seen:
                        continue
                    if LIQUIDATION.search(str((entity.get("legalName") or {}).get("name") or "")):
                        skipped += 1
                        seen.add(lei)
                        continue
                    row = self.to_row(rec, term)
                    if q.regions and row["hq_region_code"] not in q.regions:
                        continue  # another address of the company is in the region
                    seen.add(lei)
                    yield row
        if skipped:
            log(f"  skipped {skipped} in liquidation/insolvency (by name)")

    @staticmethod
    def passes(regions: set[str]) -> list[tuple[str, dict[str, str]]]:
        """Region filter by address, then the records without a region via their court."""
        if not regions:
            return [("", {})]
        out: list[tuple[str, dict[str, str]]] = []
        for r in sorted(regions):
            out.append((r, {"filter[entity.addresses.region]": r}))
            courts = COURTS_BY_STATE.get(r)
            if courts:
                out.append((f"{r} via court", {"filter[entity.registeredAt]": ",".join(courts),
                                               "filter[entity.addresses.region]": f"!{r}"}))
        return out

    def pages(self, params: dict[str, str], label: str, log: Log) -> Iterator[dict[str, Any]]:
        url: str | None = f"{GLEIF}?{urllib.parse.urlencode({**params, 'page[cursor]': '*'})}"
        first = True
        while url:
            try:
                res = self.http_json(url)
            except SourceError as e:
                log(f"  ! {label}: {e}")
                return
            time.sleep(DELAY)
            if first:
                total = ((res.get("meta") or {}).get("pagination") or {}).get("total")
                log(f"  {label}: {total} in GLEIF")
                first = False
            data = res.get("data") or []
            yield from data
            url = (res.get("links") or {}).get("next") if data else None

    def to_row(self, rec: dict[str, Any], term: str = "") -> dict[str, str]:
        entity = (rec.get("attributes") or {}).get("entity") or {}
        lei = str(rec.get("id") or (rec.get("attributes") or {}).get("lei") or "")
        addr = entity.get("legalAddress") or {}
        ra = str((entity.get("registeredAt") or {}).get("id") or "")
        reg_as = str(entity.get("registeredAs") or "")
        if lei and ra:
            self.registers[lei] = (ra, reg_as)
        region = str(addr.get("region") or "")
        if region not in LAENDER:  # missing (~13 %): the register court's Bundesland
            region = COURTS.get(ra, ("", ""))[1] if not region else ""
        form = entity.get("legalForm") or {}
        abbr, cls = ELF.get(str(form.get("id") or ""), ("", ""))
        if not abbr and form.get("other"):
            abbr, cls = str(form["other"]), "other"
        founded = local_date(entity.get("creationDate"))
        age = age_years(founded)
        code = "" if term in ("", ALL) else term
        row = blank_company([])
        row.update({
            "company_id": lei,
            "country": self.country,
            "name": str((entity.get("legalName") or {}).get("name") or "").strip(),
            "industry_codes": code,
            "industry_primary": code,
            "industry_code_count": "1" if code else "",
            "industry_scheme": self.industry_scheme,
            "hq_region": LAENDER.get(region, ""),
            "hq_region_code": region if region in LAENDER else "",
            "hq_city": str(addr.get("city") or "").strip(),
            "legal_form": abbr,
            "legal_form_class": cls,
            "founded_on": founded,
            "company_age_years": str(age) if age else "",
            "source": self.name,
        })
        return row

    # ------------------------------------------------------------- insolvency

    def register_of(self, lei: str) -> tuple[str, str] | None:
        """(RA code, registeredAs) from the search cache or one GLEIF call."""
        if lei not in self.registers:
            try:
                res = self.http_json(f"{GLEIF}/{urllib.parse.quote(lei)}")
            except (SourceError, RuntimeError):
                return None
            time.sleep(DELAY)
            if not res:
                return None
            self.to_row(res.get("data") or {})
        return self.registers.get(lei)

    def registry_flags(self, company_id: str) -> list[str] | None:
        reg = self.register_of(company_id)
        if reg is None:
            return None
        query = insolvency_query(*reg)
        if query is None:
            return None
        try:
            page = self.insolvency_page(query)
        except (urllib.error.URLError, TimeoutError, OSError, ValueError):
            return None
        hits = parse_insolvency(page)
        if hits is None:
            return None
        return [FLAG_INSOLVENCY] if matching_hits(hits, query) else []

    def details(self, row: dict[str, str]) -> dict[str, str]:
        """Insolvency check (2 portal requests). Nothing else exists for free."""
        flags = self.registry_flags(row["company_id"])
        if flags is None:
            return {}
        current = [f for f in row.get("registry_flags", "").split(";")
                   if f and f != FLAG_INSOLVENCY]
        return {"registry_flags": ";".join(sorted(set(current + flags)))}

    def insolvency_page(self, query: dict[str, str]) -> str:
        """GET the form (session + ViewState), POST the register search. Two requests."""
        jar = http.cookiejar.CookieJar()
        opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
        opener.addheaders = [("User-Agent", self.user_agent)]
        with opener.open(f"{INSO}/ap/suche.jsf", timeout=45) as r:
            form = r.read().decode("utf-8", errors="replace")
        action = re.search(r'<form id="frm_suche"[^>]*action="([^"]+)"', form)
        state = re.search(r'name="jakarta\.faces\.ViewState"[^>]*value="([^"]+)"', form)
        if not action or not state:
            raise ValueError("insolvency portal: search form not found")
        time.sleep(INSO_DELAY)
        data = insolvency_form(state.group(1), query)
        with opener.open(INSO + html.unescape(action.group(1)),
                         urllib.parse.urlencode(data).encode(), timeout=45) as r:
            page = str(r.read().decode("utf-8", errors="replace"))
        time.sleep(INSO_DELAY)
        return page

    def normalize(self, row: dict[str, str]) -> None:
        super().normalize(row)
        if not row.get("hq_region_code") and row.get("hq_region"):
            code = next((c for c, n in LAENDER.items() if n == row["hq_region"]), "")
            row["hq_region_code"] = code
        if not row.get("legal_form_class") and row.get("legal_form"):
            row["legal_form_class"] = FORM_CLASS.get(row["legal_form"], "other")

    def selftest(self) -> str:
        res = self.http_json(f"{GLEIF}/529900D6BF99LW9R2E68")   # SAP SE
        entity = (((res.get("data") or {}).get("attributes") or {}).get("entity") or {})
        return f"{(entity.get('legalName') or {}).get('name')} ({entity.get('registeredAs')})"


# ------------------------------------------------------------------ helpers

def local_date(value: Any) -> str:
    """GLEIF stores German dates as local midnight in UTC: `…T22:00:00Z` = next day."""
    s = str(value or "")
    if not s:
        return ""
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return s[:10]
    d: date = dt.date()
    if dt.hour >= 12:
        d += timedelta(days=1)
    return d.isoformat()


def insolvency_query(ra: str, registered_as: str) -> dict[str, str] | None:
    """Court code + register type + number for the portal, or None if unmappable."""
    court = COURTS.get(ra, ("", ""))[0]
    m = REGISTER.match(registered_as or "")
    if not court or not m:
        return None
    return {"court": court, "kind": m.group(1).upper(), "number": m.group(2)}


def insolvency_form(view_state: str, query: dict[str, str]) -> dict[str, str]:
    p = "frm_suche:"
    reg = p + "ir_registereintrag:"
    return {
        "frm_suche": "frm_suche", "jakarta.faces.ViewState": view_state,
        p + "lsom_wildcard:lsom": "0", p + "cbt_suchen": "Suchen",
        p + "ldi_datumVon:datumHtml5": "2001-01-01",
        p + "ldi_datumBis:datumHtml5": date.today().isoformat(),
        p + "lsom_bundesland:codelist:scl_bundesland:mysom": "NO_CODE",
        p + "lsom_gegenstand:codelist:mysom": "NO_CODE",
        p + "lsi_insolvenzgerichte:codelist:scl_insolvenzgericht:mysom": "NO_CODE",
        p + "iaz_aktenzeichen:som_registerzeichen:mysom": "NO_CODE",
        reg + "som_registergericht:mysom": query["court"],
        reg + "som_registerart:mysom": query["kind"],
        reg + "itx_registernummer": query["number"],
    }


def parse_insolvency(page: str) -> list[dict[str, str]] | None:
    """Result rows of the portal's list. [] = no hit, None = not a result page."""
    if 'id="otx_keineTreffer"' in page:
        return []
    if 'id="tbl_ergebnis"' not in page:
        return None
    rows: dict[str, dict[str, str]] = {}
    for idx, field, value in re.findall(
            r'id="tbl_ergebnis:(\d+):otx_(\w+)"[^>]*>([^<]*)<', page):
        rows.setdefault(idx, {})[field] = html.unescape(value).strip()
    return [rows[k] for k in sorted(rows, key=int)]


def matching_hits(hits: list[dict[str, str]], query: dict[str, str]) -> list[dict[str, str]]:
    """Only rows whose register column is the same register type + number."""
    want = f"{query['kind']} {query['number']}".upper()
    out = []
    for h in hits:
        reg = h.get("register", "").upper()
        m = re.search(r"\b(HRA|HRB|GNR|GSR|PR|VR)\s*(\d+)", reg)
        if m and f"{m.group(1)} {m.group(2)}" == want:
            out.append(h)
    return out

