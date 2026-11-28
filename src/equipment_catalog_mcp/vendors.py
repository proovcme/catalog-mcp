"""Adapters for the publicly accessible manufacturer sites."""

from __future__ import annotations

import json
import re
from urllib.parse import quote

from bs4 import BeautifulSoup

from .catalog import (
    Candidate, Document, ProductMissing, SourceError, Vendor, Web,
    collect_specs, node_text, product_data, sku_key,
)


def source(title: str, url: str, kind: str = "catalog") -> Document:
    return Document(title=title, url=url, kind=kind)


def response_json(text: str) -> dict:
    try:
        data = json.loads(text)
    except ValueError as exc:
        raise SourceError("Каталог вернул ответ в неожиданном формате.") from exc
    if not isinstance(data, dict):
        raise SourceError("Каталог вернул ответ в неожиданном формате.")
    return data


class Dkc(Vendor):
    id = "dkc"
    name = "ДКС"
    homepage = "https://www.dkc.ru"
    hosts = frozenset({"dkc.ru", "www.dkc.ru", "firelines.dkc.ru", "combitech.dkc.ru", "s5.dkc.ru"})
    product_path = re.compile(r"/ru/catalog/[^/]+/[a-z0-9_.-]+/?", re.I)
    search_scope = "Первая подборка публичного поиска ДКС. Карточки читаются напрямую."
    sources = (
        source("Металлические кабеленесущие системы ДКС", homepage + "/ru/support/media/kabelenesushchie-sistemy-metall/"),
        source("S5 Combitech. Листовые лотки", homepage + "/upload/dkc/pub/Downloads/Catalog/38/KNS/Metall/2_S5.pdf"),
        source("DKC-2025.COMBITECH. Типовые опоры и узлы монтажа", homepage + "/upload/dkc/pub/Downloads/Support/2026_Combitech.pdf"),
        source("DKC-2019.FCP. Типовые узлы проходок Vulcan", "https://firelines.dkc.ru/files/instructions/okp/DKC-2019_FCP.pdf"),
        source("Vulcan. ТРМ 0034-2021, изм. 2, проходки из плит DP", "https://firelines.dkc.ru/files/instructions/okp/TPM-0034-2021-fire-resistant-cable-penetrations-made-slabs-DP.pdf", "installation"),
        source("Vulcan DP+DG. Карточка сертификата ЕАЭС RU С-RU.АЮ64.В.00763/25", homepage + "/ru/support/certificates/811160/", "certificate"),
    )

    def discover(self, web: Web, query: str) -> list[Candidate]:
        page, search_url = web.request("GET", self.homepage + "/ru/search/", params={"q": query})
        config = re.search(r"window.ndkcSearchPopup\s*=\s*\{(.*?)\};", page, re.S)
        if not config:
            raise SourceError("Разметка публичного поиска ДКС изменилась.")
        public_params = {}
        for field in ("signedParameters", "sessid", "siteId", "lang"):
            match = re.search(rf"\b{field}\s*:\s*'([^']+)'", config[1])
            if not match:
                raise SourceError("Публичная форма поиска ДКС не загрузилась.")
            public_params[field] = match[1]
        payload, _ = web.request(
            "POST", self.homepage + "/bitrix/services/main/ajax.php",
            params=public_params | {"c": "ndkc:search.popup", "action": "load", "mode": "class"},
            data={"data[query]": query, "data[siteId]": public_params["siteId"], "data[lang]": public_params["lang"]},
            headers={
                "X-Bitrix-Csrf-Token": public_params["sessid"],
                "Referer": search_url,
                "Origin": self.homepage,
            },
        )
        body = response_json(payload)
        data = body.get("data")
        if body.get("status") != "success" or not isinstance(data, dict) or "products" not in data:
            raise SourceError("Публичный поиск ДКС не вернул список продукции.")
        products = data["products"] or {}
        return [
            Candidate(url, item.get("title") or "", item.get("code") or "")
            for item in products.get("items", [])
            if (url := self.product_url(self.homepage, item.get("url") or ""))
        ]

    def product(self, web: Web, url: str):
        soup, final = web.page(url)
        root = soup.select_one(".ndkc-product-detail")
        if root is None:
            raise ProductMissing("ДКС не вернул карточку товара.")
        schema = product_data(soup)
        sku = str(schema.get("sku") or node_text(root.select_one(".code-copy__number")))
        name = node_text(root.select_one("h1"))
        specs = {}
        for row in root.select(".product-description__list-item"):
            raw_label = node_text(row.select_one(".product-description__list-key"))
            value = node_text(row).removeprefix(raw_label).strip()
            if raw_label and value:
                specs.setdefault(raw_label.rstrip(":"), value)
        return self.make_product(sku, name, final, specs, self.documents(root, final))


class Eurolan(Vendor):
    id = "eurolan"
    name = "Eurolan"
    aliases = ("евролан",)
    homepage = "https://eurolan.ru"
    hosts = frozenset({"eurolan.ru", "www.eurolan.ru"})
    product_path = re.compile(r"/products/\d+/\d+/?")
    search_scope = "Первая страница публичного поиска Eurolan. Параметры и документы берутся с карточек."
    sources = (
        source("Библиотека каталогов и брошюр Eurolan", homepage + "/library/"),
        source("Eurolan. Каталог кабелей категории 6", homepage + "/products/89/"),
        source("Eurolan. Сертификаты", homepage + "/library/sertifikaty/", "certificate"),
    )

    def discover(self, web: Web, query: str) -> list[Candidate]:
        soup, url = web.page(self.homepage + "/search/ajaxSearch.php", params={"q": query, "PAGEN_1": 1})
        return [
            Candidate(link, node_text(card.select_one(".product-item__title")),
                      node_text(card.select_one(".product-item__code")))
            for card in soup.select(".product-item")
            if (a := card.select_one("a[href]")) and (link := self.product_url(url, a["href"]))
        ]

    def product(self, web: Web, url: str):
        soup, final = web.page(url)
        root = soup.select_one(".catalog-detail")
        if root is None:
            raise ProductMissing("Eurolan не вернул карточку товара.")
        sku = node_text(root.select_one(".catalog-detail__title"))
        name = node_text(root.select_one("h1"))
        specs = collect_specs(root.select("table tr"), "td:first-child", "td:nth-child(2)")
        docs = self.documents(root, final, "a.file-link[href]")
        return self.make_product(sku, name, final, specs, docs)


class Systeme(Vendor):
    id = "systeme-electric"
    name = "Systeme Electric"
    aliases = ("system electric", "systeme", "систем электрик", "системе электрик")
    homepage = "https://systeme.ru"
    hosts = frozenset({"systeme.ru", "www.systeme.ru", "apisite.systeme.ru", "api.systeme.ru", "static.systeme.ru"})
    product_path = re.compile(r"/product/[a-z0-9._~-]+/?", re.I)
    search_scope = "Первая страница публичного поиска systeme.ru. Для точного артикула доступна прямая карточка."
    sources = (
        source("Systeme Electric. Центр загрузок", homepage + "/download"),
        source("Systeme Electric. Официальная база PCSP", "https://api.systeme.ru/"),
        source("Systeme Electric. Документация PCSP API", "https://api.systeme.ru/documentation-api", "api"),
    )

    def discover(self, web: Web, query: str) -> list[Candidate]:
        data, _ = web.request(
            "POST", "https://apisite.systeme.ru/api/v1/search",
            json={
                "indexes": ["products"], "page": 1, "per_page": 24, "search": {"word": query},
                "fields": {"products": ["url", "reference", "site_description", "commercial_title", "description"]},
                "highlight": {"pre": "<b>", "post": "</b>"},
            },
            headers={"Origin": self.homepage, "Referer": self.homepage + "/search/"},
        )
        products = response_json(data).get("products")
        if not isinstance(products, dict) or not isinstance(products.get("data"), list):
            raise SourceError("Публичный поиск Systeme Electric не вернул список продукции.")
        results = []
        for item in products["data"]:
            record = item.get("source") or {}
            if slug := record.get("url"):
                url = self.product_url(self.homepage, "/product/" + quote(slug, safe="-._~"))
                if url:
                    name = record.get("site_description") or record.get("commercial_title") or record.get("description") or ""
                    results.append(Candidate(url, name, record.get("reference") or ""))
        return results

    def product(self, web: Web, url: str):
        soup, final = web.page(url)
        root = soup.select_one("main.content")
        schema = product_data(soup)
        if root is None or not schema.get("sku"):
            raise ProductMissing("Systeme Electric не вернул карточку товара.")
        sku = str(schema["sku"])
        name = node_text(root.select_one("h1.catalog-item__title")) or str(schema.get("name") or "")
        specs = collect_specs(root.select(".specification .prop-item"), ".prop-item__title", ".prop-item__desc")
        return self.make_product(sku, name, final, specs, self.documents(root, final, ".docs2 a[href]"))

    def by_sku(self, web: Web, sku: str):
        direct = self.product_url(self.homepage, "/product/" + quote(sku.upper(), safe="-._~"))
        if direct:
            try:
                item = self.product(web, direct)
                if sku_key(item.sku) == sku_key(sku):
                    return item
            except ProductMissing:
                pass
        return super().by_sku(web, sku)


VENDORS = {vendor.id: vendor for vendor in (Dkc(), Systeme(), Eurolan())}
