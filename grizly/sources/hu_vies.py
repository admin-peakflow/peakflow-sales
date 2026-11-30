"""Hungary — enrichment by adószám: EU VIES (NAV data) + GLEIF. Free, no key.

THIS ADAPTER CANNOT DISCOVER COMPANIES. `search()` raises `SourceError`.
Every free Hungarian source that can list companies by TEÁOR or county is
behind a CAPTCHA, and its terms forbid bulk/commercial harvesting. Build the
list elsewhere, load it with `grizly.py import --country HU` (company_id =
adószám), then this adapter normalizes the rows offline and re-checks
liquidation/insolvency at export; `details()` adds city, county, legal form,
founding date for one adószám.

Verified against production (2026-11-30), not taken from docs:

| Source / what                  | Behaviour                                                  |
|--------------------------------|------------------------------------------------------------|
| e-cegjegyzek.hu (IM, free)     | every `/IMOnline` search (name, adószám, Cg., address)     |
|                                | returns a reCAPTCHA page; no TEÁOR or county filter free   |
| e-beszamolo.im.gov.hu          | server-rendered ASP.NET, no JSON API; `POST /Search/Results`|
|                                | needs an ALTCHA proof-of-work token ("A reCaptcha kitöltése|
|                                | nem megfelelő" without); search by Cg./adószám/name only,  |
|                                | no TEÁOR/county; ToS: only creditor-protection use, no     |
|                                | harvesting -> revenue NOT used                             |
| KSH SzamjelClient              | TEÁOR'25 + county per törzsszám, but reCAPTCHA per query   |
| NAV adatbázisok (adatbleker)   | reCAPTCHA                                                  |
| EU BRIS (webgate)              | europa.eu webtools CAPTCHA before results                  |
| OpenCorporates                 | 401 without API token                                      |
| opten.hu, ceginformacio.hu,    | commercial (paid / key); not used                          |
| cegadatapi.hu, felho.hu        |                                                            |
| data.gov.hu                    | connection timed out (2026-11-30)                          |
| VIES `GET /ms/HU/vat/{8 digits}`| `isValid`, `name`, `address` ("STREET 1097 BUDAPEST"),     |
|                                | upper case. Only firms with a közösségi adószám (EU VAT    |
|                                | id) are VALID: INVALID also means "no EU VAT id", NOT dead |
|                                | -> unknown, never a flag. HTTP 200 even for errors;        |
|                                | `userError` MS_UNAVAILABLE / *_MAX_CONCURRENT_REQ = retry  |
| VIES name suffix               | the registered name carries the court status: "FELSZÁMOLÁS|
|                                | ALATT" (13055756), "VÉGELSZÁMOLÁS ALATT" (12871351, 5 more)|
|                                | -> `insolvency` / `liquidation` flags. One firm in         |
|                                | felszámolás per a 2025 decision had no suffix: may lag     |
| GLEIF `lei-records`            | 26 515 HU entities (LEI holders only). No industry, no     |
|                                | employees. `registeredAs` = cégjegyzékszám, ELF legal form,|
|                                | `creationDate`, `legalAddress.region` = ISO 3166-2 (county |
|                                | OR city of county rank, e.g. HU-DE, HU-KV)                 |
| GLEIF `filter[entity.legalName]`| case-insensitive whole-name match (VIES upper-case name   |
|                                | finds "Magyar Telekom … Részvénytársaság"); still checked  |
|                                | on the client                                              |
| GLEIF `filter[entity.registeredAs]`| FUZZY: `09-09-003215` also returns `06-09-003215` ->   |
|                                | compare digits on the client                               |
| GLEIF `creationDate`           | local midnight stored as UTC: `1992-10-20T23:00:00Z` =     |
|                                | 1992-10-21 -> evening times roll to the next day           |
| adószám xxxxxxxx-y-zz          | zz = county tax office (02–20 / 22–40 counties, 41–43      |
|                                | Budapest; 44, 51 national = unknown). Törzsszám check digit|
|                                | weights 9,7,3,1,9,7,3                                      |
| Cégjegyzékszám BS-CF-NNNNNN    | BS = court county (01 Budapest … 20 Zala), CF = legal form |
| Employees, officers, revenue   | no free CAPTCHA-free source -> left empty (rules estimate)  |
| Rate                           | VIES and GLEIF: no published limit; we stay at 2 req/s     |
"""

from __future__ import annotations

import contextlib
import re
import time
import urllib.parse
from collections.abc import Iterator
from datetime import date, datetime, timedelta
from typing import Any

from grizly.schema import FLAG_INSOLVENCY, FLAG_LIQUIDATION
from grizly.sources.base import Log, Query, Source, SourceError
from grizly.util import age_years, fold

VIES = "https://ec.europa.eu/taxation_customs/vies/rest-api/ms/HU/vat"
GLEIF = "https://api.gleif.org/api/v1/lei-records"
DELAY = 0.5  # 2 req/s
VIES_RETRY = ("MS_UNAVAILABLE", "MS_MAX_CONCURRENT_REQ", "GLOBAL_MAX_CONCURRENT_REQ",
              "TIMEOUT", "SERVICE_UNAVAILABLE")

# Voluntary winding-up / compulsory strike-off. Not in grizly.schema (yet): profiles can
# exclude it with a `registry_flags` condition.

NO_SEARCH = ("hu-vies cannot list companies by TEÁOR or county: every free Hungarian "
             "registry search (e-cegjegyzek.hu, e-beszamolo.im.gov.hu, KSH, NAV, EU BRIS) is "
             "behind a CAPTCHA. Load your own list with `grizly.py import --country HU` "
             "(company_id = adószám), add `--details` for VIES + GLEIF data; rows are re-checked "
             "by adószám at export.")

COUNTIES: dict[str, str] = {
    "HU-BU": "Budapest", "HU-BA": "Baranya", "HU-BK": "Bács-Kiskun", "HU-BE": "Békés",
    "HU-BZ": "Borsod-Abaúj-Zemplén", "HU-CS": "Csongrád-Csanád", "HU-FE": "Fejér",
    "HU-GS": "Győr-Moson-Sopron", "HU-HB": "Hajdú-Bihar", "HU-HE": "Heves",
    "HU-JN": "Jász-Nagykun-Szolnok", "HU-KE": "Komárom-Esztergom", "HU-NO": "Nógrád",
    "HU-PE": "Pest", "HU-SO": "Somogy", "HU-SZ": "Szabolcs-Szatmár-Bereg", "HU-TO": "Tolna",
    "HU-VA": "Vas", "HU-VE": "Veszprém", "HU-ZA": "Zala",
}
# ISO 3166-2:HU cities of county rank (GLEIF uses them) -> their county.
CITY_COUNTY: dict[str, str] = {
    "HU-BC": "HU-BE", "HU-DE": "HU-HB", "HU-DU": "HU-FE", "HU-EG": "HU-HE", "HU-ER": "HU-PE",
    "HU-GY": "HU-GS", "HU-HV": "HU-CS", "HU-KM": "HU-BK", "HU-KV": "HU-SO", "HU-MI": "HU-BZ",
    "HU-NK": "HU-ZA", "HU-NY": "HU-SZ", "HU-PS": "HU-BA", "HU-SD": "HU-CS", "HU-SF": "HU-FE",
    "HU-SH": "HU-VA", "HU-SK": "HU-JN", "HU-SN": "HU-GS", "HU-SS": "HU-TO", "HU-ST": "HU-NO",
    "HU-TB": "HU-KE", "HU-VM": "HU-VE", "HU-ZE": "HU-ZA",
}
# County order shared by the tax-office code (02–20, +20 for 22–40) and the court code (02–20).
_ORDER = ["HU-BA", "HU-BK", "HU-BE", "HU-BZ", "HU-CS", "HU-FE", "HU-GS", "HU-HB", "HU-HE",
          "HU-KE", "HU-NO", "HU-PE", "HU-SO", "HU-SZ", "HU-JN", "HU-TO", "HU-VA", "HU-VE",
          "HU-ZA"]
COURT_REGION: dict[str, str] = {"01": "HU-BU", **{f"{i + 2:02d}": c for i, c in enumerate(_ORDER)}}
TAX_REGION: dict[str, str] = {
    **{f"{i + 2:02d}": c for i, c in enumerate(_ORDER)},
    **{f"{i + 22:02d}": c for i, c in enumerate(_ORDER)},
    "41": "HU-BU", "42": "HU-BU", "43": "HU-BU",  # 44, 51: national offices -> unknown
}

# GLEIF ELF codes for HU (api.gleif.org entity-legal-forms, 2026-11-30) -> (short, class)
ELF: dict[str, tuple[str, str]] = {
    "P9F2": ("Kft.", "company"), "BKUX": ("Zrt.", "company"), "8UEG": ("Nyrt.", "company"),
    "EO9F": ("Rt.", "company"), "XW5U": ("SE", "company"),
    "S3DA": ("Bt.", "partnership"), "J6MO": ("Kkt.", "partnership"),
    "2A44": ("e.c.", "sole_trader"), "BJ8Q": ("e.v.", "sole_trader"),
    "DPY1": ("Szövetkezet", "cooperative"), "X0SX": ("Takarékszövetkezet", "cooperative"),
    "876R": ("Egyesület", "nonprofit"), "BMYJ": ("Alapítvány", "nonprofit"),
    "TSVO": ("Szövetség", "nonprofit"), "HTJD": ("Kht.", "nonprofit"),
    "LNY0": ("Egyházi szervezet", "nonprofit"),
    "QYV5": ("Költségvetési szerv", "public"), "4QRE": ("Önkormányzat", "public"),
    "4WV7": ("Köztestület", "public"),
}
# Cégjegyzékszám form code (birosag.hu) -> (short, class)
CG_FORM: dict[str, tuple[str, str]] = {
    "02": ("Szövetkezet", "cooperative"), "03": ("Kkt.", "partnership"),
    "06": ("Bt.", "partnership"), "09": ("Kft.", "company"), "10": ("Rt.", "company"),
    "11": ("e.c.", "sole_trader"), "20": ("SE", "company"), "23": ("SCE", "cooperative"),
}
# Folded, lower-case name patterns -> (short, class). First hit wins: nonprofit before Kft.
NAME_FORMS: list[tuple[re.Pattern[str], tuple[str, str]]] = [
    (re.compile(r"\bnonprofit\b"), ("Nonprofit", "nonprofit")),
    (re.compile(r"nyilvanosan mukodo (reszvenytarsasag|rt\b)|\bnyrt\b"), ("Nyrt.", "company")),
    (re.compile(r"zartkoruen mukodo (reszvenytarsasag|rt\b)|\bzrt\b"), ("Zrt.", "company")),
    (re.compile(r"europai reszvenytarsasag"), ("SE", "company")),
    (re.compile(r"reszvenytarsasag|\brt\b"), ("Rt.", "company")),
    (re.compile(r"korlatolt felelossegu tarsasag|\bkft\b"), ("Kft.", "company")),
    (re.compile(r"beteti tarsasag|\bbt\b"), ("Bt.", "partnership")),
    (re.compile(r"kozkereseti tarsasag|\bkkt\b"), ("Kkt.", "partnership")),
    (re.compile(r"szovetkezet"), ("Szövetkezet", "cooperative")),
    (re.compile(r"egyesulet|alapitvany"), ("Egyesület/Alapítvány", "nonprofit")),
    (re.compile(r"egyeni ceg\b|\be\.\s?c\.?$"), ("e.c.", "sole_trader")),
]
# Court-status suffixes the law puts on the registered name (folded, lower-case).
# Abbreviations only in quotes or at the very end: `F.A. Trade Kft.` is not insolvent.
def _suffix(words: str, abbr: str) -> re.Pattern[str]:
    return re.compile(rf"{words}|\"{abbr}\"|\b{abbr}$")


STATUS_FLAGS: list[tuple[re.Pattern[str], str]] = [
    (_suffix("felszamolas alatt", r"f\.\s?a\.?"), FLAG_INSOLVENCY),
    (_suffix("csodeljaras alatt", r"cs\.\s?a\.?"), FLAG_INSOLVENCY),
    (_suffix("vegelszamolas alatt", r"v\.\s?a\.?"), FLAG_LIQUIDATION),
    (_suffix("kenyszertorles alatt", r"k\.\s?t\.\s?a\.?"), FLAG_LIQUIDATION),
]

TAX_ID = re.compile(r"^(?:HU)?\s*(\d{8})(?:[-\s]?(\d)[-\s]?(\d{2}))?$")
POSTCODE_CITY = re.compile(r"\b(\d{4})\s+([^\d]+?)\s*$")


def tax_parts(raw: str) -> tuple[str, str] | None:
    """`12345678-2-42`, `12345678242`, `HU12345678`, `12345678` -> (törzsszám, area code)."""
    m = TAX_ID.match(raw.strip().upper())
    if not m or not valid_base(m.group(1)):
        return None
    return m.group(1), m.group(3) or ""


def valid_base(base: str) -> bool:
    """Check digit of the 8-digit törzsszám (weights 9,7,3,1,9,7,3)."""
    if not re.fullmatch(r"\d{8}", base):
        return False
    total = sum(int(d) * w for d, w in zip(base[:7], (9, 7, 3, 1, 9, 7, 3), strict=True))
    return (10 - total % 10) % 10 == int(base[7])


def status_flags(name: str) -> list[str]:
    low = fold(name).lower()
    out: list[str] = []
    for pattern, flag in STATUS_FLAGS:
        if pattern.search(low) and flag not in out:
            out.append(flag)
    return out


def form_from_name(name: str) -> tuple[str, str] | None:
    low = fold(re.sub(r"\"[^\"]*alatt\"", "", name)).lower()
    for pattern, form in NAME_FORMS:
        if pattern.search(low):
            return form
    return None


def county(code: str) -> str:
    """ISO 3166-2:HU county or city of county rank -> county code, else ''."""
    code = CITY_COUNTY.get(code, code)
    return code if code in COUNTIES else ""


def gleif_date(v: str) -> str:
    """GLEIF stores Budapest midnight as UTC (`…T23:00:00Z`): evening -> next day."""
    if not v:
        return ""
    try:
        dt = datetime.fromisoformat(v.replace("Z", "+00:00"))
    except ValueError:
        return v[:10]
    d: date = dt.date() + timedelta(days=1) if dt.hour >= 20 else dt.date()
    return d.isoformat()


def from_vies(res: dict[str, Any]) -> dict[str, str]:
    """VIES answer -> registered name, city, Budapest by postcode, flags. {} = unknown."""
    if not res or res.get("isValid") is not True:
        return {}
    name = str(res.get("name") or "").strip()
    out: dict[str, str] = {"registered_name": name if name != "---" else ""}
    m = POSTCODE_CITY.search(str(res.get("address") or "").strip())
    if m:
        out["hq_city"] = m.group(2).strip().title()
        if m.group(1).startswith("1"):  # 1xxx is Budapest and only Budapest
            out["hq_region_code"] = "HU-BU"
    out["registry_flags"] = ";".join(status_flags(name))
    return out


def from_gleif(res: dict[str, Any], *, name: str = "", cg: str = "") -> dict[str, str]:
    """The one GLEIF record whose name (case-insensitive) or Cg. digits match exactly."""
    want_name = fold(name).lower().strip()
    want_cg = re.sub(r"\D", "", cg)
    hits = []
    for rec in (res or {}).get("data") or []:
        ent = (rec.get("attributes") or {}).get("entity") or {}
        if (ent.get("legalAddress") or {}).get("country") != "HU":
            continue
        got_name = fold(str((ent.get("legalName") or {}).get("name") or "")).lower().strip()
        got_cg = re.sub(r"\D", "", str(ent.get("registeredAs") or ""))
        if (want_cg and got_cg == want_cg) or (not want_cg and want_name
                                                and got_name == want_name):
            hits.append(ent)
    active = [e for e in hits if e.get("status") == "ACTIVE"]
    if len(active) == 1:
        ent = active[0]
    elif len(hits) == 1:
        ent = hits[0]
    else:
        return {}  # none, or ambiguous: never guess
    addr = ent.get("legalAddress") or {}
    cgnum = str(ent.get("registeredAs") or "")
    elf = str((ent.get("legalForm") or {}).get("id") or "")
    region = county(str(addr.get("region") or ""))
    digits = re.sub(r"\D", "", cgnum)
    if not region and len(digits) == 10:
        region = COURT_REGION.get(digits[:2], "")
    founded = gleif_date(str(ent.get("creationDate") or ""))
    out = {"registration_number": cgnum, "hq_city": str(addr.get("city") or "").title(),
           "hq_region_code": region, "founded_on": founded}
    form = ELF.get(elf) or (CG_FORM.get(digits[2:4]) if len(digits) == 10 else None)
    if form:
        out["legal_form"], out["legal_form_class"] = form
    return {k: v for k, v in out.items() if v}


class ViesSource(Source):
    name = "hu-vies"
    search_unavailable = NO_SEARCH
    country = "HU"
    currency = "HUF"
    language = "hu"
    industry_scheme = "TEÁOR"
    id_label = "adószám"
    has_details = True
    provides = ("NO search (all free HU registries are CAPTCHA-gated); by adószám: VIES name, "
                "city, liquidation/insolvency from the name; GLEIF legal form, county, founded")

    def regions(self) -> dict[str, str]:
        return dict(COUNTIES)

    def search(self, q: Query, log: Log) -> Iterator[dict[str, str]]:
        raise SourceError(NO_SEARCH)
        yield {}  # pragma: no cover — makes this a generator, as the contract expects

    def vies(self, base: str) -> dict[str, Any] | None:
        """Raw VIES answer, or None when the member-state service is busy/down."""
        for attempt in range(3):
            try:
                res = self.http_json(f"{VIES}/{base}")
            except (SourceError, RuntimeError):
                return None
            time.sleep(DELAY)
            if not isinstance(res, dict) or res.get("userError") not in VIES_RETRY:
                return res if isinstance(res, dict) else None
            time.sleep(2 * (attempt + 1))
        return None

    def gleif(self, *, name: str = "", cg: str = "") -> dict[str, str]:
        if cg:
            params = {"filter[entity.registeredAs]": cg}
        elif name:
            params = {"filter[entity.legalName]": name,
                      "filter[entity.legalAddress.country]": "HU"}
        else:
            return {}
        res: Any = {}
        with contextlib.suppress(SourceError, RuntimeError):
            res = self.http_json(f"{GLEIF}?{urllib.parse.urlencode(params)}")
        time.sleep(DELAY)
        return from_gleif(res if isinstance(res, dict) else {}, name=name, cg=cg)

    def details(self, row: dict[str, str]) -> dict[str, str]:
        """VIES (1 call) + GLEIF by exact registered name (1 call). Fills only empty columns."""
        parts = tax_parts(str(row.get("company_id") or ""))
        if not parts:
            return {}
        res = self.vies(parts[0])
        v = from_vies(res or {})
        name = v.get("registered_name") or str(row.get("name") or "")
        g = self.gleif(name=name)
        found = {**{k: x for k, x in v.items() if x}, **g}
        out: dict[str, str] = {}
        for col in ("hq_city", "hq_region_code", "legal_form", "legal_form_class", "founded_on"):
            if found.get(col) and not row.get(col):
                out[col] = found[col]
        if not row.get("legal_form") and "legal_form" not in out:
            form = form_from_name(name)
            if form:
                out["legal_form"], out["legal_form_class"] = form
        if out.get("hq_region_code"):
            out["hq_region"] = COUNTIES[out["hq_region_code"]]
        if out.get("founded_on"):
            age = age_years(out["founded_on"])
            out["company_age_years"] = str(age) if age is not None else ""
        flags = [f for f in str(row.get("registry_flags") or "").split(";") if f]
        for f in v.get("registry_flags", "").split(";"):
            if f and f not in flags:
                flags.append(f)
        if flags:
            out["registry_flags"] = ";".join(flags)
        return out

    def registry_flags(self, company_id: str) -> list[str] | None:
        """From the live NAV name in VIES. None = not in VIES (no EU VAT id) or VIES down."""
        parts = tax_parts(company_id)
        if not parts:
            return None
        res = self.vies(parts[0])
        if not res or res.get("isValid") is not True:
            return None
        return status_flags(str(res.get("name") or ""))

    def normalize(self, row: dict[str, str]) -> None:
        """Offline: adószám -> törzsszám + county, legal form and status from the name."""
        super().normalize(row)
        parts = tax_parts(str(row.get("company_id") or ""))
        if parts:
            row["company_id"] = parts[0]
            region = TAX_REGION.get(parts[1], "")
            if region and not row.get("hq_region_code"):
                row["hq_region_code"] = region
        if row.get("hq_region_code") and not row.get("hq_region"):
            row["hq_region"] = COUNTIES.get(county(row["hq_region_code"]), "")
        name = str(row.get("name") or "")
        if not row.get("legal_form") and name:
            form = form_from_name(name)
            if form:
                row["legal_form"], row["legal_form_class"] = form
        if not row.get("legal_form_class") and row.get("legal_form"):
            form = form_from_name(row["legal_form"])
            row["legal_form_class"] = form[1] if form else "other"
        flags = [f for f in str(row.get("registry_flags") or "").split(";") if f]
        for f in status_flags(name):
            if f not in flags:
                flags.append(f)
        row["registry_flags"] = ";".join(flags)
        if not row.get("industry_code_count") and row.get("industry_codes"):
            row["industry_code_count"] = str(len(row["industry_codes"].split(";")))
        if row.get("founded_on") and not row.get("company_age_years"):
            age = age_years(row["founded_on"])
            row["company_age_years"] = str(age) if age is not None else ""

    def selftest(self) -> str:
        res = self.vies("10773381")  # Magyar Telekom Nyrt.
        if not res or res.get("isValid") is not True:
            raise RuntimeError(f"VIES HU did not confirm 10773381: {res}")
        return f"{res.get('name')} (10773381)"
