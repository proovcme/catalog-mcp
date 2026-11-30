"""Manufacturer indexes discovered from official sitemaps and catalogue pages."""

from __future__ import annotations

from functools import lru_cache
from datetime import date, timezone, datetime
import re
from urllib.parse import unquote, urljoin, urlsplit
from xml.etree import ElementTree

import pymupdf

from .catalog import (
    Candidate, ProductMissing, SourceError, Vendor, Web, collect_specs, node_text,
    normalize, rank_candidate, sku_key,
)
from .indexed_vendors import doc


def slug_text(url: str) -> str:
    slug = unquote(urlsplit(url).path.rstrip("/").rsplit("/", 1)[-1])
    return slug.replace("_", " ")


def part_number(value: str) -> str:
    return re.sub(r"[^a-zа-я0-9]+", "", normalize(value))


def visible_specs(soup) -> dict[str, str]:
    specs = {}
    for row in soup.select("table tr"):
        cells = row.find_all(["th", "td"], recursive=False)
        if len(cells) == 2:
            label, value = (node_text(cell) for cell in cells)
            if label and value and len(label) < 100 and len(value) < 450:
                specs.setdefault(label.rstrip(":"), value)
    return specs


class WebCatalog(Vendor):
    sitemap: str | None = None
    sections: tuple[str, ...] = ()

    def read_sitemap(self, web: Web) -> list[str]:
        if self.sitemap is None:
            return []
        pending = [self.sitemap]
        seen = set()
        urls = []
        while pending and len(seen) < 32:
            url = pending.pop(0)
            if url in seen:
                continue
            seen.add(url)
            raw, _, _ = web.read("GET", url, max_bytes=5_000_000)
            try:
                xml = ElementTree.fromstring(raw)
            except ElementTree.ParseError as exc:
                raise SourceError("Карта сайта производителя не является XML.") from exc
            links = [node.text.strip() for node in xml.iter()
                     if node.tag.rsplit("}", 1)[-1] == "loc" and node.text]
            if xml.tag.rsplit("}", 1)[-1] == "sitemapindex":
                pending.extend(link for link in links if urlsplit(link).hostname in self.hosts)
            else:
                urls.extend(links)
        return urls

    @lru_cache(maxsize=32)
    def index(self, day: date) -> tuple[Candidate, ...]:
        cards: dict[str, Candidate] = {}
        with Web(self.hosts) as web:
            urls = self.read_sitemap(web)
            for href in urls:
                if url := self.product_url(self.homepage, href):
                    cards[url] = Candidate(url, slug_text(url))
            for section in self.sections:
                soup, base = web.page(urljoin(self.homepage, section))
                for link in soup.select("a[href]"):
                    url = self.product_url(base, link["href"])
                    title = node_text(link)
                    if url and title:
                        old = cards.get(url)
                        if old and old.name != title:
                            title = f"{old.name} {title}"
                        cards[url] = Candidate(url, title)
        if not cards:
            raise SourceError("В опубликованном индексе не найдено ссылок на карточки.")
        return tuple(cards.values())

    def discover(self, web: Web, query: str) -> list[Candidate]:
        model = part_number(query)
        ranked = []
        for card in self.index(datetime.now(timezone.utc).date()):
            slug = slug_text(card.url)
            title = part_number(card.name)
            if title == model or part_number(slug) == model:
                score = 10_000
            elif model and (model in title or model in part_number(slug)):
                score = 1000 + rank_candidate(query, card)
            else:
                score = rank_candidate(query, card)
            if score > 0:
                ranked.append((score, card))
        return [card for _, card in sorted(ranked, key=lambda row: -row[0])[:120]]


class Sigur(WebCatalog):
    id = "sigur"
    name = "Sigur"
    homepage = "https://sigur.com"
    hosts = frozenset({"sigur.com", "www.sigur.com"})
    product_path = re.compile(r"/products/(?:controllers|readers|power_suppliers|servers|other)/[\w-]+/?")
    sitemap = homepage + "/sitemap.xml"
    sections = tuple(f"/products/{key}/" for key in ("controllers", "readers", "power_suppliers", "other"))
    sources = (doc("Каталог контроллеров", homepage + "/products/controllers/"),
               doc("Каталог считывателей", homepage + "/products/readers/"),
               doc("Документация Sigur", homepage + "/docs/"))
    search_scope = "Сайт Sigur. Контроллеры, считыватели, серверы, питание и другое оборудование по категориям и карте сайта."

    shared = {
        "/products/controllers/e2_e4/": ("E2", "E4"),
        "/products/controllers/e2_e4_lite/": ("E2 Lite", "E4 Lite"),
        "/products/controllers/e2_e4_pro/": ("E2 Pro", "E4 Pro"),
        "/products/controllers/e2_e4_ups/": ("E2 UPS", "E4 UPS"),
    }

    def product(self, web: Web, url: str, requested: str | None = None):
        soup, raw_base = web.page(url)
        base = self.product_url(raw_base, raw_base)
        title = node_text(soup.select_one("h1"))
        if not base or not title:
            raise ProductMissing("Карточка Sigur не подтверждена.")
        variants = self.shared.get(urlsplit(base).path.rstrip("/") + "/", ())
        sku = next((v for v in variants if requested and sku_key(v) == sku_key(requested)), "")
        if not sku:
            sku = "/".join(variants) if variants else re.sub(r"^Sigur\s+", "", title, flags=re.I).strip()
        specs = {} if variants else visible_specs(soup)
        docs = self.documents(soup, base, 'a[href*="/doc/"], a[href*="/dl/"]')
        return self.make_product(sku, title, base, specs, docs)

    def by_sku(self, web: Web, sku: str):
        for path, variants in self.shared.items():
            if any(sku_key(sku) == sku_key(v) for v in variants):
                return self.product(web, self.homepage + path, sku)
        return super().by_sku(web, sku)


class Roxton(WebCatalog):
    id = "roxton"
    name = "ROXTON"
    aliases = ("рокстон",)
    homepage = "https://roxton.pro"
    hosts = frozenset({"roxton.pro", "www.roxton.pro"})
    product_path = re.compile(r"/katalog/(?:[\w-]+/)+[\w-]+/?")
    sitemap = homepage + "/sitemap.xml"
    sources = (doc("Каталог ROXTON", homepage + "/katalog"),
               doc("Сертификаты ROXTON", homepage + "/sertifikaty", "certificate"),
               doc("Типовые решения ROXTON", homepage + "/tipovye-resheniya"))
    search_scope = "Карточки из карты сайта ROXTON, включая оповещение, усилители и громкоговорители. Паспорта из карточек."

    def product(self, web: Web, url: str):
        soup, base = web.page(url)
        product = soup.select_one('[itemtype$="/Product"]')
        if not product:
            raise ProductMissing("Страница ROXTON не содержит карточку изделия.")
        title = node_text(product.select_one("h1"))
        sku = node_text(soup.select_one("#pagesPathList .last"))
        if not sku:
            raise ProductMissing("Модель не найдена в карточке ROXTON.")
        return self.make_product(sku, title, base, visible_specs(product), self.documents(product, base))


class Trassir(WebCatalog):
    id = "trassir"
    name = "TRASSIR"
    aliases = ("трассир",)
    homepage = "https://trassir.ru"
    hosts = frozenset({"trassir.ru", "www.trassir.ru", "solutions.trassir.ru"})
    product_path = re.compile(r"/products/(?:[\w-]+/)+[\w-]+/?")
    sitemap = homepage + "/sitemap.xml"
    sections = ("/products/videonablyudenie/", "/products/programmnoe_obespechenie_trassir/")
    sources = (doc("Каталог TRASSIR", homepage + "/products/"),
               doc("Программное обеспечение TRASSIR", homepage + "/support/soft/"),
               doc("TRASSIR VMS", "https://solutions.trassir.ru/vms-new"))
    search_scope = "Карта сайта и каталог TRASSIR. Карточки других торговых марок исключаются."

    def product(self, web: Web, url: str):
        soup, base = web.page(url)
        specs = collect_specs(soup.select(".characteristics__table-row"),
                             ".characteristics__table-description", ".characteristics__table-value")
        title = node_text(soup.select_one("h1") or soup.title)
        sku = specs.get("Артикул", "")
        brand = specs.get("Производитель") or specs.get("Бренд") or ""
        if not sku or (brand and "trassir" not in normalize(brand)) or (
            not brand and not re.match(r"TR[- ]|TRASSIR", sku, re.I)
        ):
            raise ProductMissing("Карточка с изделием TRASSIR не подтверждена.")
        docs = {source.url: source for source in self.documents(soup, base)}
        if sku_key(sku) == sku_key("TR-D2121IR3 v6 (C) 2.8"):
            passport = doc("Паспорт семейства камер TR-D2121IR3 v6",
                           self.homepage + "/upload/iblock/fe7/TR_D2121IR3v6_passport.pdf", "datasheet")
            docs.setdefault(passport.url, passport)
        return self.make_product(sku, title, base, specs, list(docs.values()))


class SmartecPdf(Vendor):
    id = "smartec"
    name = "Smartec"
    aliases = ("смартек",)
    homepage = "https://smartec-security.ru"
    hosts = frozenset({"smartec-security.ru", "www.smartec-security.ru"})
    product_path = re.compile(r"/docs/[^/]+\.pdf")
    catalogue = homepage + "/docs/Smartec_SKUD_2022_web.pdf"
    sources = (doc("Полный каталог Smartec СКУД", catalogue),
               doc("Документация СКУД Smartec", homepage + "/documentation/?depid=293"),
               doc("Технический лист ST-EX010", homepage + "/docs/catalog/st_rex_datasheet_2%289%29.pdf", "datasheet"),
               doc("Технический лист ST-ER115", homepage + "/docs/catalog/ST-ER115_datasheet.pdf", "datasheet"))
    search_scope = "Сквозной поиск моделей по опубликованному PDF-каталогу СКУД. Карточка содержит страницу источника."
    models = re.compile(r"\bST[A-Z]?(?:[-‐‑–][A-Z0-9]+)+(?:/[A-Z0-9]+)?", re.I)

    @lru_cache(maxsize=2)
    def entries(self, day: date):
        with Web(self.hosts) as web:
            payload, base, _ = web.read("GET", self.catalogue, max_bytes=25_000_000)
        if not payload.startswith(b"%PDF-"):
            raise SourceError("Smartec вернул страницу вместо каталога.")
        entries = {}
        try:
            catalog = pymupdf.open(stream=payload, filetype="pdf")
        except pymupdf.FileDataError as exc:
            raise SourceError("Не удалось открыть PDF-каталог Smartec.") from exc
        with catalog as book:
            for no, page in enumerate(book, 1):
                block = page.get_text()
                for match in self.models.finditer(block):
                    sku = normalize(match.group()).upper()
                    # Ignore references in the table of contents.
                    if no <= 4 or not any(c.isdigit() for c in sku):
                        continue
                    previous = entries.get(sku)
                    strength = len(re.findall(re.escape(match.group()), block, re.I))
                    if not previous or strength > previous[2]:
                        entries[sku] = (no, block, strength)
        if not entries:
            raise SourceError("В текстовом слое каталога Smartec не найдены модели.")
        return base, entries

    def discover(self, web: Web, query: str) -> list[Candidate]:
        base, entries = self.entries(datetime.now(timezone.utc).date())
        candidates = [Candidate(f"{base}#page={num}&model={sku}", block[:240], sku)
                      for sku, (num, block, _) in entries.items()
                      if part_number(query) == part_number(sku) or normalize(query) in normalize(block)]
        return sorted(candidates, key=lambda candidate: rank_candidate(query, candidate), reverse=True)[:120]

    def product(self, web: Web, url: str):
        base, entries = self.entries(datetime.now(timezone.utc).date())
        fragment = urlsplit(url).fragment
        sku = fragment.split("&model=", 1)[-1] if "&model=" in fragment else ""
        if sku not in entries:
            raise ProductMissing("Для общего PDF-каталога укажите точную модель Smartec.")
        page, _, _ = entries[sku]
        docs = [doc(f"Каталог Smartec, страница {page}", f"{base}#page={page}")]
        docs.extend(d for d in self.sources if sku.lower() in d.title.lower())
        product = self.make_product(sku, f"Smartec {sku}", base, {}, docs)
        return product.model_copy(update={"source_url": f"{base}#page={page}"})


class Smartec(WebCatalog):
    id = SmartecPdf.id
    name = SmartecPdf.name
    aliases = SmartecPdf.aliases
    homepage = "https://www.smartec-security.ru"
    hosts = SmartecPdf.hosts
    product_path = re.compile(r"/news/(?:[\w-]+/)*ST[\w.-]+\.htm", re.I)
    sections = ("/sitemap/",)
    sources = SmartecPdf.sources
    search_scope = "Модели и документы из карты сайта Smartec СКУД. При сбое сайта используются проверенные прямые карточки и PDF-каталог."
    direct_cards = {
        "ST-ER115": "/news/reader-controller/exit-button/exit-buttons/ST-ER115.htm",
        "ST-EX010": "/news/reader-controller/out-of-production/ST-EX010.htm",
    }

    def __init__(self):
        self.pdf = SmartecPdf()

    def discover(self, web: Web, query: str) -> list[Candidate]:
        try:
            results = super().discover(web, query)
        except SourceError as error:
            direct = [Candidate(self.homepage + path, f"Smartec {sku}", sku)
                      for sku, path in self.direct_cards.items() if part_number(query) in part_number(sku)]
            if direct:
                return direct
            try:
                return self.pdf.discover(web, query)
            except SourceError as fallback:
                raise SourceError(f"Карта сайта: {error} PDF-каталог: {fallback}") from fallback
        return results or self.pdf.discover(web, query)

    def by_sku(self, web: Web, sku: str):
        for model, path in self.direct_cards.items():
            if sku_key(model) == sku_key(sku):
                return self.product(web, self.homepage + path)
        return super().by_sku(web, sku)

    def product(self, web: Web, url: str):
        if urlsplit(url).path.endswith(".pdf"):
            return self.pdf.product(web, url)
        soup, base = web.page(url)
        title = node_text(soup.select_one("h1") or soup.title)
        sku = slug_text(url).removesuffix(".htm")
        if not title or part_number(sku) not in part_number(title):
            raise ProductMissing("Модель не подтверждена в заголовке карточки Smartec.")
        docs = {source.url: source for source in self.documents(soup, base)}
        docs.update({source.url: source for source in self.sources if sku.lower() in source.title.lower()})
        specs = visible_specs(soup)
        lifecycle_statements = ()
        if "/out-of-production/" in urlsplit(base).path:
            specs["Статус изделия"] = "Снято с производства"
            lifecycle_statements = ("Снято с производства",)
        return self.make_product(sku.upper(), title, base, specs, list(docs.values()),
                                 lifecycle_statements=lifecycle_statements)


WEB_CATALOGS = (Sigur(), Roxton(), Trassir(), Smartec())
