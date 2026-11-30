"""Small curated SKU indexes for vendors without a stable public search API."""

from dataclasses import dataclass
import json
import re
from urllib.parse import quote, urlsplit

import pymupdf

from .catalog import Candidate, Document, ProductMissing, SourceError, Vendor, node_text, rank_candidate, sku_key


@dataclass(frozen=True)
class Card:
    sku: str
    title: str
    url: str
    documents: tuple[Document, ...] = ()


class IndexedVendor(Vendor):
    def __init__(self, vendor_id, name, homepage, cards, sources, aliases=()):
        self.id = vendor_id
        self.name = name
        self.homepage = homepage
        self.aliases = aliases
        self.cards = {card.url: card for card in cards}
        self.sources = sources
        urls = [homepage, *self.cards, *(doc.url for doc in sources)]
        urls.extend(doc.url for card in cards for doc in card.documents)
        self.hosts = frozenset(host for url in urls if (host := urlsplit(url).hostname))
        self.hosts |= frozenset("www." + host for host in self.hosts if host.count(".") == 1)
        paths = [re.escape(urlsplit(url).path.rstrip("/")) for url in self.cards]
        self.product_path = re.compile("(?:" + "|".join(paths) + ")/?" if paths else r"(?!)")
        self.search_scope = (
            f"Проверяемый индекс: {len(cards)} карточек производителя. Поиск ограничен индексом."
            if cards else "Подключены страницы документации производителя."
        )

    def discover(self, web, query):
        candidates = (Candidate(card.url, card.title, card.sku) for card in self.cards.values())
        return [candidate for candidate in candidates if rank_candidate(query, candidate) > 0]

    def product(self, web, url):
        base_path = urlsplit(url).path.rstrip("/")
        card = next(
            (card for card in self.cards.values() if urlsplit(card.url).path.rstrip("/") == base_path),
            None,
        )
        if card is None:
            raise ProductMissing("Карточки нет в проверяемом индексе производителя.")
        if base_path.endswith(".pdf"):
            payload, base, _ = web.read("GET", card.url, max_bytes=8_000_000)
            if not payload.startswith(b"%PDF-"):
                raise ProductMissing("Производитель вернул страницу вместо паспорта.")
            with pymupdf.open(stream=payload, filetype="pdf") as document:
                evidence = " ".join(page.get_text() for page in document)
            if sku_key(card.sku) not in sku_key(evidence):
                raise ProductMissing("Марка не найдена в паспорте производителя.")
            return self.make_product(card.sku, card.title, base, {}, list(card.documents))
        soup, base = web.page(card.url)
        title = node_text(soup.select_one("h1") or soup.title)
        metadata = " ".join(
            tag.get("content", "") for tag in
            soup.select('meta[property="og:title"], meta[property="og:description"], meta[name="description"]')
        )
        text = node_text(soup.select_one("main") or soup.body)
        if not self.product_url(base, base) or sku_key(card.sku) not in sku_key(f"{title} {metadata} {text}"):
            raise ProductMissing("Марка не подтверждена на странице производителя.")
        specs = {}
        for row in soup.select("table tr"):
            cells = row.find_all(["th", "td"], recursive=False)
            if len(cells) == 2:
                label, value = (node_text(cell) for cell in cells)
                if label and value and len(label) < 100 and len(value) < 500:
                    specs.setdefault(label.rstrip(":"), value)
        docs = {doc.url: doc for doc in self.documents(soup, base)}
        docs.update({doc.url: doc for doc in card.documents})
        return self.make_product(card.sku, card.title, base, specs, list(docs.values()))


def doc(title, url, kind="catalog"):
    return Document(title=title, url=url, kind=kind)


class Hyperline(IndexedVendor):
    api = "https://api.hyperline.ru"

    def __init__(self):
        super().__init__(
            "hyperline", "Hyperline", "https://hyperline.ru",
            (Card("UUTP4-C6-S23-IN-LSZH-WH-305", "Кабель U/UTP Cat 6 LSZH 305 м",
                  "https://hyperline.ru/product/uutp4-c6-s23-in-lszh-wh-305"),
             Card("PP3-19-24-8P8C-C6-110D", "Патч-панель 24 порта RJ45 Cat 6 1U",
                  "https://hyperline.ru/product/pp3-19-24-8p8c-c6-110d"),
             Card("PP2-19-24-8P8C-C6A-110D", "Патч-панель 24 порта RJ45 Cat 6A 1U",
                  "https://hyperline.ru/product/pp2-19-24-8p8c-c6a-110d")),
            (doc("Каталог Hyperline", "https://hyperline.ru/"),),
        )
        self.hosts |= frozenset({"api.hyperline.ru"})
        self.product_path = re.compile(r"/product/[a-z0-9-]+/?")
        self.search_scope = "Поиск по небольшому индексу. По прямой ссылке или точному артикулу читает публичный API Hyperline."

    def by_sku(self, web, sku):
        if not re.fullmatch(r"[0-9a-z-]+", sku, re.I):
            return super().by_sku(web, sku)
        item = self.product(web, self.homepage + "/product/" + sku.lower())
        return item if sku_key(item.sku) == sku_key(sku) else None

    def product(self, web, url):
        slug = urlsplit(url).path.rstrip("/").rsplit("/", 1)[-1]
        raw, _ = web.request("GET", f"{self.api}/products/{quote(slug, safe='')}")
        try:
            item = json.loads(raw)
        except ValueError as exc:
            raise SourceError("Hyperline вернул ответ в неожиданном формате.") from exc
        if not isinstance(item, dict) or not item.get("sku") or item.get("slug") != slug:
            raise ProductMissing("В API Hyperline не найдена точная карточка товара.")
        specs = {
            row["label"]: str(row["value"])
            for section in (item.get("sections") or [])
            for row in (section.get("rows") or [])
            if row.get("label") and isinstance(row.get("value"), (str, int, float))
        }
        if item.get("discontinued"):
            specs["Статус выпуска"] = "Снято с производства"
        source_url = self.homepage + "/product/" + slug
        return self.make_product(item["sku"], item.get("title", ""), source_url, specs, [])


INDEXED_VENDORS = (
    Hyperline(),
    IndexedVendor(
        "cmo", "ЦМО", "https://www.cmo.ru",
        (Card("ШРН-12.650.1", "Шкаф настенный ЦМО 19″, 12U, металлическая дверь",
              "https://www.cmo.ru/catalog/cmo/nastennye_telekommunikatsionnye_shkafy/svarnye_shkafy_shrn/"
              "shkaf_telekommunikatsionnyy_nastennyy_svarnoy_12u_600_650_syemnye_stenki_dver_metall/"),),
        (doc("Каталог ЦМО", "https://www.cmo.ru/catalog/cmo/"),),
        ("цмо", "компонент мастер"),
    ),
    IndexedVendor(
        "sigur", "Sigur", "https://sigur.com",
        (Card("MR100 v2", "Считыватель MR100 v2",
              "https://sigur.com/products/readers/mr100_v2/",
              (doc("Руководство MR100 v2", "https://sigur.com/doc/Sigur_MR100_v2.pdf", "manual"),)),),
        (doc("Документация Sigur", "https://sigur.com/docs/"),
         doc("Руководство E2", "https://sigur.com/doc/Sigur_E2.pdf", "manual")),
    ),
    IndexedVendor(
        "hikvision", "Hikvision", "https://www.hikvision.com",
        (Card("DS-2CD2143G2-IU", "IP-камера DS-2CD2143G2-IU",
              "https://assets.hikvision.com/prd/public/all/doc/sm000058856/DS-2CD2143G2-IU_Datasheet_20240724.pdf",
              (doc("Технические данные DS-2CD2143G2-IU",
                   "https://assets.hikvision.com/prd/public/all/doc/sm000058856/DS-2CD2143G2-IU_Datasheet_20240724.pdf",
                   "datasheet"),)),),
        (doc("Руководство коммутаторов PoE DS-3E",
             "https://assets.hikvision.com/prd/public/all/doc/m000008110/"
             "UD11877B-B_0318-26P-EMB-100M-Long-Range-PoE-Switch_Quick-Start-Guide_V1.1_20190916.pdf",
             "manual"),),
    ),
    IndexedVendor(
        "roxton", "ROXTON", "https://roxton.pro",
        (Card("PA-620T", "Потолочный громкоговоритель ROXTON PA-620T",
              "https://roxton.pro/katalog/gromkogovoriteli/potolochnye/pa-620t",
              (doc("Инструкция PA-620T", "https://roxton.pro/media/catalog/item/1000/188/PA-620TRoxton.pdf",
                   "manual"),)),),
        (doc("Потолочные громкоговорители ROXTON", "https://roxton.pro/katalog/gromkogovoriteli/potolochnye"),),
    ),
    IndexedVendor(
        "trassir", "TRASSIR", "https://trassir.ru", (),
        (doc("Программное обеспечение TRASSIR", "https://trassir.ru/support/soft/"),
         doc("TRASSIR VMS", "https://solutions.trassir.ru/vms-new")),
    ),
    IndexedVendor(
        "puls", "НПО Пульс", "https://www.npopuls.ru", (),
        (doc("Противопожарное оборудование НПО Пульс", "https://www.npopuls.ru/products/"),),
        ("пульс", "нпо пульс"),
    ),
    IndexedVendor(
        "tyco", "TYCO", "https://firesuppression.jci.com", (),
        (doc("Каталог оросителей TYCO", "https://firesuppression.jci.com/Tyco-Fire-Sprinkler-Products"),),
    ),
    IndexedVendor(
        "valtec", "VALTEC", "https://valtec.ru", (),
        (doc("Каталоги и альбомы VALTEC", "https://valtec.ru/document/technical/techdoc/technical-catalog.html"),
         doc("Каталог оборудования VALTEC", "https://valtec.ru/catalog/")),
    ),
    IndexedVendor(
        "concord", "Конкорд", "https://concordcable.ru", (),
        (doc("Силовой кабель. Конкорд", "https://concordcable.ru/cable/silovoj-kabel/"),),
        ("конкорд",),
    ),
    IndexedVendor(
        "smartec", "Smartec", "https://smartec-security.ru", (),
        (doc("Технический лист ST-EX010", "https://smartec-security.ru/docs/catalog/st_rex_datasheet_2%289%29.pdf",
             "datasheet"),
         doc("Технический лист ST-ER115", "https://smartec-security.ru/docs/catalog/ST-ER115_datasheet.pdf",
             "datasheet")),
    ),
    IndexedVendor(
        "k-engineering", "К-Инженеринг", "https://k-eng.ru", (),
        (doc("Паспорт БИРП-12 серии В", "https://k-eng.ru/images/DOC/passport/passport-birpB_12%D0%92.pdf",
             "manual"),),
        ("к-инженеринг",),
    ),
)
