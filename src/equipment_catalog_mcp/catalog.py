"""Shared types, source access, and engineering filters for catalog providers."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from datetime import datetime, timezone
from html import unescape
import json
import math
import re
from typing import Literal
from urllib.parse import urljoin, urlsplit

from bs4 import BeautifulSoup, Tag
import httpx
from pydantic import BaseModel, Field

Scalar = str | float | int | bool
Op = Literal["eq", "gte", "lte", "contains"]


class Document(BaseModel):
    title: str
    url: str
    kind: str


class Requirement(BaseModel):
    field: str = Field(min_length=1, max_length=100)
    op: Op = "eq"
    value: Scalar


class OfficialReplacement(BaseModel):
    sku: str
    source_url: str
    evidence: str
    product_url: str | None = None
    quantity: str | None = None
    old_quantity: str | None = None
    effective_date: str | None = None


class ProductLifecycle(BaseModel):
    status: Literal["unknown", "active", "phasing_out", "withdrawn", "discontinued"] = "unknown"
    source_url: str | None = None
    evidence: str | None = None
    replacements: list[OfficialReplacement] = Field(default_factory=list)


class Product(BaseModel):
    vendor: str
    sku: str
    name: str
    source_url: str
    retrieved_at: str
    specs: dict[str, str]
    attributes: dict[str, Scalar]
    documents: list[Document]
    lifecycle: ProductLifecycle = Field(default_factory=ProductLifecycle)


@dataclass(frozen=True)
class Candidate:
    url: str
    name: str = ""
    sku: str = ""


class SourceError(RuntimeError):
    """The provider could not be read or its public response format changed."""


class ProductMissing(SourceError):
    """A page does not contain the requested product."""


def normalize(text: str) -> str:
    text = " ".join(unescape(text).casefold().replace("ё", "е").split())
    text = re.sub(r"(?<=\d)\s*[×хx]\s*(?=\d)", "x", text)
    return text.replace("‐", "-").replace("‑", "-").replace("–", "-").replace("−", "-")


def sku_key(sku: str) -> str:
    return normalize(sku).replace(" ", "")


def compact(text: str) -> str:
    return " ".join(text.split())


def node_text(node: Tag | None) -> str:
    return compact(node.get_text(" ", strip=True)) if node else ""


LIFECYCLE_PHRASES = (
    ("discontinued", re.compile(r"(?<!не )\b(?:снят[аоы]? с производства|прекращен[оы]? производство)\b")),
    ("withdrawn", re.compile(r"(?<!не )\b(?:снят[аоы]?|выведен[аоы]?) из ассортимента\b")),
    ("phasing_out", re.compile(r"(?<!не )\b(?:снимается с производства|выводится из ассортимента|выводится из производства)\b")),
    ("active", re.compile(r"^(?:в производстве|серийно выпускается|серийное производство|выпускается)$")),
)
REPLACEMENT_ARTICLE = re.compile(
    r"\b(?:замена на (?:новый )?артикул|артикул замены|замен[её]н[ао]? на артикул)"
    r"\s*[:№]?\s*([\w][\w./-]{1,79})", re.I
)


def parse_lifecycle(sku: str, url: str, *statements: str) -> ProductLifecycle:
    lifecycle = ProductLifecycle()
    statements = tuple(map(compact, statements))
    for status, pattern in LIFECYCLE_PHRASES:
        evidence = next((
            s[max(0, match.start() - 65):match.end() + 125].strip()
            for s in statements if (match := pattern.search(s.lower().replace("ё", "е")))
        ), None)
        if evidence:
            lifecycle = ProductLifecycle(status=status, source_url=url, evidence=evidence)
            break
    replacements = {}
    for statement in statements:
        for match in REPLACEMENT_ARTICLE.finditer(statement):
            replacement = match[1].rstrip(".")
            key = sku_key(replacement)
            identifiable = any(char.isdigit() for char in replacement) or (
                replacement.isupper() and any(sep in replacement for sep in "-./_")
            )
            if key != sku_key(sku) and identifiable:
                replacements.setdefault(key, OfficialReplacement(
                    sku=replacement, source_url=url, evidence=match[0][:300],
                ))
    lifecycle.replacements = list(replacements.values())
    return lifecycle


def product_data(soup: BeautifulSoup) -> dict:
    for script in soup.select('script[type="application/ld+json"]'):
        try:
            parsed = json.loads(script.string or "")
        except (ValueError, TypeError):
            continue
        items = parsed if isinstance(parsed, list) else [parsed]
        for item in items:
            if isinstance(item, dict) and item.get("@type") == "Product":
                return item
    return {}


def collect_specs(rows, label_selector: str, value_selector: str) -> dict[str, str]:
    fields = {}
    for row in rows:
        label = node_text(row.select_one(label_selector)).rstrip(":")
        value = node_text(row.select_one(value_selector))
        if label and value:
            fields.setdefault(label, value)
    return fields


def number(text: Scalar) -> float | None:
    if isinstance(text, (int, float)) and not isinstance(text, bool):
        return float(text) if math.isfinite(text) else None
    # A single nominal value. Keep ranges, tolerances and multi-pole labels out.
    if not isinstance(text, str):
        return None
    match = re.fullmatch(
        r"\s*([+-]?\d+(?:[.,]\d+)?)\s*(?:мм[²2]?|mm[²2]?|м|m|а|a|ах|ax|ка|ka|в|v|ма|ma|п|p|u)?\s*",
        text, re.IGNORECASE
    )
    if not match:
        return None
    value = float(match[1].replace(",", "."))
    return value if math.isfinite(value) else None


def electrical_value(raw: str, desired_unit: str) -> float | None:
    match = re.fullmatch(r"([+-]?\d+(?:[.,]\d+)?)\s*(ма|ma|ка|ka|ах|ax|а|a)", raw, re.I)
    if not match:
        return number(raw) if re.fullmatch(r"[+-]?\d+(?:[.,]\d+)?", raw) else None
    factors = {"ма": .001, "ma": .001, "ка": 1000, "ka": 1000, "а": 1, "a": 1, "ах": 1, "ax": 1}
    return float(match[1].replace(",", ".")) * factors[match[2].casefold()] / factors[desired_unit]


def normalized_attributes(specs: dict[str, str]) -> dict[str, Scalar]:
    fields: dict[str, Scalar] = {}
    numeric = {
        "ширина": "width_mm", "ширина крышки": "width_mm", "высота": "height_mm",
        "глубина": "depth_mm", "длина": "length_mm", "толщина материала": "thickness_mm",
        "внешний диаметр кабеля": "cable_diameter_mm", "внешний диаметр": "cable_diameter_mm",
        "полезное сечение": "useful_section_mm2", "номинальный ток": "current_a",
        "номин ток": "current_a", "номин. ток": "current_a", "номинальный ток [in]": "current_a", "[in] номинальный ток": "current_a", "число полюсов": "poles",
        "количество полюсов": "poles", "общ. количество полюсов": "poles", "описание полюсов": "poles",
        "число пар": "pairs", "количество портов": "ports",
        "типоразмер по высоте": "rack_units",
    }
    labels = {
        "структура": "screen", "материал": "material", "цвет": "color",
        "цвет оболочки": "color", "тип лотка": "tray_type",
        "тип исполнения кабельного изделия (класс пожарной опасности)": "fire_rating",
        "защитное покрытие поверхности": "surface_finish", "серия продукта": "series",
        "прокладка": "installation", "тип монтажа": "installation",
        "перфорация в основании для монтажа": "base_perforation",
        "марка": "marking", "характеристика срабатывания": "trip_curve",
        "характеристика срабатывания (кривая тока)": "trip_curve",
        "характеристика срабатывания - кривая тока": "trip_curve",
        "степень защиты ip": "ip_rating", "описание полюсов": "pole_configuration",
        "тип дифференциальной защиты": "rcd_type", "тип устройства дифференциальной защиты": "rcd_type",
        "тип тока утечки": "rcd_type",
        "тип продукта": "product_type",
    }
    for label, raw_value in specs.items():
        key = normalize(label).split(",", 1)[0].rstrip(":")
        if key == "категория":
            fields.setdefault("category", re.sub(r"^(?:cat\.?|кат\.?)\s*", "", raw_value, flags=re.I))
        elif key in {"номин ток утечки", "номин. ток утечки"}:
            value = electrical_value(raw_value, "а")
            if value is not None:
                fields.setdefault("residual_current_ma", 1000 * value)
        elif key in {"номинальный дифференциальный ток", "чувствительность по току утечки",
                     "чувствительность защиты от тока утечки", "чувствительность защиты от замыкания на землю"}:
            value = electrical_value(raw_value, "ма")
            if value is not None:
                fields.setdefault("residual_current_ma", value)
        elif key == "количество полюсов" and re.fullmatch(r"\d+[pр]\+n", raw_value, re.I):
            fields.setdefault("pole_configuration", raw_value.upper().replace("Р", "P"))
        elif "отключающая способность" in key or "коммутационная способность" in key:
            if key == "отключающая способность по iec 60947-2":
                value = electrical_value(raw_value, "ка")
                if value is not None:
                    fields.setdefault("breaking_capacity_iec60947_2_ka", value)
                continue
            # IEC 60898 defines Icn. Some ETIM labels pair it with the Icu term.
            if re.search(r"(?:iec|мэк|en)\s*60898", key):
                value = electrical_value(raw_value, "ка")
                if value is not None:
                    fields.setdefault("icn_ka", value)
                continue
            for symbol in ("icn", "icu", "ics"):
                if re.search(r"\b" + symbol + r"\b", key):
                    value = electrical_value(raw_value, "ка")
                    if value is not None:
                        fields.setdefault(symbol + "_ka", value)
        name = numeric.get(key)
        if name:
            value = electrical_value(raw_value, "а") if name == "current_a" else number(raw_value)
            if value is not None:
                fields.setdefault(name, int(value) if value.is_integer() else value)
        if name := labels.get(key):
            fields.setdefault(name, raw_value)
    return fields


def meets(product: Product, requirement: Requirement) -> bool:
    field = normalize(requirement.field)
    if field == "sku":
        observed: Scalar | None = product.sku
    elif field == "name":
        observed = product.name
    else:
        observed = product.attributes.get(field)
        if observed is None:
            observed = next((v for k, v in product.specs.items() if normalize(k) == field), None)
    if observed is None:
        return False
    expected = requirement.value
    if requirement.op == "contains":
        return normalize(str(expected)) in normalize(str(observed))
    if field in {"sku", "name", "category", "screen", "ip_rating", "pole_configuration"}:
        return requirement.op == "eq" and normalize(str(observed)) == normalize(str(expected))
    obs_n, exp_n = number(observed), number(expected)
    if requirement.op == "gte":
        return obs_n is not None and exp_n is not None and obs_n >= exp_n
    if requirement.op == "lte":
        return obs_n is not None and exp_n is not None and obs_n <= exp_n
    if obs_n is not None and exp_n is not None:
        return obs_n == exp_n
    return normalize(str(observed)) == normalize(str(expected))


def rank_candidate(query: str, hint: Candidate) -> int:
    if hint.sku and sku_key(query) == sku_key(hint.sku):
        return 10_000
    text = normalize(f"{hint.name} {hint.sku}")
    target = normalize(query)
    tokens = re.findall(r"[a-zа-я0-9]+(?:[/.-][a-zа-я0-9]+)*", target)
    return (500 if target in text or target in normalize(hint.url) else 0) + sum(
        5 if token.isdigit() else 3 for token in set(tokens) if token in text
    )


class Web:
    def __init__(self, allowed_hosts: frozenset[str]):
        self.allowed_hosts = allowed_hosts
        self.client = httpx.Client(
            timeout=httpx.Timeout(9.0, connect=5.0),
            follow_redirects=False,
            headers={"User-Agent": "equipment-catalog-mcp/0.1", "Accept-Language": "ru"},
        )

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.client.close()

    def validate(self, url: str) -> str:
        try:
            parts = urlsplit(url)
            port = parts.port
        except ValueError as exc:
            raise SourceError("Некорректный адрес источника.") from exc
        if (parts.scheme != "https" or parts.hostname not in self.allowed_hosts
                or parts.username or parts.password or port not in (None, 443)):
            raise SourceError("Ссылка вне разрешённых доменов производителя.")
        return url

    def read(self, method: str, url: str, *, max_bytes: int, **kwargs) -> tuple[bytes, str, str]:
        base = url
        try:
            for _ in range(4):
                self.validate(url)
                with self.client.stream(method, url, **kwargs) as response:
                    if response.is_redirect and response.headers.get("location"):
                        if method != "GET":
                            raise SourceError("Поисковый запрос производителя переадресован.")
                        url = urljoin(str(response.url), response.headers["location"])
                        kwargs.pop("params", None)
                        continue
                    if response.status_code in (404, 410):
                        raise ProductMissing("Страница отсутствует у производителя.")
                    if response.status_code >= 400:
                        raise SourceError(f"Производитель вернул HTTP {response.status_code}.")
                    payload = bytearray()
                    for chunk in response.iter_bytes():
                        if len(payload) + len(chunk) > max_bytes:
                            raise SourceError(f"Ответ превысил допустимые {max_bytes // 1_000_000} МБ.")
                        payload.extend(chunk)
                    return bytes(payload), str(response.url), response.encoding or "utf8"
            raise SourceError("Слишком много переадресаций у производителя.")
        except httpx.RequestError as exc:
            raise SourceError(f"Ошибка связи с {urlsplit(base).hostname}: {type(exc).__name__}.") from exc

    def request(self, method: str, url: str, **kwargs) -> tuple[str, str]:
        data, final, encoding = self.read(method, url, max_bytes=8_000_000, **kwargs)
        return data.decode(encoding, errors="replace"), final

    def page(self, url: str, **kwargs) -> tuple[BeautifulSoup, str]:
        html, final = self.request("GET", url, **kwargs)
        return BeautifulSoup(html, "html.parser"), final


class Vendor(ABC):
    id: str
    name: str
    hosts: frozenset[str]
    homepage: str
    product_path: re.Pattern[str]
    sources: tuple[Document, ...]
    search_scope: str
    aliases: tuple[str, ...] = ()

    def product_url(self, base: str, href: str) -> str | None:
        url = urlsplit(urljoin(base, href))
        if (url.scheme != "https" or url.hostname not in self.hosts or url.username or url.password
                or not self.product_path.fullmatch(url.path)):
            return None
        return url._replace(query="", fragment="").geturl()

    def documents(self, root: Tag, base: str, selector: str = "a[href]") -> list[Document]:
        result: dict[str, Document] = {}
        for a in root.select(selector):
            href = a.get("href")
            if not href:
                continue
            url = urlsplit(urljoin(base, href))
            if url.scheme != "https" or url.hostname not in self.hosts or url.username or url.password:
                continue
            if not re.search(r"\.(pdf|zip|dwg|dxf|rfa|rvt|xlsx?)$", url.path, re.I):
                continue
            title = a.get("title") or node_text(a.select_one(".file-link__title")) or node_text(a)
            if not title or title.casefold() == "скачать":
                parent = a.find_parent(class_="docs2-card")
                title = node_text(parent) or url.path.split("/")[-1]
            title = compact(title)[:220]
            kind = document_kind(title, url.path)
            result.setdefault(url.geturl(), Document(title=title, url=url.geturl(), kind=kind))
        return sorted(result.values(), key=lambda d: d.kind == "catalog")[:24]

    def make_product(self, sku: str, name: str, url: str, specs: dict[str, str], docs: list[Document],
                     *, lifecycle_statements: tuple[str, ...] = ()) -> Product:
        if not sku or not name or not self.product_url(url, url):
            raise ProductMissing("Карточку товара и артикул не удалось подтвердить.")
        return Product(
            vendor=self.id, sku=sku, name=name, source_url=url,
            retrieved_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
            specs=specs, attributes=normalized_attributes(specs), documents=docs,
            lifecycle=parse_lifecycle(sku, url, name, *lifecycle_statements),
        )

    def enrich_lifecycle(self, web: Web, item: Product) -> Product:
        for replacement in item.lifecycle.replacements[:5]:
            if replacement.product_url:
                continue
            try:
                target = self.by_sku(web, replacement.sku)
            except SourceError:
                continue  # The official statement is still evidence for the article.
            if target and sku_key(target.sku) == sku_key(replacement.sku):
                replacement.product_url = target.source_url
        return item

    def exact_lifecycle(self, web: Web, sku: str) -> ProductLifecycle | None:
        """Read a separate manufacturer lifecycle register, where available."""
        return None

    @abstractmethod
    def discover(self, web: Web, query: str) -> list[Candidate]:
        """Return candidate public product-card URLs in vendor order."""

    @abstractmethod
    def product(self, web: Web, url: str) -> Product:
        """Read and validate a primary manufacturer card."""

    def by_sku(self, web: Web, sku: str) -> Product | None:
        hints = sorted(self.discover(web, sku), key=lambda c: rank_candidate(sku, c), reverse=True)
        exact_hints = [c for c in hints if sku_key(c.sku) == sku_key(sku)]
        for hint in (exact_hints or hints[:8]):
            try:
                item = self.product(web, hint.url)
            except ProductMissing:
                continue
            if sku_key(item.sku) == sku_key(sku):
                return item
        return None


def document_kind(title: str, path: str) -> str:
    label = normalize(title)
    if "сертификат" in label or "декларац" in label:
        return "certificate"
    if "паспорт" in label or "datasheet" in label:
        return "datasheet"
    if "чертеж" in label or path.lower().endswith((".dwg", ".dxf", ".rfa", ".rvt")):
        return "drawing"
    if "инструкц" in label or "регламент" in label or "руководство" in label:
        return "installation"
    if "каталог" in label or "альбом" in label:
        return "catalog"
    return "document"
