"""Adapters for the publicly accessible manufacturer sites."""

from __future__ import annotations

from datetime import datetime, timezone
from functools import lru_cache
from io import BytesIO
import json
import os
from pathlib import Path
import re
from urllib.parse import quote, unquote
from xml.etree import ElementTree

from bs4 import BeautifulSoup

from .fire_vendors import Bolid, Rubezh
from .indexed_vendors import INDEXED_VENDORS
from .web_catalogs import WEB_CATALOGS
from .catalog import (
    Candidate, Document, OfficialReplacement, Product, ProductLifecycle, ProductMissing, SourceError, Vendor, Web,
    collect_specs, node_text, normalized_attributes, parse_lifecycle, product_data, rank_candidate, sku_key,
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
    pcsp = "https://api.systeme.ru"
    replacements_url = pcsp + "/replacement-references"
    hosts = frozenset({"systeme.ru", "www.systeme.ru", "apisite.systeme.ru", "api.systeme.ru", "static.systeme.ru"})
    product_path = re.compile(r"/product/[a-z0-9._~-]+/?", re.I)
    search_scope = "Первая страница публичного поиска systeme.ru. Для точного артикула доступна прямая карточка."
    sources = (
        source("Systeme Electric. Центр загрузок", homepage + "/download"),
        source("Systeme Electric. Официальная база PCSP", "https://api.systeme.ru/"),
        source("Systeme Electric. Документация PCSP API", "https://api.systeme.ru/documentation-api", "api"),
        source("Systeme Electric. Официальная таблица замен PCSP", replacements_url),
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

    def exact_lifecycle(self, web: Web, sku: str) -> ProductLifecycle | None:
        if not re.fullmatch(r"[a-z0-9._~-]{2,80}", sku, re.I):
            return None
        reference = quote(sku.upper(), safe="-._~")
        view_url = self.pcsp + "/catalog/view/" + reference
        lifecycle = ProductLifecycle()
        detail_error = None
        try:
            raw, _ = web.request("GET", self.pcsp + "/product/product/" + reference)
            detail = response_json(raw)
            if sku_key(str(detail.get("reference") or "")) == sku_key(sku):
                statements = tuple(
                    node_text(BeautifulSoup(value, "html.parser")) for key in
                    ("productStatus", "description", "fullDescription")
                    if isinstance(value := detail.get(key), str) and value.strip()
                )
                lifecycle = parse_lifecycle(sku, view_url, *statements)
                if detail.get("isReplaced") is False:
                    return lifecycle if lifecycle.status != "unknown" else None
        except ProductMissing:
            pass
        except SourceError as exc:
            detail_error = exc
        soup, proof_url = web.page(
            self.replacements_url, params={"ReplacementReferencesSearch[oldReference]": sku.upper()},
        )
        table = soup.select_one("#replacement_references_grid table")
        if table is None:
            raise SourceError("Официальная таблица замен PCSP недоступна.")
        replacements = []
        for row in table.select("tbody tr"):
            cells = row.find_all("td", recursive=False)
            if len(cells) != 7 or sku_key(node_text(cells[0])) != sku_key(sku):
                continue
            new_sku = node_text(cells[2])
            if not re.fullmatch(r"[a-z0-9._~-]{2,80}", new_sku, re.I) or sku_key(new_sku) == sku_key(sku):
                continue
            replacements.append(OfficialReplacement(
                sku=new_sku, source_url=proof_url,
                product_url=self.pcsp + "/catalog/view/" + quote(new_sku, safe="-._~"),
                evidence=f"{node_text(cells[0])} → {new_sku}, таблица замен PCSP",
                old_quantity=node_text(cells[1]) or None, quantity=node_text(cells[3]) or None,
                effective_date=node_text(cells[6]) or None,
            ))
        if replacements:
            if lifecycle.status == "unknown":
                lifecycle = ProductLifecycle(
                    status="withdrawn", source_url=proof_url,
                    evidence="Артикул указан в таблице замен продукции, выведенной из ассортимента.",
                )
            lifecycle.replacements = replacements
        if lifecycle.status == "unknown" and detail_error:
            raise detail_error
        return lifecycle if lifecycle.status != "unknown" or lifecycle.replacements else None



class Iek(Vendor):
    id = "iek"
    name = "IEK"
    aliases = ("иек",)
    homepage = "https://www.iek.ru"
    hosts = frozenset({"iek.ru", "www.iek.ru", "cdn-01.iek.ru"})
    product_path = re.compile(r"/products/catalog/(?!search(?:/|$))(?:[a-z0-9_-]+/){2,}[a-z0-9_-]+/?", re.I)
    search_scope = "Первая страница публичного каталога IEK. Характеристики и файлы — из карточки."
    sources = (
        source("IEK. Публичный каталог продукции", homepage + "/products/catalog/"),
        source("IEK. Документация каталожного API", homepage + "/products/api/intro/", "api"),
    )

    def discover(self, web: Web, query: str) -> list[Candidate]:
        soup, url = web.page(self.homepage + "/products/catalog/search", params={"q": query, "page": 1})
        if not soup.select_one("h1[class*='SearchResult_'], [class*='SearchResult_title__'] h1"):
            raise SourceError("Публичный поиск IEK вернул страницу с неожиданной разметкой.")
        candidates = {}
        for article in soup.select("[class*='ProductArticle_btn-text__']"):
            card = article.find_parent("a", href=True)
            if card and (link := self.product_url(url, card["href"])):
                title = card.select_one("[class*='title__']")
                sku = node_text(article)
                name = node_text(title) or node_text(card).partition("Артикул")[0].strip()
                candidates.setdefault(link, Candidate(link, name, sku))
        return list(candidates.values())

    def product(self, web: Web, url: str):
        soup, final = web.page(url)
        title = soup.select_one("h1[class*='ProductCard_productTitle__']")
        if title is None:
            raise ProductMissing("IEK не вернул карточку товара.")
        sku = node_text(soup.select_one("[class*='ProductArticle_btn-text__']"))
        specs = collect_specs(
            soup.select("tr[class*='ProductCharacters_tr__']"), "td:first-child", "td:nth-child(2)"
        )
        # Document thumbnails and corporate footer links belong to other records.
        docs = self.documents(soup, final, "a[href*='/media/original/']")
        return self.make_product(sku, node_text(title), final, specs, docs)



class Ekf(Vendor):
    id = "ekf"
    name = "EKF"
    aliases = ("екф", "экф")
    homepage = "https://ekfgroup.com"
    hosts = frozenset({"ekfgroup.com", "www.ekfgroup.com", "api.ekfgroup.com",
                       "cdn.ekfgroup.com", "storage.ekfgroup.com", "product-docs.ekfgroup.com"})
    product_path = re.compile(r"(?:/ru)?/catalog/products/[a-z0-9_-]+/?", re.I)
    export_url = "https://storage.ekfgroup.com/ekf-export/products_etim.xml"
    search_scope = "Выгрузка ETIM производителя. Записи из XML содержат атрибуты и опубликованные файлы."
    sources = (
        source("EKF. Мастер-каталог", "https://api.ekfgroup.com/storage/mastercatalog.pdf"),
        source("EKF. Официальные выгрузки XML/YML", homepage + "/ru/support/xml"),
        source("EKF. Выгрузка продукции с классами ETIM", export_url),
        source("EKF. Центр документации", homepage + "/ru/support/documentation"),
        source("EKF. Обзор продукции, выпуск I / 2026",
               "https://api.ekfgroup.com/storage/pos/katalog-assortiment-produkcii-i-2026-ekf.pdf"),
    )
    max_export_bytes = 170_000_000

    @lru_cache(maxsize=2)
    def load_export(self, path: str, revision: int) -> dict[str, Product]:
        with Web(self.hosts) as web:
            if path:
                try:
                    local = Path(path)
                    if local.stat().st_size > self.max_export_bytes:
                        raise SourceError("Локальная выгрузка EKF превышает 170 МБ.")
                    with local.open("rb") as stream:
                        return self.parse_export(stream)
                except OSError as exc:
                    raise SourceError("Не удалось прочитать файл из EKF_ETIM_XML.") from exc
            try:
                data, _, _ = web.read("GET", self.export_url, max_bytes=self.max_export_bytes, timeout=25.0)
            except SourceError as exc:
                raise SourceError(f"{exc} Доступна локальная официальная выгрузка через EKF_ETIM_XML.") from exc
            return self.parse_export(BytesIO(data))

    def records(self) -> dict[str, Product]:
        path = os.environ.get("EKF_ETIM_XML", "").strip()
        try:
            timestamp = (Path(path).stat().st_mtime_ns if path
                         else int(datetime.now(timezone.utc).timestamp()) // 86400)
        except OSError as exc:
            raise SourceError("Файл EKF_ETIM_XML недоступен.") from exc
        return self.load_export(path, timestamp)

    def parse_export(self, stream) -> dict[str, Product]:
        records = {}
        retrieved_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
        try:
            events = ElementTree.iterparse(stream, events=("start", "end"))
            _, root = next(events)
            if root.tag != "products":
                raise SourceError("Ожидалась выгрузка EKF с корневым элементом products.")
            for event, item in events:
                if event != "end" or item.tag != "product":
                    continue
                sku = (item.findtext("article") or "").strip()
                name = (item.findtext("title") or "").strip()
                if sku and name:
                    specs = {}
                    etim = item.findtext("etim_class/title")
                    if etim:
                        specs["Тип продукта"] = etim
                    for feature in item.findall("features/feature"):
                        key = (feature.findtext("name") or "").strip()
                        value = (feature.findtext("value") or "").strip()
                        if key and value:
                            unit = (feature.findtext("unit/descriptionRu") or "").strip()
                            specs.setdefault(f"{key}, {unit}" if unit else key, value)
                    links = BeautifulSoup("", "html.parser")
                    for file in item.findall("files/file"):
                        if href := file.findtext("path"):
                            tag = links.new_tag("a", href=href)
                            tag.string = file.findtext("name") or ""
                            links.append(tag)
                    records[sku_key(sku)] = Product(
                        vendor=self.id, sku=sku, name=name, source_url=self.export_url,
                        retrieved_at=retrieved_at, specs=specs, attributes=normalized_attributes(specs),
                        documents=self.documents(links, self.export_url),
                        lifecycle=parse_lifecycle(sku, self.export_url, name, specs.get("Статус", "")),
                    )
                root.remove(item)
        except (ElementTree.ParseError, StopIteration) as exc:
            raise SourceError("Выгрузка EKF повреждена или загружена не полностью.") from exc
        if not records:
            raise SourceError("Выгрузка EKF не содержит карточек с артикулами.")
        return records

    def discover(self, web: Web, query: str) -> list[Candidate]:
        candidates = (
            Candidate(self.export_url + "#article=" + quote(record.sku, safe=""), record.name, record.sku)
            for record in self.records().values()
        )
        ranked = [(rank_candidate(query, candidate), candidate) for candidate in candidates]
        ranked.sort(key=lambda pair: pair[0], reverse=True)
        return [candidate for score, candidate in ranked[:50] if score > 0]

    def by_sku(self, web: Web, sku: str) -> Product | None:
        return self.records().get(sku_key(sku))

    def product(self, web: Web, url: str) -> Product:
        base, _, fragment = url.partition("#article=")
        if base == self.export_url and fragment:
            if record := self.by_sku(web, unquote(fragment)):
                return record
            raise ProductMissing("Артикул EKF отсутствует в выгрузке.")
        soup, final = web.page(url, headers={"Accept-Encoding": "gzip"})
        schema = product_data(soup)
        if not schema.get("sku") or not schema.get("name"):
            raise ProductMissing("EKF не вернул подтверждённую карточку товара.")
        specs = collect_specs(soup.select("tr"), "td:first-child", "td:nth-child(2)")
        result = self.make_product(str(schema["sku"]), str(schema["name"]), final, specs,
                                   self.documents(soup, final, "a[download][href], .product-documents a[href]"),
                                   lifecycle_statements=(specs.get("Статус", ""),))
        if not result.documents:
            result.documents = [self.sources[3]]
        return result


VENDORS = {
    vendor.id: vendor
    for vendor in (Dkc(), Systeme(), Eurolan(), Ekf(), Iek(), Bolid(), Rubezh(), *INDEXED_VENDORS, *WEB_CATALOGS)
}
