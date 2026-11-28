import unittest

from bs4 import BeautifulSoup

from equipment_catalog_mcp.catalog import Product, Requirement, meets, normalized_attributes
from equipment_catalog_mcp.vendors import Dkc, Eurolan, Systeme


class CardPage:
    def __init__(self, html):
        self.html = html

    def page(self, url):
        return BeautifulSoup(self.html, "html.parser"), url


class TestCatalog(unittest.TestCase):
    def test_electrical_units_and_category_are_not_confused(self):
        attributes = normalized_attributes({
            "Категория": "6A",
            "Номинальный дифференциальный ток": "0,03 А",
            "Номинальная отключающая способность [Icn]": "6000 А",
            "Предельная отключающая способность [Icu]": "10 кА",
            "Номинальный ток": "16000 мА",
            "Описание полюсов": "1P+N",
        })
        self.assertEqual(attributes["residual_current_ma"], 30)
        self.assertEqual(attributes["icn_ka"], 6)
        self.assertEqual(attributes["icu_ka"], 10)
        self.assertEqual(attributes["current_a"], 16)
        self.assertEqual(attributes["pole_configuration"], "1P+N")
        self.assertNotIn("poles", attributes)
        p = Product(vendor="vendor", sku="S1", name="Товар", specs={}, attributes=attributes,
                    source_url="https://example.com", retrieved_at="2026-11-28T00:00:00Z", documents=[])
        self.assertTrue(meets(p, Requirement(field="category", value="6A")))
        self.assertFalse(meets(p, Requirement(field="category", value=6)))
        self.assertFalse(meets(p, Requirement(field="width_mm", op="lte", value=50)))

    def test_dkc_attributes_preserve_catalog_values(self):
        vendor = Dkc()
        page = CardPage("""
            <div class="ndkc-product-detail"><h1>Лоток 400×50 L3000</h1>
            <span class="code-copy__number">35026</span>
            <li class="product-description__list-item">
            <span class="product-description__list-key">Ширина, мм:</span>400</li>
            <li class="product-description__list-item">
            <span class="product-description__list-key">Полезное сечение, мм²:</span>19600</li></div>""")
        card = vendor.product(page, "https://www.dkc.ru/ru/catalog/192/35026/")
        self.assertEqual(card.sku, "35026")
        self.assertEqual(card.attributes, {"width_mm": 400, "useful_section_mm2": 19600})
        self.assertIsNone(vendor.product_url(vendor.homepage, "https://external.example/ru/catalog/1/35026/"))

    def test_eurolan_only_returns_official_documents(self):
        vendor = Eurolan()
        page = CardPage("""
            <div class="catalog-detail"><div class="catalog-detail__title">19C-U6-12WT-B305</div>
            <h1>Кабель категории 6, U/UTP</h1>
            <table><tr><td>Внешний диаметр кабеля, мм</td><td>6,3</td></tr></table>
            <a class="file-link" href="/upload/passport.pdf">Паспорт</a>
            <a class="file-link" href="https://third-party.example/file.pdf">Внешний PDF</a></div>""")
        card = vendor.product(page, "https://eurolan.ru/products/89/5733/")
        self.assertEqual(card.attributes["cable_diameter_mm"], 6.3)
        self.assertEqual([(d.kind, d.url) for d in card.documents],
                         [("datasheet", "https://eurolan.ru/upload/passport.pdf")])

    def test_systeme_card_uses_visible_specs_and_sku(self):
        vendor = Systeme()
        page = CardPage("""
            <script type="application/ld+json">{"@type":"Product", "sku":"BA10-007B"}</script>
            <main class="content"><h1 class="catalog-item__title">Переключатель</h1>
            <div class="specification"><div class="prop-item">
            <span class="prop-item__title">Тип контактов</span>
            <span class="prop-item__desc">1 переключающ.</span></div></div></main>""")
        card = vendor.product(page, "https://systeme.ru/product/BA10-007B")
        self.assertEqual(card.sku, "BA10-007B")
        self.assertEqual(card.specs, {"Тип контактов": "1 переключающ."})
