"""Public fire equipment catalogues and documentation libraries."""
from __future__ import annotations

import re
from urllib.parse import urljoin, urlsplit

from .catalog import Candidate, Document, ProductMissing, Vendor, Web, collect_specs, document_kind, node_text


class Bolid(Vendor):
    id = "bolid"
    name = "Болид"
    aliases = ("bolid", "нвп болид")
    homepage = "https://bolid.ru"
    hosts = frozenset({"bolid.ru", "www.bolid.ru"})
    product_path = re.compile(r"/production/(?:[\w-]+/)*[\w.-]+\.html")
    sources = (Document(title="Продукция НВП Болид", url=homepage + "/production/", kind="catalog"),
               Document(title="Каталоги и типовые решения ИСО Орион", url=homepage + "/support/catalogs/", kind="catalog"),
               Document(title="Типовые проекты Болид", url=homepage + "/support/typical-projects/", kind="catalog"))
    search_scope = "Первая страница поиска по сайту. Обозначение изделия и документы проверяются по карточке."

    def discover(self, web: Web, query: str) -> list[Candidate]:
        soup, base = web.page(self.homepage + "/search/", params={"search_query": query})
        return [Candidate(url, node_text(a)) for a in soup.select(".nc_search_title a[href]")
                if (url := self.product_url(base, a["href"]))]

    def product(self, web: Web, url: str):
        soup, base = web.page(url)
        root = soup.select_one(".cont_inner_right h1")
        model = soup.select_one(".cont_inner_right var")
        if not root or not model:
            raise ProductMissing("Обозначение изделия Болид не найдено в карточке.")
        specs = {}
        for table in root.parent.select("table"):
            if "ПАРАМЕТР" not in node_text(table).upper()[:100]:
                continue
            for row in table.select("tr"):
                cells = row.find_all("td", recursive=False)
                if len(cells) == 2 and "НАИМЕНОВАНИЕ ПАРАМЕТРА" not in node_text(cells[0]).upper():
                    specs[node_text(cells[0])] = node_text(cells[1])
        return self.make_product(node_text(model), node_text(root), base, specs,
                                 self.documents(soup, base, "#download a[href]"))


class Rubezh(Vendor):
    id = "rubezh"
    name = "Рубеж"
    aliases = ("рубеж", "сонар", "sonar")
    homepage = "https://products.rubezh.ru"
    hosts = frozenset({"products.rubezh.ru"})
    product_path = re.compile(r"/products/[\w-]+-\d+/?")
    sources = (Document(title="Типовые решения СОУЭ SONAR RUBEZH", url=homepage + "/solutions/sonar/", kind="catalog"),
               Document(title="Построение системы на базе Sonar SRG", url=homepage + "/upload/iblock/f37/go4uz3fyfyr79lx7bxab5wexc3ti0ldu/Postroyeniye_sistemy_na_baze_Sonar_SRG.pdf", kind="catalog"),
               Document(title="Документы Рубеж", url=homepage + "/download/", kind="catalog"),
               Document(title="Паспорта SONAR RUBEZH", url=homepage + "/download/docs/pasport/sonar-rubezh/", kind="catalog"))
    search_scope = "Первая страница публичного поиска. Точный артикул RBZ берётся из карточки."

    def discover(self, web: Web, query: str) -> list[Candidate]:
        soup, base = web.page(self.homepage + "/search/", params={"q": query})
        return [Candidate(url, node_text(a)) for a in soup.select(".js-show_more--item a[href]")
                if node_text(a) and (url := self.product_url(base, a["href"]))]

    def product(self, web: Web, url: str):
        soup, base = web.page(url)
        sku = node_text(soup.select_one(".product-article-copy__value"))
        if not sku:
            raise ProductMissing("Артикул Рубеж не найден в карточке.")
        specs = collect_specs(soup.select(".spec-item"), ".spec-item__name", ".spec-item__value")
        documents = {d.url: d for d in self.documents(soup, base, "#download a[href]")}
        for a in soup.select("#download a[href]"):
            link = urlsplit(urljoin(base, a["href"]))
            if link.scheme == "https" and link.netloc in self.hosts and re.fullmatch(r"/download/file/[0-9a-f-]{36}/", link.path, re.I):
                title = node_text(a)
                documents[link.geturl()] = Document(title=title, url=link.geturl(), kind=document_kind(title, link.path))
        root = soup.select_one(".product-article-copy__value")
        section = root.find_parent("section")
        lifecycle_statements = ()
        if section and "Снято с производства" in section.stripped_strings:
            specs["Статус выпуска"] = "Снято с производства"
            lifecycle_statements = ("Снято с производства",)
        return self.make_product(sku, node_text(soup.select_one("h1")), base, specs, list(documents.values()),
                                 lifecycle_statements=lifecycle_statements)
