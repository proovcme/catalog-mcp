"""Page-level evidence from manufacturer PDF documents."""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import re
from urllib.parse import urlsplit

from pydantic import BaseModel, Field
import pymupdf

from .catalog import SourceError, Vendor, Web, compact


class PdfHit(BaseModel):
    page: int
    excerpt: str


class PdfSearchResponse(BaseModel):
    source_url: str
    status: str
    query: str
    sha256: str | None = None
    retrieved_at: str | None = None
    page_count: int = 0
    last_page_checked: int = 0
    more_pages: bool = False
    hits: list[PdfHit] = Field(default_factory=list)
    note: str = ""


def search_pdf(vendor: Vendor, url: str, query: str, start: int, limit: int) -> PdfSearchResponse:
    if len(query) < 2:
        raise ValueError("Введите артикул или фразу для поиска.")
    path = urlsplit(url).path.lower()
    download = (
        vendor.id == "rubezh" and re.fullmatch(r"/download/file/[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}/?", path)
        or vendor.id == "bolid" and re.fullmatch(r"/files/[0-9]+/[0-9]+/h_[0-9a-f]{32}", path)
    )
    if not path.endswith(".pdf") and not download:
        return PdfSearchResponse(source_url=url, query=query, status="unsupported_source",
                                 note="Требуется прямая ссылка на PDF производителя.")
    try:
        with Web(vendor.hosts) as web:
            payload, final, _ = web.read("GET", url, max_bytes=55_000_000)
        if not payload.startswith(b"%PDF-"):
            raise SourceError("Сервер вернул файл в другом формате.")
        retrieved = datetime.now(timezone.utc).isoformat(timespec="seconds")
        digest = hashlib.sha256(payload).hexdigest()
        with pymupdf.open(stream=payload, filetype="pdf") as document:
            if document.needs_pass:
                raise SourceError("Документ защищён паролем.")
            total = len(document)
            if start > total:
                return PdfSearchResponse(source_url=final, query=query, status="no_page", page_count=total,
                                         sha256=digest, retrieved_at=retrieved)
            target = compact(query).lower()
            hits = []
            last = start - 1
            searchable = 0
            for index in range(start - 1, min(total, start + 499)):
                page = document[index]
                last = index + 1
                text = compact(page.get_text().replace("\u00ad", "-").replace("\u2011", "-"))
                if text:
                    searchable += 1
                lower = text.lower()
                at = lower.find(target)
                if at >= 0:
                    left, right = max(at - 120, 0), min(at + len(target) + 180, len(text))
                    excerpt = ("…" if left else "") + text[left:right] + ("…" if right < len(text) else "")
                    hits.append(PdfHit(page=last, excerpt=excerpt))
                    if len(hits) >= limit:
                        break
        return PdfSearchResponse(
            source_url=final, status="matched" if hits else "no_match" if searchable else "no_text",
            query=query, sha256=digest, retrieved_at=retrieved, page_count=total, last_page_checked=last,
            more_pages=last < total, hits=hits, note="Номера страниц указаны по PDF. Поиск идёт по текстовому слою.",
        )
    except (SourceError, pymupdf.FileDataError) as exc:
        message = str(exc) if isinstance(exc, SourceError) else "Не удалось прочитать PDF."
        return PdfSearchResponse(source_url=url, query=query, status="source_error", note=message)
