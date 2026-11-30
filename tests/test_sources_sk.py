"""Slovakia adapter: RPO export record -> index -> row; RÚZ size band and revenue.

Fixtures recorded live 2026-11-30 (company 36350681); people's names are fake.
"""

from __future__ import annotations

import copy
import gzip
import json
import tempfile
import unittest
import unittest.mock
from pathlib import Path
from typing import Any

from grizly.schema import FLAG_INSOLVENCY
from grizly.sources import SourceError, for_country, get, sk_rpo
from tests.helpers import fixture

UA = "ua"


def write_index(path: Path, records: list[dict[str, Any]]) -> None:
    with gzip.open(path, "wt", encoding="utf-8") as f:
        for rec in records:
            e = sk_rpo.index_record(rec)
            assert e is not None
            f.write(f"{e['c']}\t{e['r']}\t{e['f']}\t{json.dumps(e, ensure_ascii=False)}\n")


class Record(unittest.TestCase):
    rec = fixture("sk_rpo_record.json")

    def test_index_record_keeps_current_state(self) -> None:
        e = sk_rpo.index_record(self.rec)
        assert e is not None
        self.assertEqual(e["i"], "36350681")
        self.assertEqual(e["c"], "4690")
        self.assertEqual(e["r"], "SK022")          # Trenčiansky kraj
        self.assertEqual(e["f"], "112")
        self.assertEqual(e["o"], ["Ján Testovací"])  # konateľ; stakeholders are owners

    def test_row(self) -> None:
        e = sk_rpo.index_record(self.rec)
        assert e is not None
        row = sk_rpo.RpoSource(UA).to_row(e)
        self.assertEqual(row["country"], "SK")
        self.assertEqual(row["hq_region_code"], "SK-TC")
        self.assertEqual(row["hq_city"], "Považská Bystrica")
        self.assertEqual(row["legal_form_class"], "company")
        self.assertEqual(row["industry_scheme"], "SK-NACE")
        self.assertEqual(row["founded_on"], "2006-01-12")
        self.assertEqual(row["source"], "sk-rpo")

    def test_terminated_and_idless_records_are_skipped(self) -> None:
        gone = copy.deepcopy(self.rec)
        gone["termination"] = "2020-01-01"
        self.assertIsNone(sk_rpo.index_record(gone))
        self.assertIsNone(sk_rpo.index_record({"id": 1, "identifiers": []}))

    def test_old_values_are_ignored(self) -> None:
        rec = copy.deepcopy(self.rec)
        rec["fullNames"].insert(0, {"value": "Old name", "validFrom": "1999-01-01",
                                    "validTo": "2005-12-31"})
        e = sk_rpo.index_record(rec)
        assert e is not None
        self.assertEqual(e["n"], "motogp, s. r. o.")

    def test_city_without_city_district(self) -> None:
        self.assertEqual(sk_rpo.city_name("Bratislava - mestská časť Nové Mesto"), "Bratislava")
        self.assertEqual(sk_rpo.city_name("Košice - mestská časť Juh"), "Košice")
        self.assertEqual(sk_rpo.city_name("Žilina"), "Žilina")

    def test_status(self) -> None:
        self.assertEqual(sk_rpo.status_of(["V konkurze"]), "insolvent")
        self.assertEqual(sk_rpo.status_of(["V reštrukturalizácii"]), "insolvent")
        self.assertEqual(sk_rpo.status_of(["V likvidácii"]), "gone")
        self.assertEqual(sk_rpo.status_of(["V konaní o prejednaní dedičstva"]), "gone")
        self.assertEqual(sk_rpo.status_of(["Pozastavený výkon činnosti"]), "gone")
        self.assertEqual(sk_rpo.status_of(["Vo vyrovnaní"]), "insolvent")
        self.assertEqual(sk_rpo.status_of(["Bez záznamu"]), "")
        self.assertEqual(sk_rpo.status_of([]), "")

    def test_legal_form_classes(self) -> None:
        cases = {"101": "sole_trader", "112": "company", "121": "company", "111": "partnership",
                 "205": "cooperative", "331": "public", "701": "nonprofit", "421": "other",
                 "271": "other", "120": "nonprofit", "801": "public", "125": "company"}
        for code, cls in cases.items():
            self.assertEqual(sk_rpo.form_class(code), cls, code)

    def test_export_lines(self) -> None:
        lines = ['{"exportDate":"2026-11-07","results":[',
                 json.dumps(self.rec), "," + json.dumps(self.rec), "]}"]
        self.assertEqual(len(list(sk_rpo.export_records(lines))), 2)

    def test_listing_picks_init_batches(self) -> None:
        xml = ("<Key>batch-init/init_2026-10-04_001.json.gz</Key>"
               "<Key>batch-init/init_2026-11-07_002.json.gz</Key>"
               "<Key>batch-init/init_2026-11-07_001.json.gz</Key>"
               "<Key>batch-daily/actual_2026-11-08.json.gz</Key>")
        got = sk_rpo.parse_listing(xml)
        self.assertEqual(max(got), "2026-11-07")
        self.assertEqual(got["2026-11-07"], ["batch-init/init_2026-11-07_001.json.gz",
                                             "batch-init/init_2026-11-07_002.json.gz"])


class Search(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "index.tsv.gz"
        base = fixture("sk_rpo_record.json")
        ba = copy.deepcopy(base)
        ba["identifiers"][0]["value"] = "11111111"
        ba["addresses"][0]["municipality"]["code"] = "SK0103529346"  # Bratislava
        trader = copy.deepcopy(base)
        trader["identifiers"][0]["value"] = "22222222"
        trader["legalForms"][0]["value"]["code"] = "101"
        liquid = copy.deepcopy(base)
        liquid["identifiers"][0]["value"] = "33333333"
        liquid["legalStatuses"] = [{"value": {"code": "9", "value": "V likvidácii"},
                                    "validFrom": "2026-01-01"}]
        bankrupt = copy.deepcopy(base)
        bankrupt["identifiers"][0]["value"] = "44444444"
        bankrupt["legalStatuses"] = [{"value": {"code": "3", "value": "V konkurze"},
                                      "validFrom": "2026-01-01"}]
        other = copy.deepcopy(base)
        other["identifiers"][0]["value"] = "55555555"
        other["statisticalCodes"]["mainActivity"]["code"] = "6201"
        write_index(self.path, [base, ba, trader, liquid, bankrupt, other])
        self.src = sk_rpo.RpoSource(UA, cache_dir=Path(self.tmp.name))

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def ids(self, codes: list[str], regions: set[str] | None = None,
            classes: set[str] | None = None) -> list[str]:
        rows = self.src.search_index(self.path, sk_rpo.code_prefixes(codes),
                                     {sk_rpo.NUTS_BY_ISO[r] for r in regions or set()},
                                     classes or set(), lambda _: None)
        return [r["company_id"] for r in rows]

    def test_prefix_and_five_digit_codes(self) -> None:
        both = ["36350681", "11111111", "22222222", "44444444"]
        self.assertEqual(self.ids(["46"]), both)
        self.assertEqual(self.ids(["46900"]), both)  # CZ-style 5 digits cut to the class
        self.assertEqual(self.ids(["62"]), ["55555555"])

    def test_region_and_legal_form(self) -> None:
        self.assertEqual(self.ids(["46"], {"SK-BL"}), ["11111111"])
        self.assertNotIn("22222222", self.ids(["46"], classes={"company"}))

    def test_liquidation_skipped_insolvency_flagged(self) -> None:
        rows = {r["company_id"]: r for r in self.src.search_index(
            self.path, ("46",), set(), set(), lambda _: None)}
        self.assertNotIn("33333333", rows)
        self.assertEqual(rows["44444444"]["registry_flags"], FLAG_INSOLVENCY)
        self.assertEqual(rows["36350681"]["registry_flags"], "")

    def test_codes_without_digits_are_an_error(self) -> None:
        q = sk_rpo.Query(industry_codes=["wholesale"])
        with self.assertRaises(SourceError):
            list(self.src.search(q, lambda _: None))


class Ruz(unittest.TestCase):
    def test_revenue_is_net_turnover_current_period(self) -> None:
        got = sk_rpo.revenue_from_report(fixture("sk_ruz_report.json"),
                                         fixture("sk_ruz_template.json"))
        self.assertEqual(got, 1258148)

    def test_micro_template_revenue_is_sum_of_sales_rows(self) -> None:
        got = sk_rpo.revenue_from_report(fixture("sk_ruz_report_micro.json"),
                                         fixture("sk_ruz_template_micro.json"))
        self.assertEqual(got, 3429)  # goods row empty + own products and services 3 429

    def test_empty_sales_rows_give_no_revenue(self) -> None:
        report = fixture("sk_ruz_report_micro.json")
        for t in report["obsah"]["tabulky"]:
            t["data"] = ["" for _ in t["data"]]
        self.assertIsNone(sk_rpo.revenue_from_report(report,
                                                     fixture("sk_ruz_template_micro.json")))

    def test_unknown_template_gives_no_revenue(self) -> None:
        self.assertIsNone(sk_rpo.revenue_from_report(fixture("sk_ruz_report.json"), {}))

    def test_employee_band(self) -> None:
        self.assertEqual(sk_rpo.employees_from_unit(fixture("sk_ruz_unit.json")),
                         {"employees_band": "3–4", "employees_min": "3", "employees_max": "4"})
        self.assertEqual(sk_rpo.employees_from_unit({"velkostOrganizacie": "00"}), {})

    def test_details_end_to_end(self) -> None:
        unit = fixture("sk_ruz_unit.json")
        statement = {"id": 6837136, "obdobieDo": "2025-12", "idUctovnychVykazov": [10114602]}
        older = {"id": 6334406, "obdobieDo": "2024-12", "idUctovnychVykazov": [9524491]}

        def fake(url: str, payload: Any = None) -> Any:
            if "uctovne-jednotky" in url:
                return {"id": [478790]}
            if "uctovna-jednotka" in url:
                return unit
            if "uctovna-zavierka?id=6837136" in url:
                return statement
            if "uctovna-zavierka" in url:
                return older
            if "uctovny-vykaz" in url:
                return fixture("sk_ruz_report.json")
            if "sablona" in url:
                return fixture("sk_ruz_template.json")
            raise AssertionError(url)

        src = sk_rpo.RpoSource(UA)
        with unittest.mock.patch.object(src, "http_json", side_effect=fake), \
                unittest.mock.patch("time.sleep"):
            got = src.details({"company_id": "36350681"})
        self.assertEqual(got["revenue"], "1258148")
        self.assertEqual(got["revenue_year"], "2025")
        self.assertEqual(got["revenue_currency"], "EUR")
        self.assertEqual(got["employees_max"], "4")
        self.assertEqual(got["hq_region_code"], "SK-TC")  # RÚZ kraj fills a missing region
        with unittest.mock.patch.object(src, "http_json", side_effect=fake), \
                unittest.mock.patch("time.sleep"):
            kept = src.details({"company_id": "36350681", "hq_region_code": "SK-BL"})
        self.assertNotIn("hq_region_code", kept)


class Registry(unittest.TestCase):
    def test_registered(self) -> None:
        self.assertEqual(get("sk-rpo", UA).country, "SK")
        src = for_country("sk", UA)
        assert src is not None
        self.assertEqual(src.name, "sk-rpo")

    def test_regions_resolve(self) -> None:
        src = sk_rpo.RpoSource(UA)
        self.assertEqual(src.resolve_regions(["bratislavsky", "SK-KI", "Žilinský kraj"]),
                         {"SK-BL", "SK-KI", "SK-ZI"})
        self.assertEqual(len(src.regions()), 8)

    def test_live_insolvency_recheck(self) -> None:
        rec = fixture("sk_rpo_record.json")
        rec["legalStatuses"] = [{"value": {"code": "3", "value": "V konkurze"},
                                 "validFrom": "2026-01-01"}]

        def fake(url: str, payload: Any = None) -> Any:
            return {"results": [{"id": 261131}]} if "/search" in url else rec

        src = sk_rpo.RpoSource(UA)
        with unittest.mock.patch.object(src, "http_json", side_effect=fake), \
                unittest.mock.patch("time.sleep"):
            self.assertEqual(src.registry_flags("36350681"), [FLAG_INSOLVENCY])


if __name__ == "__main__":
    unittest.main()
