import json
import unittest

from equipment_catalog_mcp.catalog import ProductMissing
from equipment_catalog_mcp.indexed_vendors import Hyperline


class HyperlineFixture:
    def __init__(self, sku):
        self.sku = sku

    def request(self, method, url):
        return json.dumps({
            "sku": self.sku,
            "slug": url.rsplit("/", 1)[-1],
            "title": "Кабель U/UTP Cat 6",
            "sections": [{"rows": [
                {"label": "Внешний диаметр", "value": "6.2000"},
                {"label": "Категория (TIA/EIA)", "value": "6"},
            ]}],
        }), url


class TestHyperline(unittest.TestCase):
    def test_exact_product_reads_known_fields_from_official_api_shape(self):
        sku = "UUTP4-C6-S23-IN-LSZH-WH-305"
        product = Hyperline().by_sku(HyperlineFixture(sku), sku)

        self.assertEqual(product.sku, sku)
        self.assertEqual(product.attributes["cable_diameter_mm"], 6.2)
        self.assertTrue(product.source_url.endswith(sku.lower()))

    def test_exact_lookup_rejects_a_different_sku(self):
        product = Hyperline().by_sku(HyperlineFixture("WRONG-SKU"), "EXPECTED-SKU")

        self.assertIsNone(product)

    def test_missing_article_does_not_generate_a_product(self):
        with self.assertRaises(ProductMissing):
            Hyperline().by_sku(HyperlineFixture(""), "EXPECTED-SKU")
