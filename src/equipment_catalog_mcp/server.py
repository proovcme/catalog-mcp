"""MCP tools for finding products and their source documentation."""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import json
import logging
from threading import Event, Thread
from typing import Annotated

from mcp.server.fastmcp import FastMCP
from pydantic import BaseModel, Field

from .catalog import Candidate, Document, Product, ProductLifecycle, ProductMissing, Requirement, SourceError, Web
from .catalog import meets, normalize, rank_candidate, sku_key
from .monitor import Change, Monitor, Observation, Watch, read_source, run_worker, state_path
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
    lifecycle: ProductLifecycle | None = None
    lifecycle_error: str = ""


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
            product = vendor.enrich_lifecycle(web, vendor.product(web, candidate.url))
        return product, ""
    except SourceError as exc:
        return None, str(exc)


def lookup(vendor, sku: str, product_url: str | None):
    with Web(vendor.hosts) as web:
        item = None
        status = "no_match"
        note = "Точный артикул в доступных результатах не найден."
        try:
            if product_url is not None:
                if not (url := vendor.product_url(vendor.homepage, product_url)):
                    return [], VendorStatus(vendor=vendor.id, status="unsupported_url")
                item = vendor.product(web, url)
                if sku_key(item.sku) != sku_key(sku):
                    status, note, item = "sku_mismatch", f"В карточке указан артикул {item.sku}.", None
            else:
                item = vendor.by_sku(web, sku)
        except ProductMissing:
            note = "Карточка товара отсутствует."
        except SourceError as exc:
            status, note = "source_error", str(exc)

        lifecycle_error = ""
        try:
            lifecycle = vendor.exact_lifecycle(web, sku)
        except SourceError as exc:
            lifecycle_error, lifecycle = str(exc), None
        if item is not None:
            if lifecycle is not None:
                item.lifecycle = lifecycle
            item = vendor.enrich_lifecycle(web, item)
            return [item], VendorStatus(vendor=vendor.id, status="matched", inspected=1, matched=1,
                                        lifecycle_error=lifecycle_error)
        if lifecycle is not None and status != "sku_mismatch":
            status = "lifecycle_only"
        return [], VendorStatus(vendor=vendor.id, status=status, note=note,
                                lifecycle=lifecycle, lifecycle_error=lifecycle_error)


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
    product_url: Annotated[str, Field(max_length=1000)] | None = None,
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


def fetch_watch(watch: Watch) -> tuple[str, str, dict | None]:
    vendor = VENDORS.get(watch.vendor)
    if vendor is None:
        raise SourceError("Производитель больше не поддерживается конфигурацией MCP.")
    if watch.kind == "source":
        return "matched", "", read_source(vendor, watch.target)
    product_url = watch.product_url
    if not product_url and watch.snapshot:
        saved_url = watch.snapshot.get("source_url", "")
        product_url = vendor.product_url(vendor.homepage, saved_url) if saved_url else None
    items, source = lookup(vendor, watch.target, product_url)
    if product_url and source.status in {"no_match", "sku_mismatch"}:
        items, source = lookup(vendor, watch.target, None)
    snapshot = items[0].model_dump(mode="json", exclude={"retrieved_at"}) if items else None
    if snapshot is not None:
        snapshot["documents"].sort(key=lambda d: (d["url"], d["kind"], d["title"]))
        if source.lifecycle_error and snapshot["lifecycle"]["status"] == "unknown":
            snapshot.pop("lifecycle")
    elif source.lifecycle:
        snapshot = {"lifecycle": source.lifecycle.model_dump(mode="json")}
    if snapshot and "lifecycle" in snapshot:
        replacements = snapshot["lifecycle"]["replacements"]
        previous = (watch.snapshot or {}).get("lifecycle", {}).get("replacements", [])
        known_links = {(sku_key(r["sku"]), r["source_url"]): r["product_url"] for r in previous}
        for replacement in replacements:
            key = sku_key(replacement["sku"]), replacement["source_url"]
            if not replacement["product_url"] and key in known_links:
                replacement["product_url"] = known_links[key]
        replacements.sort(
            key=lambda r: (sku_key(r["sku"]), r["effective_date"] or "", r["quantity"] or ""),
        )
    note = " ".join(filter(None, (source.note, source.lifecycle_error)))
    return source.status, note, snapshot


@mcp.tool()
def watch_catalog(
    vendor: Annotated[str, Field(min_length=1, max_length=60)],
    sku: Annotated[str, Field(min_length=2, max_length=80)] | None = None,
    source_url: Annotated[str, Field(max_length=2000)] | None = None,
    product_url: Annotated[str, Field(max_length=1000)] | None = None,
    interval_hours: Annotated[int, Field(ge=1, le=720)] = 24,
) -> Watch:
    """Поставить на мониторинг точный артикул или URL каталога производителя. Укажите sku либо source_url."""
    vendors = selected_vendors(vendor)
    if len(vendors) != 1 or (sku is None) == (source_url is None):
        raise ValueError("Укажите одного производителя и либо точный артикул, либо URL источника.")
    adapter = vendors[0]
    if sku is None:
        if product_url:
            raise ValueError("Ссылка на карточку применима только при мониторинге артикула.")
        with Web(adapter.hosts) as web:
            target = web.validate(source_url.strip())
        return Monitor(state_path()).add(adapter.id, "source", target, None, interval_hours)
    sku = sku.strip()
    if len(sku) < 2:
        raise ValueError("Укажите точный артикул.")
    if product_url:
        product_url = adapter.product_url(adapter.homepage, product_url)
        if not product_url:
            raise ValueError("Укажите поддерживаемый URL карточки производителя.")
    return Monitor(state_path()).add(adapter.id, "article", sku, product_url, interval_hours)


@mcp.tool()
def list_catalog_watches(include_disabled: bool = False) -> list[Watch]:
    """Показать список мониторинга, дату и результат последней проверки и последний подтверждённый снимок."""
    return Monitor(state_path()).list(include_disabled)


@mcp.tool()
def check_catalog_updates(
    watch_id: Annotated[int, Field(ge=1)] | None = None,
    force: bool = False,
    limit: Annotated[int, Field(ge=1, le=25)] = 10,
) -> list[Observation]:
    """Проверить наступившие сроки мониторинга. force проверяет позиции досрочно, watch_id ограничивает одной."""
    return Monitor(state_path()).check(fetch_watch, watch_id=watch_id, force=force, limit=limit)


@mcp.tool()
def list_catalog_changes(
    watch_id: Annotated[int, Field(ge=1)] | None = None,
    after_id: Annotated[int, Field(ge=0)] = 0,
    limit: Annotated[int, Field(ge=1, le=100)] = 30,
) -> list[Change]:
    """Читать историю изменений в порядке наблюдения. Передайте последний id как after_id для следующей страницы."""
    return Monitor(state_path()).changes(watch_id, after_id, limit)


@mcp.tool()
def stop_catalog_watch(watch_id: Annotated[int, Field(ge=1)]) -> bool:
    """Остановить проверку позиции или источника и сохранить накопленную историю."""
    return Monitor(state_path()).disable(watch_id)


def main():
    logging.getLogger("httpx").setLevel(logging.WARNING)
    parser = argparse.ArgumentParser()
    parser.add_argument("--check-updates", action="store_true", help="Check due watches once and return JSON.")
    parser.add_argument("--force", action="store_true", help="Check watches before their due time.")
    args = parser.parse_args()
    if args.check_updates:
        rows = Monitor(state_path()).check(fetch_watch, force=args.force, limit=100)
        print(json.dumps([row.model_dump() for row in rows], ensure_ascii=False))
        return
    if args.force:
        parser.error("--force requires --check-updates")
    stop = Event()
    worker = Thread(target=run_worker, args=(stop, fetch_watch), name="catalog-monitor", daemon=True)
    worker.start()
    try:
        mcp.run(transport="stdio")
    finally:
        stop.set()


if __name__ == "__main__":
    main()
