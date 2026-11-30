"""Slovakia — RPO (Register právnických osôb, ŠÚ SR) + RÚZ (Register účtovných
závierok, MF SR). Both free, no key, CC-BY 4.0 / open data.

Verified against production (2026-11-30):

| What                          | Behaviour                                                 |
|-------------------------------|-----------------------------------------------------------|
| RPO `/rpo/v1/search`          | NO industry-code filter: `mainActivity` is full-text on   |
|                               | the activity NAME, `legalForm` is text (a code -> 400);   |
|                               | hard cap 500 results, `page`/`offset` ignored; results    |
|                               | carry no NACE and no legal form -> unusable for discovery |
| RPO monthly export            | S3 bucket `susr-rpo/batch-init/init_<date>_NNN.json.gz`,  |
|                               | first Saturday of the month, 23 files / ~950 MB gzip, one |
|                               | record per line; files 1-11 current, 12-23 terminated     |
|                               | (2026-11-07: 1.04 M current entities, 394 k companies). Has |
|                               | `statisticalCodes.mainActivity` (SK NACE, 4 digits),      |
|                               | legal form, address (municipality code starts with the   |
|                               | NUTS 3 region `SK0xx`), statutory bodies, legalStatuses  |
| -> discovery                  | streamed once per export into a local index under         |
|                               | `$GRIZLY_CACHE/sk-rpo/` (~3 min, 45 MB, then free);       |
|                               | queries filter the index on the client                   |
| Industry codes                | PREFIX match on the 4-digit SK NACE class. Longer codes   |
|                               | are cut to 4 digits (`46110` -> `4611`): RPO has no 5th   |
|                               | (national) digit                                          |
| RÚZ `/uctovne-jednotky`       | lists ids; filters `ico`, `dic`, `pravna-forma`,          |
|                               | `zmenene-od` only (`nace`, `kraj` are silently ignored)   |
| RÚZ `/uctovna-jednotka`       | `velkostOrganizacie` = employee band (číselník            |
|                               | `/velkosti-organizacie`), `skNace` 5 digits, `kraj` NUTS3 |
| RÚZ statements                | positional `data` arrays per template (`/sablona?id=`).   |
|                               | Revenue = row "Čistý obrat" of "Výkaz ziskov a strát"   |
|                               | (Úč POD), or the sum of the "Tržby z predaja" rows in the |
|                               | micro template (Úč MUJ, no "Čistý obrat" row); first data |
|                               | column = current period, whole EUR. Anything else (IFRS   |
|                               | PDF only, empty cells) -> no revenue                      |
| Employee band                 | `velkostOrganizacie` is "00" (not stated) for most small  |
|                               | firms -> left empty, never guessed                        |
| Status                        | RPO `legalStatuses`: konkurz, reštrukturalizácia,         |
|                               | vyrovnanie, nútená správa -> `insolvency`; likvidácia,    |
|                               | zrušenie, dedičstvo, pozastavená činnosť -> skipped.      |
|                               | "Bez záznamu" = no status                               |
| Region gaps                   | ~5 % of export addresses lack a municipality code (41 of  |
|                               | 100 in one pull): filled from RÚZ `kraj` in details()     |
| Politeness                    | 0.5 s between RÚZ calls (~5 per company, ~3.5 s)          |
| Website                       | not provided                                              |
"""

from __future__ import annotations

import contextlib
import gzip
import io
import json
import os
import re
import time
import urllib.request
from collections.abc import Iterable, Iterator
from pathlib import Path
from typing import Any

from grizly.schema import FLAG_INSOLVENCY, blank_company
from grizly.sources.base import Log, Query, Source, SourceError, person_name
from grizly.util import age_years, fold

RPO = "https://api.statistics.sk/rpo/v1"
RUZ = "https://www.registeruz.sk/cruz-public/api"
BUCKET = "https://frkqbrydxwdp.compat.objectstorage.eu-frankfurt-1.oraclecloud.com/susr-rpo"
DELAY = 0.2       # RPO API
RUZ_DELAY = 0.5   # RÚZ has no published limit: stay well under 2 req/s
INDEX_VERSION = 1

# NUTS 3 (RPO municipality code prefix, RÚZ `kraj`) -> (ISO 3166-2:SK, name)
KRAJE: dict[str, tuple[str, str]] = {
    "SK010": ("SK-BL", "Bratislavský kraj"), "SK021": ("SK-TA", "Trnavský kraj"),
    "SK022": ("SK-TC", "Trenčiansky kraj"), "SK023": ("SK-NI", "Nitriansky kraj"),
    "SK031": ("SK-ZI", "Žilinský kraj"), "SK032": ("SK-BC", "Banskobystrický kraj"),
    "SK041": ("SK-PV", "Prešovský kraj"), "SK042": ("SK-KI", "Košický kraj"),
}
NUTS_BY_ISO = {iso: nuts for nuts, (iso, _) in KRAJE.items()}

# RÚZ velkostOrganizacie -> (min, max). "00" = not stated.
BANDS: dict[str, tuple[int, int | None]] = {
    "01": (0, 0), "02": (1, 1), "03": (2, 2), "04": (3, 4), "05": (5, 9), "06": (10, 19),
    "07": (20, 24), "11": (25, 49), "12": (50, 99), "21": (100, 149), "22": (150, 199),
    "23": (200, 249), "24": (250, 499), "25": (500, 999), "31": (1000, 1999),
    "32": (2000, 2999), "33": (3000, 3999), "34": (4000, 4999), "35": (5000, 9999),
    "36": (10000, 19999), "37": (20000, 29999), "38": (30000, None),
}

# Legal-status words (folded to ASCII lower case before matching).
INSOLVENT_WORDS = ("konkurz", "restruktur", "vyrovnan", "nutenej sprav")
GONE_WORDS = ("likvid", "zrusen", "zanik", "dedicstv", "vymaz", "pozastaven", "preruseny")
# Statutory-body types that are not people who run the company.
NOT_OFFICERS = ("poveren", "likvid", "spravca", "prokur")


def form_class(code: str) -> str:
    """SK legal form (číselník CL000056) -> canonical class."""
    if not code:
        return ""
    if code[:2] == "10":
        return "sole_trader"          # 101–108 podnikateľ – fyzická osoba
    if code in ("112", "121", "123", "125", "126"):
        return "company"              # s.r.o., a.s., SE, j.s.a.
    if code in ("111", "113"):
        return "partnership"          # v.o.s., k.s.
    if code in ("205", "124"):
        return "cooperative"          # družstvo, európske družstvo
    if code[:1] in ("3", "8"):
        return "public"               # štátne, rozpočtové, príspevkové, obce, kraje
    if code[:1] == "7" or code in ("117", "118", "119", "120", "141"):
        return "nonprofit"            # združenia, cirkvi, nadácie, n. o., poľovnícke
    return "other"                    # 27x spoločenstvá vlastníkov, 0xx zložky, 9xx


def band(lo: int, hi: int | None) -> str:
    if hi is None:
        return f"{lo}+"
    return str(lo) if lo == hi else f"{lo}–{hi}"


def _fold(s: str) -> str:
    return fold(s).lower()


def current(items: Any) -> list[dict[str, Any]]:
    """Entries still valid (no `validTo`), newest first."""
    if not isinstance(items, list):
        return []
    live = [i for i in items if isinstance(i, dict) and not i.get("validTo")]
    return sorted(live, key=lambda i: str(i.get("validFrom") or ""), reverse=True)


def _value(item: dict[str, Any] | None) -> Any:
    return (item or {}).get("value")


def city_name(municipality: str) -> str:
    """`Bratislava - mestská časť Nové Mesto` -> `Bratislava` (what a website says)."""
    return re.split(r"\s+-\s+mestsk[áa] časť", municipality, maxsplit=1)[0].strip()


def officers(bodies: Any) -> list[str]:
    out: list[str] = []
    for b in current(bodies):
        kind = _fold(str((b.get("stakeholderType") or {}).get("value") or ""))
        if any(w in kind for w in NOT_OFFICERS):
            continue
        p = b.get("personName")
        if not isinstance(p, dict):
            continue  # a company as a statutory body
        name = person_name(" ".join(p.get("givenNames") or []),
                           " ".join(p.get("familyNames") or []))
        if name and name not in out:
            out.append(name)
    return out


def index_record(rec: dict[str, Any]) -> dict[str, Any] | None:
    """One RPO export record -> the compact current state grizly needs. None = skip."""
    ident = current(rec.get("identifiers"))
    if not ident or rec.get("termination"):
        return None
    names, forms, addrs = (current(rec.get(k)) for k in ("fullNames", "legalForms", "addresses"))
    addr = addrs[0] if addrs else {}
    muni = addr.get("municipality") or {}
    main = (rec.get("statisticalCodes") or {}).get("mainActivity") or {}
    form = (_value(forms[0]) if forms else None) or {}
    return {
        "i": str(_value(ident[0]) or ""),
        "n": str(_value(names[0]) if names else "").strip(),
        "c": str(main.get("code") or ""),
        "cn": str(main.get("value") or ""),
        "r": str(muni.get("code") or "")[:5],
        "m": str(muni.get("value") or ""),
        "f": str(form.get("code") or ""),
        "fn": str(form.get("value") or ""),
        "e": str(rec.get("establishment") or "")[:10],
        "s": [str(_value(_value(s)) or _value(s) or "") for s in current(rec.get("legalStatuses"))],
        "o": officers(rec.get("statutoryBodies")),
    }


def status_of(statuses: Iterable[str]) -> str:
    """`gone` (skip), `insolvent` (flag) or `` for the current legal statuses."""
    folded = [_fold(s) for s in statuses]
    if any(w in s for s in folded for w in INSOLVENT_WORDS):
        return "insolvent"
    if any(w in s for s in folded for w in GONE_WORDS):
        return "gone"
    return ""


def code_prefixes(codes: Iterable[str]) -> tuple[str, ...]:
    out = []
    for c in codes:
        digits = re.sub(r"\D", "", c)[:4]
        if digits:
            out.append(digits)
    return tuple(dict.fromkeys(out))


def parse_listing(xml: str) -> dict[str, list[str]]:
    """S3 ListObjectsV2 XML -> {export date: [keys]} for the init batches."""
    out: dict[str, list[str]] = {}
    for key in re.findall(r"<Key>([^<]+)</Key>", xml):
        m = re.search(r"init_(\d{4}-\d{2}-\d{2})_\d+\.json\.gz$", key)
        if m:
            out.setdefault(m.group(1), []).append(key)
    return {d: sorted(k) for d, k in out.items()}


def export_records(stream: Iterable[str]) -> Iterator[dict[str, Any]]:
    """Lines of an export file -> records. Line 1 opens `{"exportDate":…,"results":[`."""
    for line in stream:
        line = line.strip().lstrip(",")
        if line.startswith('{"id"'):
            with contextlib.suppress(json.JSONDecodeError):
                yield json.loads(line)


def revenue_from_report(report: dict[str, Any], template: dict[str, Any]) -> int | None:
    """Net turnover, current period, from a RÚZ statement.

    Full template (Úč POD): the row "Čistý obrat". Micro template (Úč MUJ) has no
    such row; there turnover is the sum of the "Tržby z predaja …" rows (goods +
    own products and services), which is how the Accounting Act defines it.
    """
    tables = (report.get("obsah") or {}).get("tabulky") or []
    for t_def, t_data in zip(template.get("tabulky") or [], tables, strict=False):
        if "ziskov" not in _fold(str((t_def.get("nazov") or {}).get("sk") or "")):
            continue
        cols = int(t_def.get("pocetDatovychStlpcov") or 0)
        data = t_data.get("data") or []
        if not cols:
            return None
        rows = [_fold(str((r.get("text") or {}).get("sk") or "")) for r in
                t_def.get("riadky") or []]
        net = [i for i, text in enumerate(rows) if text.startswith("cisty obrat")]
        if net:
            return _cell(data, net[0] * cols)
        sales = [v for i, text in enumerate(rows) if text.startswith("trzby z predaja")
                 if (v := _cell(data, i * cols)) is not None]
        return sum(sales) if sales else None
    return None


def _cell(data: list[Any], at: int) -> int | None:
    raw = str(data[at]).strip().replace(" ", "") if at < len(data) else ""
    try:
        return int(float(raw)) if raw else None
    except ValueError:
        return None


class RpoSource(Source):
    name = "sk-rpo"
    country = "SK"
    currency = "EUR"
    language = "sk"
    industry_scheme = "SK-NACE"
    id_label = "IČO"
    has_details = True
    provides = ("name, SK NACE, region, legal form, founded, officers, insolvency "
                "(monthly RPO export, indexed locally); employee band + published revenue (RÚZ)")

    def __init__(self, user_agent: str, cache_dir: Path | None = None) -> None:
        super().__init__(user_agent)
        base = cache_dir or Path(os.environ.get("GRIZLY_CACHE", "grizly-cache"))
        self.index_dir = base / "sk-rpo"
        self._templates: dict[str, dict[str, Any]] = {}

    def regions(self) -> dict[str, str]:
        return {iso: name for iso, name in KRAJE.values()}

    # ------------------------------------------------------------ RPO export index

    def _get(self, url: str, timeout: int = 60) -> Any:
        req = urllib.request.Request(url, headers={"User-Agent": self.user_agent})
        return urllib.request.urlopen(req, timeout=timeout)

    def latest_export(self) -> tuple[str, list[str]]:
        with self._get(f"{BUCKET}/?list-type=2&prefix=batch-init/") as r:
            exports = parse_listing(r.read().decode("utf-8", errors="replace"))
        if not exports:
            raise RuntimeError("sk-rpo: the RPO export bucket lists no init batch")
        day = max(exports)
        return day, exports[day]

    def index_path(self, log: Log) -> Path:
        """Current local index; builds it when the export is newer than the index."""
        meta_path = self.index_dir / "index.json"
        meta: dict[str, Any] = {}
        with contextlib.suppress(OSError, json.JSONDecodeError):
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        have = self.index_dir / str(meta.get("file") or "-")
        try:
            day, keys = self.latest_export()
        except (OSError, RuntimeError) as e:
            if have.is_file():
                log(f"  ! RPO export list unavailable ({e}); using index from {meta.get('date')}")
                return have
            raise RuntimeError(f"sk-rpo: no local index and the export is unreachable: {e}") \
                from e
        if have.is_file() and meta.get("date") == day and meta.get("v") == INDEX_VERSION:
            return have
        return self.build_index(day, keys, log)

    def build_index(self, day: str, keys: list[str], log: Log) -> Path:
        log(f"  RPO export {day}: building the local index from {len(keys)} files "
            "(once a month, a few minutes)…")
        self.index_dir.mkdir(parents=True, exist_ok=True)
        name = f"index-{day}.tsv.gz"
        tmp = self.index_dir / (name + ".part")
        count = 0
        with gzip.open(tmp, "wt", encoding="utf-8") as out:
            for n, key in enumerate(keys, 1):
                with self._get(f"{BUCKET}/{key}", timeout=300) as resp, \
                        gzip.GzipFile(fileobj=resp) as gz:
                    for rec in export_records(io.TextIOWrapper(gz, encoding="utf-8")):
                        entry = index_record(rec)
                        if entry and entry["i"]:
                            out.write(f"{entry['c']}\t{entry['r']}\t{entry['f']}\t"
                                      f"{json.dumps(entry, ensure_ascii=False)}\n")
                            count += 1
                log(f"    {n}/{len(keys)} files, {count} entities")
        tmp.replace(self.index_dir / name)
        for old in self.index_dir.glob("index-*.tsv.gz"):
            if old.name != name:
                old.unlink()
        (self.index_dir / "index.json").write_text(json.dumps(
            {"date": day, "file": name, "count": count, "v": INDEX_VERSION}), encoding="utf-8")
        return self.index_dir / name

    # ------------------------------------------------------------ search

    def search(self, q: Query, log: Log) -> Iterator[dict[str, str]]:
        prefixes = code_prefixes(q.industry_codes)
        if q.industry_codes and not prefixes:
            raise SourceError(f"sk-rpo: no SK NACE digits in {q.industry_codes}")
        nuts = {NUTS_BY_ISO[r] for r in q.regions if r in NUTS_BY_ISO}
        classes = set(q.legal_form_classes)
        path = self.index_path(log)
        yield from self.search_index(path, prefixes, nuts, classes, log)

    def search_index(self, path: Path, prefixes: tuple[str, ...], nuts: set[str],
                     classes: set[str], log: Log) -> Iterator[dict[str, str]]:
        found = gone = 0
        with gzip.open(path, "rt", encoding="utf-8") as f:
            for line in f:
                code, region, form, payload = line.rstrip("\n").split("\t", 3)
                if prefixes and not code.startswith(prefixes):
                    continue
                if nuts and region not in nuts:
                    continue
                if classes and form_class(form) not in classes:
                    continue
                entry = json.loads(payload)
                state = status_of(entry.get("s") or [])
                if state == "gone":
                    gone += 1
                    continue
                found += 1
                yield self.to_row(entry, insolvent=state == "insolvent")
        log(f"  {found} in the RPO export" + (f", skipped {gone} in liquidation/dissolution"
                                               if gone else ""))

    def to_row(self, e: dict[str, Any], *, insolvent: bool = False) -> dict[str, str]:
        kraj = KRAJE.get(str(e.get("r") or ""))
        code = str(e.get("c") or "")
        founded = str(e.get("e") or "")
        age = age_years(founded)
        form = str(e.get("f") or "")
        row = blank_company([])
        row.update({
            "company_id": str(e.get("i") or ""),
            "country": self.country,
            "name": str(e.get("n") or ""),
            "industry_codes": code,
            "industry_primary": code,
            "industry_code_count": "1" if code else "",
            "industry_scheme": self.industry_scheme,
            "hq_region": kraj[1] if kraj else "",
            "hq_region_code": kraj[0] if kraj else "",
            "hq_city": city_name(str(e.get("m") or "")),
            "legal_form": form,
            "legal_form_class": form_class(form),
            "founded_on": founded,
            "company_age_years": str(age) if age else "",
            "officers": "; ".join(e.get("o") or []),
            "registry_flags": FLAG_INSOLVENCY if insolvent else "",
            "source": self.name,
        })
        return row

    # ------------------------------------------------------------ details (RÚZ)

    def details(self, row: dict[str, str]) -> dict[str, str]:
        """Employee band + latest published revenue from RÚZ. ~5 calls per company."""
        out: dict[str, str] = {}
        with contextlib.suppress(SourceError, RuntimeError):
            unit = self.ruz_unit(row["company_id"])
            if unit:
                out.update(employees_from_unit(unit))
                out.update(self.ruz_revenue(unit))
                kraj = KRAJE.get(str(unit.get("kraj") or ""))
                if kraj and not row.get("hq_region_code"):  # RPO address without a code
                    out["hq_region_code"], out["hq_region"] = kraj
        return out

    def ruz_unit(self, ico: str) -> dict[str, Any]:
        ids = (self.http_json(f"{RUZ}/uctovne-jednotky?zmenene-od=2000-01-01&ico={ico}")
               or {}).get("id") or []
        time.sleep(RUZ_DELAY)
        units = []
        for uid in ids[:3]:
            u = self.http_json(f"{RUZ}/uctovna-jednotka?id={uid}") or {}
            time.sleep(RUZ_DELAY)
            if u and u.get("stav") != "ZMAZANÉ":
                units.append(u)
        units.sort(key=lambda u: str(u.get("datumPoslednejUpravy") or ""))
        return units[-1] if units else {}

    def ruz_revenue(self, unit: dict[str, Any]) -> dict[str, str]:
        ids = sorted(unit.get("idUctovnychZavierok") or [], reverse=True)[:3]
        statements = []
        for sid in ids:  # ids grow over time; the latest year is among the top three
            s = self.http_json(f"{RUZ}/uctovna-zavierka?id={sid}") or {}
            time.sleep(RUZ_DELAY)
            if s.get("idUctovnychVykazov") and not s.get("konsolidovana"):
                statements.append(s)
        statements.sort(key=lambda s: str(s.get("obdobieDo") or ""), reverse=True)
        for s in statements:
            year = str(s.get("obdobieDo") or "")[:4]
            if year < "2009":
                return {}  # before the euro: SKK, not worth a conversion
            for rid in s["idUctovnychVykazov"]:
                report = self.http_json(f"{RUZ}/uctovny-vykaz?id={rid}") or {}
                time.sleep(RUZ_DELAY)
                template = self.template(str(report.get("idSablony") or ""))
                value = revenue_from_report(report, template) if template else None
                if value is not None:
                    return {"revenue": str(value), "revenue_year": year,
                            "revenue_currency": "EUR"}
        return {}

    def template(self, tid: str) -> dict[str, Any]:
        if not tid:
            return {}
        if tid not in self._templates:
            self._templates[tid] = self.http_json(f"{RUZ}/sablona?id={tid}") or {}
            time.sleep(RUZ_DELAY)
        return self._templates[tid]

    # ------------------------------------------------------------ live checks

    def registry_flags(self, company_id: str) -> list[str] | None:
        """Live legal status from the RPO API (the index can be a month old)."""
        try:
            found = self.http_json(f"{RPO}/search?identifier={company_id}")
            results = (found or {}).get("results") or []
            if not results:
                return None
            time.sleep(DELAY)
            rec = self.http_json(f"{RPO}/entity/{results[0]['id']}"
                                 "?showHistoricalData=false&showOrganizationUnits=false")
        except (SourceError, RuntimeError, KeyError):
            return None
        time.sleep(DELAY)
        statuses = [str(_value(_value(s)) or "") for s in current((rec or {}).get(
            "legalStatuses"))]
        return [FLAG_INSOLVENCY] if status_of(statuses) == "insolvent" else []

    def normalize(self, row: dict[str, str]) -> None:
        super().normalize(row)
        if not row.get("legal_form_class") and row.get("legal_form"):
            row["legal_form_class"] = form_class(row["legal_form"])
        if not row.get("hq_region_code") and row.get("hq_region"):
            names = {n: iso for iso, n in self.regions().items()}
            row["hq_region_code"] = names.get(row["hq_region"], "")

    def error_message(self, body: str) -> str:
        try:
            return str(json.loads(body).get("message") or body[:300])
        except (json.JSONDecodeError, AttributeError):
            return body[:300]

    def selftest(self) -> str:
        res = self.http_json(f"{RPO}/search?identifier=31322832")
        first = ((res or {}).get("results") or [{}])[0]
        name = _value((first.get("fullNames") or [{}])[0])
        day, keys = self.latest_export()
        return f"{name} (31322832); RPO export {day}, {len(keys)} files"


def employees_from_unit(unit: dict[str, Any]) -> dict[str, str]:
    b = BANDS.get(str(unit.get("velkostOrganizacie") or ""))
    if not b:
        return {}
    lo, hi = b
    return {"employees_band": band(lo, hi), "employees_min": str(lo),
            "employees_max": "" if hi is None else str(hi)}
