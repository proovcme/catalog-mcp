"""Persistent, local monitoring for exact articles and manufacturer catalog URLs."""

from __future__ import annotations

from contextlib import closing, contextmanager
from datetime import datetime, timezone
from hashlib import sha256
import json
import logging
import os
from pathlib import Path
import sqlite3
from threading import Event
from time import time
from typing import Callable, Literal
from urllib.parse import urlsplit
from uuid import uuid4

from bs4 import BeautifulSoup
from pydantic import BaseModel

from .catalog import ProductMissing, SourceError, Vendor, Web, node_text, sku_key

Kind = Literal["article", "source"]
Fetch = Callable[["Watch"], tuple[str, str, dict | None]]
log = logging.getLogger(__name__)


class Watch(BaseModel):
    id: int
    vendor: str
    kind: Kind
    target: str
    product_url: str | None
    interval_hours: int
    enabled: bool
    last_checked: str | None
    last_status: str
    last_error: str
    snapshot: dict | None


class Observation(BaseModel):
    watch_id: int
    result: str
    source_status: str
    checked_at: str
    note: str = ""


class Change(BaseModel):
    id: int
    watch_id: int
    vendor: str
    kind: Kind
    target: str
    observed_at: str
    event: str
    before: dict
    after: dict


SCHEMA = """
CREATE TABLE IF NOT EXISTS watches (
  id INTEGER PRIMARY KEY, vendor TEXT NOT NULL, kind TEXT NOT NULL, target TEXT NOT NULL,
  target_key TEXT NOT NULL, product_url TEXT, interval_hours INTEGER NOT NULL,
  enabled INTEGER NOT NULL DEFAULT 1, next_check INTEGER NOT NULL DEFAULT 0,
  claim TEXT, lease_until INTEGER NOT NULL DEFAULT 0, last_checked TEXT,
  last_status TEXT NOT NULL DEFAULT 'pending', last_error TEXT NOT NULL DEFAULT '',
  snapshot TEXT, UNIQUE(vendor, kind, target_key)
);
CREATE TABLE IF NOT EXISTS changes (
  id INTEGER PRIMARY KEY, watch_id INTEGER NOT NULL REFERENCES watches(id),
  observed_at TEXT NOT NULL, event TEXT NOT NULL, before TEXT NOT NULL, after TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_monitor_due ON watches(enabled, next_check);
CREATE INDEX IF NOT EXISTS idx_monitor_events ON changes(watch_id, id);
"""


def state_path() -> Path:
    if configured := os.getenv("EQUIPMENT_CATALOG_MONITOR_DB"):
        return Path(configured).expanduser()
    local = os.getenv("LOCALAPPDATA") if os.name == "nt" else os.getenv("XDG_STATE_HOME")
    base = Path(local) if local else Path.home() / ".local" / "state"
    return base / "equipment-catalog-mcp" / "monitor.sqlite3"


def watch_model(row: sqlite3.Row) -> Watch:
    values = dict(row)
    values["snapshot"] = json.loads(row["snapshot"]) if row["snapshot"] else None
    return Watch.model_validate(values)


class Monitor:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        with self.connect() as db:
            db.executescript(SCHEMA)

    @contextmanager
    def connect(self):
        with closing(sqlite3.connect(self.path, timeout=10)) as db, db:
            db.row_factory = sqlite3.Row
            yield db

    def add(self, vendor: str, kind: Kind, target: str,
            product_url: str | None, interval_hours: int) -> Watch:
        key = sku_key(target) if kind == "article" else target
        with self.connect() as db:
            row = db.execute(
                """INSERT INTO watches(vendor, kind, target, target_key, product_url, interval_hours)
                   VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(vendor, kind, target_key) DO UPDATE SET
                   product_url=COALESCE(excluded.product_url, watches.product_url),
                   interval_hours=excluded.interval_hours, enabled=1, next_check=0, claim=NULL, lease_until=0
                   WHERE watches.enabled=0 OR watches.interval_hours<>excluded.interval_hours
                     OR (excluded.product_url IS NOT NULL AND watches.product_url IS NOT excluded.product_url)
                   RETURNING *""", (vendor, kind, target, key, product_url, interval_hours),
            ).fetchone()
            if row is None:
                row = db.execute(
                    "SELECT * FROM watches WHERE vendor=? AND kind=? AND target_key=?", (vendor, kind, key),
                ).fetchone()
        return watch_model(row)

    def list(self, include_disabled: bool) -> list[Watch]:
        with self.connect() as db:
            rows = db.execute("SELECT * FROM watches WHERE enabled=1 OR ? ORDER BY id", (include_disabled,))
            return [watch_model(row) for row in rows]

    def disable(self, watch_id: int) -> bool:
        with self.connect() as db:
            return bool(db.execute(
                "UPDATE watches SET enabled=0, claim=NULL, lease_until=0 WHERE id=? AND enabled=1",
                (watch_id,),
            ).rowcount)

    def changes(self, watch_id: int | None, after_id: int, limit: int) -> list[Change]:
        with self.connect() as db:
            rows = db.execute(
                """SELECT changes.*, vendor, kind, target FROM changes JOIN watches ON watches.id=watch_id
                   WHERE changes.id>? AND (? IS NULL OR watch_id=?) ORDER BY changes.id LIMIT ?""",
                (after_id, watch_id, watch_id, limit),
            )
            return [Change.model_validate(dict(row) | {
                "before": json.loads(row["before"]), "after": json.loads(row["after"]),
            }) for row in rows]

    def check(self, fetch: Fetch, *, force: bool = False, watch_id: int | None = None,
              limit: int = 10) -> list[Observation]:
        started = int(time())
        with self.connect() as db:
            due_ids = [row["id"] for row in db.execute(
                """SELECT id FROM watches WHERE enabled=1 AND lease_until<=? AND (next_check<=? OR ?)
                   AND (? IS NULL OR id=?) ORDER BY next_check, id LIMIT ?""",
                (started, started, force, watch_id, watch_id, limit),
            )]
        observations = []
        for due_id in due_ids:
            claim = uuid4().hex
            with self.connect() as db:
                now = int(time())
                row = db.execute(
                    """UPDATE watches SET claim=?, lease_until=? WHERE id=? AND enabled=1
                       AND lease_until<=? AND (next_check<=? OR ?) RETURNING *""",
                    (claim, now + 1800, due_id, now, now, force),
                ).fetchone()
            if row is None:
                continue
            watch = watch_model(row)
            try:
                status, note, snapshot = fetch(watch)
            except ProductMissing as exc:
                status, note, snapshot = "no_match", str(exc), None
            except SourceError as exc:
                status, note, snapshot = "source_error", str(exc), None
            except Exception:
                log.exception("Ошибка при проверке записи мониторинга %s.", watch.id)
                status, note, snapshot = "source_error", "Ошибка обработки ответа производителя.", None
            observation = self.record(watch, claim, status, note, snapshot)
            if observation is not None:
                observations.append(observation)
        return observations

    def record(self, watch: Watch, claim: str, status: str, note: str,
               snapshot: dict | None) -> Observation | None:
        observed_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
        old = watch.snapshot
        before, after = {}, {}
        save = old
        event = None
        if snapshot is not None:
            # An official register may prove a status after the original card disappears.
            # Preserve the last card. A recovered card replaces its prior snapshot.
            save = (old or {}) | snapshot
            if old is None:
                result = "baseline"
                event = "baseline"
                after = save.copy()
            else:
                keys = sorted(k for k in save.keys() | old.keys() if old.get(k) != save.get(k))
                before = {key: old.get(key) for key in keys}
                after = {key: save.get(key) for key in keys}
                result = "changed" if keys else "unchanged"
                event = "changed" if keys else None
        else:
            result = status
        if status != watch.last_status and watch.last_status != "pending":
            before["source_status"] = watch.last_status
            after["source_status"] = status
            event = event or "source_status"
        interval = watch.interval_hours * 3600
        delay = interval if status in {"matched", "lifecycle_only"} else min(interval, 3600)
        with self.connect() as db:
            changed = db.execute(
                """UPDATE watches SET snapshot=?, last_status=?, last_error=?, last_checked=?,
                   next_check=?, lease_until=0, claim=NULL WHERE id=? AND enabled=1 AND claim=?""",
                (json.dumps(save, ensure_ascii=False) if save is not None else None,
                 status, note, observed_at, int(time()) + delay, watch.id, claim),
            ).rowcount
            if not changed:
                return None
            if event:
                db.execute(
                    "INSERT INTO changes(watch_id, observed_at, event, before, after) VALUES (?, ?, ?, ?, ?)",
                    (watch.id, observed_at, event, json.dumps(before, ensure_ascii=False),
                     json.dumps(after, ensure_ascii=False)),
                )
        return Observation(watch_id=watch.id, result=result, source_status=status,
                           checked_at=observed_at, note=note)


def read_source(vendor: Vendor, url: str) -> dict:
    with Web(vendor.hosts) as web:
        payload, final, encoding = web.read("GET", url, max_bytes=160_000_000)
    if not payload or not payload[:4096].strip():
        raise SourceError("Источник вернул пустой ответ.")
    sample = payload[:4096].lstrip().lower()
    if b"<!doctype html" in sample or b"<html" in sample:
        if Path(urlsplit(url).path).suffix.lower() in {".pdf", ".xml", ".json", ".zip", ".xlsx", ".csv"}:
            raise SourceError("Производитель вернул HTML вместо запрошенного файла каталога.")
        soup = BeautifulSoup(payload.decode(encoding, errors="replace"), "html.parser")
        for node in soup.select("script, style, noscript, header, footer, nav, form, iframe"):
            node.decompose()
        root = soup.select_one("main, [role=main]") or soup.body or soup
        links = [(node_text(link), link["href"]) for link in root.select("a[href]")]
        payload = json.dumps([node_text(root), links], ensure_ascii=False).encode()
        mode = "html_content"
    else:
        mode = "bytes"
    return {"url": final, "sha256": sha256(payload).hexdigest(), "mode": mode}


def run_worker(stop: Event, fetch: Fetch):
    while not stop.is_set():
        try:
            Monitor(state_path()).check(fetch)
        except (OSError, sqlite3.Error):
            log.exception("Не удалось проверить каталог по расписанию.")
        stop.wait(60)
