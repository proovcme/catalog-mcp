from io import BytesIO
from pathlib import Path
import tempfile
from unittest import TestCase
from unittest.mock import patch

from bs4 import BeautifulSoup

from equipment_catalog_mcp.catalog import Requirement, SourceError, meets
from equipment_catalog_mcp.vendors import Ekf, Iek


class Page:
    def __init__(self, html):
        self.html = html

    def page(self, url, **kwargs):
        return BeautifulSoup(self.html, "html.parser"), url


class TestEkf(TestCase):
    sample = """<products><product><article>mcb-1</article><title>Автоматический выключатель C16</title>
    <features><feature><name>Номин. ток</name><value>16</value><unit><descriptionRu>А</descriptionRu></unit></feature>
    <feature><name>Номин. отключающая способность Icu IEC 60898</name><value>10</value>
    <unit><descriptionRu>кА</descriptionRu></unit></feature></features>
    <files><file><name>Паспорт</name><path>https://api.ekfgroup.com/storage/passport.pdf</path></file>
    <file><name>Файл вне каталога</name><path>https://example.org/passport.pdf</path></file></files>
    </product></products>""".encode()

    def test_search_and_exact_sku_from_export(self):
        vendor = Ekf()
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder, "etim.xml")
            source.write_bytes(self.sample)
            with patch.dict("os.environ", {"EKF_ETIM_XML": str(source)}):
                found = vendor.discover(None, "выключатель C16")
                self.assertEqual([candidate.sku for candidate in found], ["mcb-1"])
                self.assertEqual(vendor.discover(None, "лоток"), [])
                record = vendor.product(None, found[0].url)
                self.assertEqual(record, vendor.by_sku(None, "MCB-1"))
                self.assertEqual(record.source_url, vendor.export_url)
                self.assertTrue(meets(record, Requirement(field="icn_ka", value=10)))
                self.assertEqual(record.attributes["current_a"], 16)
                self.assertNotIn("icu_ka", record.attributes)
                self.assertEqual([doc.kind for doc in record.documents], ["datasheet"])
        with self.assertRaises(SourceError):
            vendor.parse_export(BytesIO(b"<products><product>"))

    def test_product_card(self):
        vendor = Ekf()
        page = Page("""<script type="application/ld+json">
        {"@type":"Product","sku":"mcb-1","name":"Выключатель"}</script>
        <table><tr><td>Номин. ток, А</td><td>16</td></tr></table>""")
        data = vendor.product(page, vendor.homepage + "/ru/catalog/products/sample")
        self.assertEqual((data.sku, data.attributes["current_a"]), ("mcb-1", 16))


class TestIek(TestCase):
    def test_exact_article_card_and_documents(self):
        vendor = Iek()
        discover = Page("""<div class="SearchResult_title__ABC"><h1>Результаты поиска</h1></div>
        <a href="/products/catalog/modulnoe/a/b"><strong>Дифференциальный автомат</strong>
        <span class="ProductArticle_btn-text__x">KA-VD14-1-016-C-030-A</span></a>
        <a href="https://example.org/products/catalog/modulnoe/a/b">
        <span class="ProductArticle_btn-text__x">FAKE</span></a>""")
        found = vendor.discover(discover, "KA-VD14")
        self.assertEqual([candidate.sku for candidate in found], ["KA-VD14-1-016-C-030-A"])
        page = Page("""<h1 class="ProductCard_productTitle__a">Автомат</h1><span class="ProductArticle_btn-text__b">
        KA-VD14-1-016-C-030-A</span><table>
        <tr class="ProductCharacters_tr__a"><td>Номин ток, А</td><td>16</td></tr>
        <tr class="ProductCharacters_tr__a"><td>Номин ток утечки, А</td><td>0,03</td></tr>
        <tr class="ProductCharacters_tr__a"><td>Тип тока утечки</td><td>A</td></tr></table>
        <a href="https://cdn-01.iek.ru/media/original/pass.pdf">Руководство по эксплуатации</a>
        <a href="/not-a-product.pdf">Политика обработки данных</a>""")
        card = vendor.product(page, found[0].url)
        self.assertEqual(card.attributes, {"current_a": 16, "residual_current_ma": 30, "rcd_type": "A"})
        self.assertEqual([doc.kind for doc in card.documents], ["installation"])
