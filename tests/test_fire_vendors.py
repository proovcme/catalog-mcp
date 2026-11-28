import unittest
from unittest.mock import Mock

from bs4 import BeautifulSoup

from equipment_catalog_mcp.fire_vendors import Bolid, Rubezh
from equipment_catalog_mcp.pdf_catalog import search_pdf


class FireVendorTests(unittest.TestCase):
    def test_bolid_keeps_model_and_manual(self):
        source = Bolid()
        url = source.homepage + "/production/model.html"
        web = Mock()
        web.page.return_value = (BeautifulSoup("""
          <div class="cont_inner_right"><h1>Дымовой извещатель</h1><var>ДИП-34А-03</var></div>
          <section id="download"><a href="/files/dip.pdf">Руководство по эксплуатации</a></section>
        """, "html.parser"), url)
        card = source.product(web, url)
        self.assertEqual("ДИП-34А-03", card.sku)
        self.assertEqual("installation", card.documents[0].kind)

    def test_rubezh_art_and_extensionless_passport(self):
        source = Rubezh()
        path = "/download/file/4053c122-e72f-11f1-898f-d4f5ef944508/"
        url = source.homepage + "/products/sonar-2056/"
        web = Mock()
        web.page.return_value = (BeautifulSoup(f"""
          <section><h1>SONAR SCS-06-03</h1>
          <span class="product-article-copy__value">RBZ-361102</span></section>
          <div id="download"><a href="{path}">Паспорт изделия</a></div>
        """, "html.parser"), url)
        card = source.product(web, url)
        self.assertEqual("RBZ-361102", card.sku)
        self.assertEqual(source.homepage + path, card.documents[0].url)
        self.assertEqual("datasheet", card.documents[0].kind)
        self.assertEqual("unsupported_source", search_pdf(source, source.homepage + "/download/file/bad/", "test", 1, 1).status)
