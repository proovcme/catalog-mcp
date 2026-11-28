"""MCP tools for finding products and their source documentation."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import logging
from typing import Annotated

from mcp.server.fastmcp import FastMCP
from pydantic import BaseModel, Field

from .catalog import Candidate, Document, Product, ProductMissing, Requirement, SourceError, Web
from .catalog import meets, normalize, rank_candidate, sku_key
from .vendors import VENDORS
from .pdf_catalog import PdfSearchResponse, search_pdf

mcp = FastMCP(
    "equipment-catalog",
    instructions=(
        "Поиск по открытым каталогам производителей. Для спецификации используйте карточку с точным "
        "артикулом и подтверждёнными характеристиками. Уточняйте область поиска и требуемые параметры. "
        "Ссылка на документ не подтверждает текущий статус сертификата или пригодность для проекта."
    ),
)


class VendorInfo(BaseModel):
    id: str
    name: str
    homepage: str
    search_scope: str


class VendorStatus(BaseModel):
    vendor: str
    status: str
    discovered: int = 0
    inspected: int = 0
    matched: int = 0
    note: str = ""


class SearchResponse(BaseModel):
    query: str
    products: list[Product]
    sources: list[VendorStatus]


class CatalogResponse(BaseModel):
    vendor: str
    documents: list[Document]


def selected_vendors(name: str):
    key = normalize(name)
    if key == "all":
        return list(VENDORS.values())
    for vendor in VENDORS.values():
        if key in {vendor.id, normalize(vendor.name), *vendor.aliases}:
            return [vendor]
    raise ValueError("Неизвестный производитель. Доступные значения вернёт list_vendors.")


def open_product(vendor, candidate: Candidate) -> tuple[Product | None, str]:
    try:
        with Web(vendor.hosts) as web:
            product = vendor.product(web, candidate.url)
        return product, ""
    except SourceError as exc:
        return None, str(exc)


def lookup(vendor, sku: str, product_url: str | None):
    try:
        with Web(vendor.hosts) as web:
            item = None
            if product_url:
                url = vendor.product_url(vendor.homepage, product_url)
                if not url:
                    return [], VendorStatus(vendor=vendor.id, status="unsupported_url")
                item = vendor.product(web, url)
                if sku_key(item.sku) != sku_key(sku):
                    return [], VendorStatus(vendor=vendor.id, status="sku_mismatch", inspected=1,
                                            note=f"В карточке указан артикул {item.sku}.")
            else:
                item = vendor.by_sku(web, sku)
            if item:
                return [item], VendorStatus(vendor=vendor.id, status="matched", inspected=1, matched=1)
            return [], VendorStatus(
                vendor=vendor.id, status="no_match",
                note="Точный артикул в доступных результатах не найден."
            )
    except ProductMissing:
        return [], VendorStatus(vendor=vendor.id, status="no_match", note="Карточка товара отсутствует.")
    except SourceError as exc:
        return [], VendorStatus(vendor=vendor.id, status="source_error", note=str(exc))


def search_vendor(vendor, query: str, requirements: list[Requirement], scan: int):
    try:
        with Web(vendor.hosts) as web:
            found = vendor.discover(web, query)
    except SourceError as exc:
        return [], VendorStatus(vendor=vendor.id, status="source_error", note=str(exc))

    by_url = {candidate.url.casefold(): candidate for candidate in found}
    ranked = sorted(by_url.values(), key=lambda c: rank_candidate(query, c), reverse=True)
    scoped = ranked[:scan]
    products: list[Product] = []
    failed: list[str] = []
    with ThreadPoolExecutor(max_workers=3) as pool:
        for item, error in pool.map(lambda c: open_product(vendor, c), scoped):
            if error:
                failed.append(error)
            if item and all(meets(item, req) for req in requirements):
                products.append(item)

    note = vendor.search_scope
    if failed:
        note += f" Ошибки чтения карточек: {len(failed)}. {failed[0]}"
    if len(ranked) > scan:
        note += f" Для фильтрации проверено {scan} из {len(ranked)} полученных ссылок."
    status = "matched" if products else "no_match"
    if failed:
        status = "partial" if products or len(failed) < len(scoped) else "source_error"
    return products, VendorStatus(
        vendor=vendor.id, status=status, discovered=len(ranked), inspected=len(scoped) - len(failed),
        matched=len(products), note=note,
    )


@mcp.tool()
def list_vendors() -> list[VendorInfo]:
    """Показать подключённых производителей и область поиска каждого."""
    return [
        VendorInfo(id=v.id, name=v.name, homepage=v.homepage, search_scope=v.search_scope)
        for v in VENDORS.values()
    ]


@mcp.tool()
def list_vendor_documents(
    vendor: Annotated[str, Field(min_length=1, max_length=60)] = "all",
    query: Annotated[str, Field(max_length=100)] = "",
) -> list[CatalogResponse]:
    """Найти официальные каталоги, альбомы, регламенты и страницы сертификатов в подключённых источниках."""
    t = normalize(query)
    groups = []
    for v in selected_vendors(vendor):
        docs = [doc for doc in v.sources if not t or t in normalize(doc.title + " " + doc.kind)]
        groups.append(CatalogResponse(vendor=v.id, documents=docs))
    return groups


@mcp.tool()
def get_product(
    sku: Annotated[str, Field(min_length=2, max_length=80)],
    vendor: Annotated[str, Field(min_length=1, max_length=60)] = "all",
    product_url: Annotated[str, Field(max_length=500)] | None = None,
) -> SearchResponse:
    """Прочитать карточку точного артикула. Допускается прямая ссылка на карточку выбранного производителя."""
    sku = sku.strip()
    if len(sku) < 2:
        raise ValueError("Укажите артикул.")
    vendors = selected_vendors(vendor)
    with ThreadPoolExecutor(max_workers=len(vendors)) as pool:
        records = list(pool.map(lambda v: lookup(v, sku, product_url), vendors))
    return SearchResponse(
        query=sku, products=[item for items, _ in records for item in items],
        sources=[status for _, status in records],
    )


@mcp.tool()
def search_products(
    query: Annotated[str, Field(min_length=2, max_length=120)],
    vendor: Annotated[str, Field(min_length=1, max_length=60)] = "all",
    requirements: Annotated[list[Requirement], Field(max_length=10)] | None = None,
    limit: Annotated[int, Field(ge=1, le=12)] = 5,
) -> SearchResponse:
    """Найти позиции по названию или серии и проверить требования по карточкам. Поля: width_mm, height_mm,
    length_mm, useful_section_mm2, cable_diameter_mm, category, screen, fire_rating, current_a, poles.
    Можно использовать исходное название характеристики. Числовые значения задаются в единицах поля.
    """
    query = query.strip()
    if len(query) < 2:
        raise ValueError("Укажите название или артикул.")
    vendors = selected_vendors(vendor)
    conditions = requirements or []
    scan = min(16, max(6, limit * (3 if conditions else 1)))
    with ThreadPoolExecutor(max_workers=len(vendors)) as pool:
        records = list(pool.map(lambda v: search_vendor(v, query, conditions, scan), vendors))
    all_products = [item for products, _ in records for item in products]
    ranked = sorted(all_products, key=lambda p: rank_candidate(
        query, Candidate(p.source_url, p.name, p.sku)), reverse=True)
    return SearchResponse(
        query=query, products=ranked[:limit], sources=[status for _, status in records],
    )


@mcp.tool()
def search_vendor_pdf(
    vendor: Annotated[str, Field(min_length=1, max_length=60)],
    url: Annotated[str, Field(min_length=8, max_length=1000)],
    query: Annotated[str, Field(min_length=2, max_length=150)],
    start_page: Annotated[int, Field(ge=1)] = 1,
    limit: Annotated[int, Field(ge=1, le=12)] = 5,
) -> PdfSearchResponse:
    """Искать фразу, артикул или номер узла в PDF производителя. Возвращает номера страниц PDF и фрагменты текста."""
    vendors = selected_vendors(vendor)
    if len(vendors) != 1:
        raise ValueError("Для PDF укажите одного производителя.")
    return search_pdf(vendors[0], url, query.strip(), start_page, limit)


def main():
    logging.getLogger("httpx").setLevel(logging.WARNING)
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
