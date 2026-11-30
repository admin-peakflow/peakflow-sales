"""Germany adapter (de-gleif) maps recorded live responses (tests/fixtures, 2026-11-30).

Person names in the fixtures are replaced with fake ones; company data is real.
"""

from __future__ import annotations

import copy
import unittest
import unittest.mock
import urllib.parse
from typing import Any

from grizly.schema import FLAG_INSOLVENCY
from grizly.sources import SourceError
from grizly.sources.base import Query
from grizly.sources.de_gleif import (
    COURTS,
    COURTS_BY_STATE,
    ELF,
    LAENDER,
    QUERY_FORMS,
    GleifSource,
    insolvency_form,
    insolvency_query,
    local_date,
    matching_hits,
    parse_insolvency,
)
from tests.helpers import fixture


def params(url: str) -> dict[str, str]:
    return dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(url).query))


class Mapping(unittest.TestCase):
    def setUp(self) -> None:
        self.src = GleifSource("ua")

    def test_search_record(self) -> None:
        rec = fixture("de_gleif_search.json")["data"][0]
        row = self.src.to_row(rec, "Maschinenbau")
        self.assertEqual(row["company_id"], "3912000BJ05CCORLHG34")
        self.assertEqual(row["name"], "SCHALLINA Maschinenbau GmbH")
        self.assertEqual(row["country"], "DE")
        self.assertEqual((row["hq_region_code"], row["hq_region"]), ("DE-BY", "Bayern"))
        self.assertEqual(row["hq_city"], "Nürnberg")
        self.assertEqual((row["legal_form"], row["legal_form_class"]), ("GmbH", "company"))
        self.assertEqual(row["founded_on"], "1973-10-30")   # 1973-10-29T23:00:00Z
        self.assertEqual(row["industry_codes"], "Maschinenbau")
        self.assertEqual(row["industry_scheme"], "name-keyword")
        self.assertEqual(row["source"], "de-gleif")
        for empty in ("employees_min", "revenue", "officers", "web", "registry_flags"):
            self.assertEqual(row[empty], "", empty)   # GLEIF has none of these: never guessed
        self.assertEqual(self.src.registers[row["company_id"]], ("RA000311", "HRB 2027"))

    def test_sole_trader(self) -> None:
        rec = fixture("de_gleif_search.json")["data"][3]
        row = self.src.to_row(rec, "Maschinenbau")
        self.assertEqual((row["legal_form"], row["legal_form_class"]), ("e.K.", "sole_trader"))

    def test_no_keyword_no_industry_code(self) -> None:
        row = self.src.to_row(fixture("de_gleif_search.json")["data"][0], "*")
        self.assertEqual((row["industry_codes"], row["industry_code_count"]), ("", ""))

    def test_missing_region_comes_from_register_court(self) -> None:
        rec = fixture("de_gleif_record.json")["data"]
        self.assertIsNone(rec["attributes"]["entity"]["legalAddress"]["region"])
        row = self.src.to_row(rec)
        self.assertEqual(row["hq_region_code"], "DE-BE")   # Amtsgericht Charlottenburg
        self.assertEqual(row["founded_on"], "2021-09-26")   # 2021-09-25T21:00:00Z

    def test_other_legal_form(self) -> None:
        rec = copy.deepcopy(fixture("de_gleif_search.json")["data"][0])
        rec["attributes"]["entity"]["legalForm"] = {"id": "8888", "other": "Anstalt"}
        row = self.src.to_row(rec)
        self.assertEqual((row["legal_form"], row["legal_form_class"]), ("Anstalt", "other"))

    def test_local_date(self) -> None:
        self.assertEqual(local_date("1990-07-18T22:00:00Z"), "1990-07-19")
        self.assertEqual(local_date("2026-11-30T06:40:12Z"), "2026-11-30")
        self.assertEqual(local_date(None), "")

    def test_tables(self) -> None:
        self.assertEqual(len(LAENDER), 16)
        self.assertTrue(all(c.startswith("DE-") for c in LAENDER))
        self.assertEqual(set(COURTS_BY_STATE), set(LAENDER))
        self.assertTrue(all(COURTS_BY_STATE[s] for s in LAENDER))
        self.assertTrue(all(state in LAENDER for _, state in COURTS.values()))
        self.assertEqual(len(ELF), 31)
        self.assertIn("2HBR", QUERY_FORMS["company"])
        self.assertIn("RA000362", COURTS)   # court of the e.K. in the fixture

    def test_regions_resolve(self) -> None:
        self.assertEqual(self.src.resolve_regions(["bayern", "DE-BE", "Thüringen"]),
                         {"DE-BY", "DE-BE", "DE-TH"})
        self.assertEqual(self.src.resolve_regions(["sachsen"]), {"DE-SN"})
        with self.assertRaises(SourceError):
            self.src.resolve_regions(["moravia"])

    def test_normalize(self) -> None:
        row = {"company_id": "x", "hq_region": "Hessen", "legal_form": "UG"}
        self.src.normalize(row)
        self.assertEqual(row["hq_region_code"], "DE-HE")
        self.assertEqual(row["legal_form_class"], "company")
        self.assertEqual(row["industry_scheme"], "name-keyword")


class Search(unittest.TestCase):
    def test_two_passes_cursor_paging_and_client_region(self) -> None:
        page = fixture("de_gleif_search.json")
        moved = copy.deepcopy(page["data"][1])
        moved["id"] = "MOVED0000000000000000"
        moved["attributes"]["entity"]["legalAddress"]["region"] = "DE-BW"
        gone = copy.deepcopy(page["data"][2])
        gone["id"] = "GONE00000000000000000"
        gone["attributes"]["entity"]["legalName"]["name"] = "Alt Maschinenbau GmbH i.L."
        nextpage = {"meta": page["meta"], "links": {}, "data": [moved, gone]}
        court = {"meta": {"pagination": {"total": 1}}, "links": {},
                 "data": [fixture("de_gleif_record.json")["data"]]}
        urls: list[str] = []

        def fake(url: str, payload: object = None) -> Any:
            urls.append(url)
            p = params(url)
            if "filter[entity.registeredAt]" in p:
                return court
            return page if p.get("page[cursor]") == "*" else nextpage

        src = GleifSource("ua")
        log: list[str] = []
        with unittest.mock.patch.object(src, "http_json", side_effect=fake), \
                unittest.mock.patch("time.sleep"):
            rows = list(src.search(Query(["Maschinenbau"], regions={"DE-BY"},
                                         legal_form_classes=["company"]), log.append))
        first = params(urls[0])
        self.assertEqual(first["filter[entity.addresses.region]"], "DE-BY")
        self.assertEqual(first["filter[entity.legalName]"], "Maschinenbau")
        self.assertEqual(first["filter[entity.status]"], "ACTIVE")
        self.assertIn("2HBR", first["filter[entity.legalForm]"].split(","))
        self.assertNotIn("OL20", first["filter[entity.legalForm]"].split(","))
        self.assertEqual(urls[1], page["links"]["next"])   # cursor followed
        court_q = params(urls[2])
        self.assertEqual(court_q["filter[entity.addresses.region]"], "!DE-BY")
        self.assertIn("RA000304", court_q["filter[entity.registeredAt]"].split(","))  # München
        ids = [r["company_id"] for r in rows]
        # 4 in DE-BY; the moved one (DE-BW) and the one in liquidation are dropped;
        # the Berlin record of the court pass has no region and gets DE-BE -> dropped
        self.assertEqual(ids, [d["id"] for d in page["data"]])
        self.assertIn("  skipped 1 in liquidation/insolvency (by name)", log)

    def test_whole_region_without_keyword(self) -> None:
        calls: list[str] = []

        def fake(url: str, payload: object = None) -> Any:
            calls.append(url)
            return {"meta": {"pagination": {"total": 0}}, "links": {}, "data": []}

        src = GleifSource("ua")
        with unittest.mock.patch.object(src, "http_json", side_effect=fake), \
                unittest.mock.patch("time.sleep"):
            list(src.search(Query(["*"]), lambda _: None))
        self.assertEqual(len(calls), 1)
        self.assertNotIn("filter[entity.legalName]", params(calls[0]))
        self.assertNotIn("filter[entity.addresses.region]", params(calls[0]))


class Insolvency(unittest.TestCase):
    def test_query_from_register(self) -> None:
        self.assertEqual(insolvency_query("RA000217", "HRB 233947 B"),
                         {"court": "F1103R", "kind": "HRB", "number": "233947"})
        self.assertEqual(insolvency_query("RA000222", "HRB 32679HB"),
                         {"court": COURTS["RA000222"][0], "kind": "HRB", "number": "32679"})
        self.assertIsNone(insolvency_query("RA999999", "HRB 1"))
        self.assertIsNone(insolvency_query("RA000217", ""))

    def test_form_fields(self) -> None:
        data = insolvency_form("vs", {"court": "F1103R", "kind": "HRB", "number": "233947"})
        self.assertEqual(data["frm_suche:ir_registereintrag:som_registergericht:mysom"], "F1103R")
        self.assertEqual(data["frm_suche:ir_registereintrag:itx_registernummer"], "233947")
        self.assertEqual(data["jakarta.faces.ViewState"], "vs")

    def test_parse_hit_and_none(self) -> None:
        fx = fixture("de_insolvenz.json")
        hits = parse_insolvency(fx["hit_berlin_HRB_233947"])
        assert hits is not None
        self.assertEqual(len(hits), 3)
        self.assertEqual(hits[0]["schuldner"], "everyone energy GmbH")
        self.assertEqual(hits[0]["register"], "Berlin, HRB 233947")
        q = {"court": "F1103R", "kind": "HRB", "number": "233947"}
        self.assertEqual(len(matching_hits(hits, q)), 3)
        self.assertEqual(matching_hits(hits, dict(q, number="23394")), [])
        self.assertEqual(parse_insolvency(fx["none_nuernberg_HRB_2027"]), [])
        self.assertIsNone(parse_insolvency("<html>Wartungsarbeiten</html>"))

    def test_registry_flags_and_details(self) -> None:
        fx = fixture("de_insolvenz.json")
        src = GleifSource("ua")
        rec = fixture("de_gleif_record.json")
        with unittest.mock.patch.object(src, "http_json", return_value=rec), \
                unittest.mock.patch.object(src, "insolvency_page",
                                           return_value=fx["hit_berlin_HRB_233947"]), \
                unittest.mock.patch("time.sleep"):
            self.assertEqual(src.registry_flags("8945000SMLA0Y5CLME85"), [FLAG_INSOLVENCY])
            out = src.details({"company_id": "8945000SMLA0Y5CLME85", "registry_flags": ""})
        self.assertEqual(out, {"registry_flags": FLAG_INSOLVENCY})
        with unittest.mock.patch.object(src, "insolvency_page",
                                        return_value=fx["none_nuernberg_HRB_2027"]):
            self.assertEqual(src.registry_flags("8945000SMLA0Y5CLME85"), [])
        with unittest.mock.patch.object(src, "insolvency_page", return_value="<html/>"):
            self.assertIsNone(src.registry_flags("8945000SMLA0Y5CLME85"))
        fresh = GleifSource("ua")
        with unittest.mock.patch.object(fresh, "http_json", return_value={}), \
                unittest.mock.patch("time.sleep"):
            self.assertIsNone(fresh.registry_flags("UNKNOWN"))

    def test_portal_form_is_found(self) -> None:
        head = fixture("de_insolvenz.json")["search_form_head"]
        self.assertIn('id="frm_suche"', head)
        self.assertIn('name="jakarta.faces.ViewState"', head)


if __name__ == "__main__":
    unittest.main()
