import json
import unittest
from unittest.mock import Mock, patch

from bs4 import BeautifulSoup

from equipment_catalog_mcp.catalog import parse_lifecycle
from equipment_catalog_mcp.server import get_product
from equipment_catalog_mcp.vendors import Iek, Systeme


class LifecycleTests(unittest.TestCase):
    def test_iek_extracts_exact_replacement_and_resolves_official_product_page(self):
        vendor = Iek()
        parent = vendor.homepage + "/products/catalog/group/series/"
        old_url, new_url = parent + "old", parent + "new"
        web = Mock()
        web.page.return_value = (BeautifulSoup("""
            <h1 class="ProductCard_productTitle__1">
                Изделие (снято с производства, замена на новый артикул: NEW-20)
            </h1>
            <span class="ProductArticle_btn-text__1">OLD-10</span>
        """, "html.parser"), old_url)
        item = vendor.product(web, old_url)
        new = vendor.make_product("NEW-20", "Изделие", new_url, {}, [])
        with patch.object(vendor, "by_sku", return_value=new) as exact:
            vendor.enrich_lifecycle(web, item)
        exact.assert_called_once_with(web, "NEW-20")
        self.assertEqual("discontinued", item.lifecycle.status)
        replacement = item.lifecycle.replacements[0]
        self.assertEqual("NEW-20", replacement.sku)
        self.assertEqual(old_url, replacement.source_url)
        self.assertEqual(new_url, replacement.product_url)

    def test_evidence_contains_the_status_even_at_end_of_a_long_description(self):
        lifecycle = parse_lifecycle("OLD1", "https://example.com/old", "prefix " * 50 +
                                    "Референс снят с производства.")
        self.assertIn("снят с производства", lifecycle.evidence)
        self.assertEqual("unknown", parse_lifecycle("X1", "https://example.com", "Не снят с производства").status)
        catalog = parse_lifecycle("OLD1", "https://example.com",
                                  "Выводится из ассортимента, артикул замены NE-MS-INOX")
        self.assertEqual("phasing_out", catalog.status)
        self.assertEqual("NE-MS-INOX", catalog.replacements[0].sku)

    @patch("equipment_catalog_mcp.server.Web")
    def test_pcsp_exact_replacements_include_quantities_and_survive_missing_card(self, context):
        adapter = Systeme()
        web = context.return_value.__enter__.return_value
        web.request.return_value = (json.dumps({"reference": "12027DEK", "isReplaced": True}), adapter.pcsp)
        proof = adapter.replacements_url + "?exact"
        web.page.return_value = (BeautifulSoup("""
            <div id="replacement_references_grid"><table><tbody>
            <tr><td>12027DEK2</td><td>9</td><td>OTHER</td><td>1</td><td></td><td></td><td>01.01.2022</td></tr>
            <tr><td>12027DEK</td><td>2</td><td>12226DEK</td><td>3</td><td></td><td></td><td>09.07.2021</td></tr>
            <tr><td>12027DEK</td><td>2</td><td>AB-102</td><td>1</td><td></td><td></td><td>09.07.2021</td></tr>
            </tbody></table></div>
        """, "html.parser"), proof)
        with patch.object(Systeme, "by_sku", return_value=None):
            answer = get_product("12027DEK", "systeme-electric")
        self.assertEqual([], answer.products)
        row = answer.sources[0]
        self.assertEqual("lifecycle_only", row.status)
        self.assertEqual("withdrawn", row.lifecycle.status)
        first, second = row.lifecycle.replacements
        self.assertEqual(("12226DEK", "2", "3", "09.07.2021"),
                         (first.sku, first.old_quantity, first.quantity, first.effective_date))
        self.assertEqual("AB-102", second.sku)
        self.assertEqual(proof, first.source_url)
        self.assertEqual(adapter.pcsp + "/catalog/view/12226DEK", first.product_url)
