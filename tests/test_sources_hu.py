"""Hungary adapter maps recorded live responses (tests/fixtures/hu_*.json, 2026-11-30).

Only companies are in the fixtures (no natural persons). VIES: Magyar Telekom
(valid), Adu Alba Kft. "felszámolás alatt", TOP 21. Kft. "végelszámolás alatt",
an adószám without EU VAT id (invalid). GLEIF: Magyar Telekom by name, and the
fuzzy `registeredAs` answer for 09-09-003215 (also returns 06-09-003215).
"""

from __future__ import annotations

import unittest
import unittest.mock
from typing import Any

from grizly.schema import FLAG_INSOLVENCY
from grizly.sources import SourceError
from grizly.sources import hu_vies as hu
from grizly.sources.base import Query
from tests.helpers import fixture


class TaxNumber(unittest.TestCase):
    def test_forms_of_adoszam(self) -> None:
        self.assertEqual(hu.tax_parts("10773381-4-44"), ("10773381", "44"))
        self.assertEqual(hu.tax_parts("12871351242"), ("12871351", "42"))
        self.assertEqual(hu.tax_parts("HU10484878"), ("10484878", ""))
        self.assertEqual(hu.tax_parts(" 13055756 "), ("13055756", ""))

    def test_check_digit(self) -> None:
        for base in ("10773381", "10484878", "13055756", "12871351", "32820333"):
            self.assertTrue(hu.valid_base(base), base)
        self.assertFalse(hu.valid_base("12345678"))
        self.assertIsNone(hu.tax_parts("12345678-2-42"))
        self.assertIsNone(hu.tax_parts("x-example.hu"))

    def test_area_code_to_county(self) -> None:
        self.assertEqual(hu.TAX_REGION["07"], "HU-FE")
        self.assertEqual(hu.TAX_REGION["27"], "HU-FE")
        self.assertEqual(hu.TAX_REGION["14"], "HU-SO")
        self.assertEqual(hu.TAX_REGION["16"], "HU-JN")
        self.assertEqual(hu.TAX_REGION["42"], "HU-BU")
        self.assertNotIn("44", hu.TAX_REGION)  # large taxpayers: any county
        self.assertNotIn("51", hu.TAX_REGION)
        self.assertEqual(hu.COURT_REGION["01"], "HU-BU")
        self.assertEqual(hu.COURT_REGION["13"], "HU-PE")
        self.assertEqual(hu.COURT_REGION["20"], "HU-ZA")


class Vies(unittest.TestCase):
    def test_valid_company(self) -> None:
        out = hu.from_vies(fixture("hu_vies.json")["valid"])
        self.assertEqual(out["hq_city"], "Budapest")
        self.assertEqual(out["hq_region_code"], "HU-BU")  # postcode 1097
        self.assertEqual(out["registry_flags"], "")

    def test_court_status_suffix_becomes_flag(self) -> None:
        v = fixture("hu_vies.json")
        self.assertEqual(hu.from_vies(v["felszamolas"])["registry_flags"], FLAG_INSOLVENCY)
        out = hu.from_vies(v["vegelszamolas"])
        self.assertEqual(out["registry_flags"], hu.FLAG_LIQUIDATION)
        self.assertEqual(out["hq_city"], "Budapest")

    def test_outside_budapest_city_only(self) -> None:
        out = hu.from_vies(fixture("hu_vies.json")["felszamolas"])
        self.assertEqual(out["hq_city"], "Székesfehérvár")
        self.assertNotIn("hq_region_code", out)  # postcode 8000 is not mapped: no guessing

    def test_invalid_is_unknown(self) -> None:
        self.assertEqual(hu.from_vies(fixture("hu_vies.json")["invalid"]), {})

    def test_abbreviated_suffixes(self) -> None:
        self.assertEqual(hu.status_flags('Márk-Solar Kft. "f. a."'), [FLAG_INSOLVENCY])
        self.assertEqual(hu.status_flags('Plora Kft. "v.a."'), [hu.FLAG_LIQUIDATION])
        self.assertEqual(hu.status_flags("Minta Kft. cs.a."), [FLAG_INSOLVENCY])
        self.assertEqual(hu.status_flags("F.A. Trade Kft."), [])
        self.assertEqual(hu.status_flags("Felszámolás Tanácsadó Kft."), [])


class Gleif(unittest.TestCase):
    def test_exact_name_match(self) -> None:
        g = fixture("hu_gleif.json")["telekom"]
        name = fixture("hu_vies.json")["valid"]["name"]  # upper case, as VIES sends it
        out = hu.from_gleif(g, name=name)
        self.assertEqual(out["registration_number"], "01-10-041928")
        self.assertEqual(out["hq_region_code"], "HU-BU")
        self.assertEqual(out["legal_form_class"], "company")
        self.assertEqual(out["founded_on"], "1992-10-21")  # 1992-10-20T23:00:00Z

    def test_other_name_is_not_taken(self) -> None:
        self.assertEqual(hu.from_gleif(fixture("hu_gleif.json")["telekom"], name="Telekom"), {})
        self.assertEqual(hu.from_gleif(fixture("hu_gleif.json")["none"], name="X"), {})

    def test_fuzzy_registered_as_is_filtered(self) -> None:
        g = fixture("hu_gleif.json")["debrecen"]
        self.assertEqual(len(g["data"]), 2)  # GLEIF returned 06-09-003215 too
        out = hu.from_gleif(g, cg="09-09-003215")
        self.assertEqual(out["hq_city"], "Debrecen")
        self.assertEqual(out["hq_region_code"], "HU-HB")  # HU-DE city -> Hajdú-Bihar
        self.assertEqual(out["legal_form"], "Kft.")
        other = hu.from_gleif(g, cg="06-09-003215")
        self.assertEqual(other["hq_region_code"], "HU-CS")

    def test_dates(self) -> None:
        self.assertEqual(hu.gleif_date("1995-05-03T00:00:00Z"), "1995-05-03")
        self.assertEqual(hu.gleif_date("1923-10-01T05:00:00Z"), "1923-10-01")
        self.assertEqual(hu.gleif_date(""), "")


class Adapter(unittest.TestCase):
    src = hu.ViesSource("ua")

    def test_regions_are_19_counties_and_budapest(self) -> None:
        r = self.src.regions()
        self.assertEqual(len(r), 20)
        self.assertTrue(all(c.startswith("HU-") for c in r))
        self.assertEqual(self.src.resolve_regions(["budapest", "pest", "HU-GS", "borsod"]),
                         {"HU-BU", "HU-PE", "HU-GS", "HU-BZ"})
        with self.assertRaises(SourceError):
            self.src.resolve_regions(["bavaria"])

    def test_search_is_refused_not_faked(self) -> None:
        with self.assertRaises(SourceError) as cm:
            list(self.src.search(Query(["62.01"]), print))
        self.assertIn("CAPTCHA", str(cm.exception))

    def test_normalize_imported_row(self) -> None:
        row = {"company_id": "13055756-2-07", "name": 'Adu Alba Kft. "f.a."'}
        self.src.normalize(row)
        self.assertEqual(row["company_id"], "13055756")
        self.assertEqual(row["hq_region_code"], "HU-FE")
        self.assertEqual(row["hq_region"], "Fejér")
        self.assertEqual((row["legal_form"], row["legal_form_class"]), ("Kft.", "company"))
        self.assertEqual(row["registry_flags"], FLAG_INSOLVENCY)
        self.assertEqual((row["country"], row["industry_scheme"]), ("HU", "TEÁOR"))

    def test_normalize_leaves_foreign_ids(self) -> None:
        row = {"company_id": "x-example-hu", "name": "Példa Nonprofit Kft."}
        self.src.normalize(row)
        self.assertEqual(row["company_id"], "x-example-hu")
        self.assertEqual(row["legal_form_class"], "nonprofit")
        self.assertNotIn("hq_region_code", row)

    def test_legal_forms_from_names(self) -> None:
        cases = {"MAGYAR TELEKOM TÁVKÖZLÉSI NYILVÁNOSAN MŰKÖDŐ RÉSZVÉNYTÁRSASÁG": "Nyrt.",
                 "Bumbinvest Zrt.": "Zrt.", "Kovács és Társa Bt.": "Bt.",
                 "Alfa Kkt.": "Kkt.", "Tejtermelő Szövetkezet": "Szövetkezet"}
        for name, short in cases.items():
            form = hu.form_from_name(name)
            self.assertIsNotNone(form, name)
            assert form is not None
            self.assertEqual(form[0], short, name)

    def _fake(self, url: str, payload: dict[str, Any] | None = None) -> Any:
        if "vies" in url:
            return fixture("hu_vies.json")["valid"]
        return fixture("hu_gleif.json")["telekom"]

    def test_details_fill_only_empty_columns(self) -> None:
        row = {"company_id": "10773381", "name": "Magyar Telekom Nyrt.", "hq_city": "Bp.",
               "legal_form": "", "registry_flags": ""}
        with unittest.mock.patch.object(self.src, "http_json", side_effect=self._fake), \
                unittest.mock.patch("time.sleep"):
            out = self.src.details(row)
        self.assertNotIn("hq_city", out)
        self.assertEqual(out["hq_region_code"], "HU-BU")
        self.assertEqual(out["legal_form_class"], "company")
        self.assertEqual(out["founded_on"], "1992-10-21")
        self.assertNotIn("registry_flags", out)

    def test_registry_flags_live_and_unknown(self) -> None:
        v = fixture("hu_vies.json")
        with unittest.mock.patch.object(self.src, "http_json", return_value=v["vegelszamolas"]), \
                unittest.mock.patch("time.sleep"):
            self.assertEqual(self.src.registry_flags("12871351"), [hu.FLAG_LIQUIDATION])
        with unittest.mock.patch.object(self.src, "http_json", return_value=v["invalid"]), \
                unittest.mock.patch("time.sleep"):
            self.assertIsNone(self.src.registry_flags("25792511"))
        busy = {**v["valid"], "isValid": False, "userError": "MS_MAX_CONCURRENT_REQ"}
        with unittest.mock.patch.object(self.src, "http_json", return_value=busy), \
                unittest.mock.patch("time.sleep"):
            self.assertIsNone(self.src.registry_flags("10773381"))
        self.assertIsNone(self.src.registry_flags("x-example-hu"))


if __name__ == "__main__":
    unittest.main()
