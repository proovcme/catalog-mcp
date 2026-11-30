import tempfile
from pathlib import Path
from threading import Event, Thread
import unittest
from unittest.mock import patch

from equipment_catalog_mcp.catalog import SourceError
from equipment_catalog_mcp.monitor import Monitor, read_source
from equipment_catalog_mcp.vendors import Iek


class MonitorTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "watch.sqlite3"
        self.monitor = Monitor(self.path)

    def test_official_discontinuation_survives_missing_card_and_temporary_failure(self):
        watch = self.monitor.add("iek", "article", "OLD-1", None, 24)
        active = {"source_url": "https://www.iek.ru/card", "lifecycle": {"status": "active"}}
        replacement = {"sku": "NEW-2", "source_url": "https://www.iek.ru/proof"}
        end = {"lifecycle": {"status": "discontinued", "replacements": [replacement]}}
        observations = iter([
            ("matched", "", active), ("no_match", "Карточка недоступна", None),
            ("lifecycle_only", "", end), ("source_error", "ReadTimeout", None), ("lifecycle_only", "", end),
        ])
        fetched = lambda _: next(observations)
        self.assertEqual("baseline", self.monitor.check(fetched)[0].result)
        self.assertEqual([], self.monitor.check(fetched))
        self.assertEqual("no_match", self.monitor.check(fetched, force=True)[0].result)
        self.assertEqual("active", self.monitor.list(False)[0].snapshot["lifecycle"]["status"])
        self.assertEqual("changed", self.monitor.check(fetched, force=True)[0].result)
        self.assertEqual("source_error", self.monitor.check(fetched, force=True)[0].result)
        self.assertEqual("unchanged", self.monitor.check(fetched, force=True)[0].result)
        reopened = Monitor(self.path)
        events = reopened.changes(watch.id, 0, 10)
        self.assertEqual(["baseline", "source_status", "changed", "source_status", "source_status"],
                         [event.event for event in events])
        self.assertEqual(end["lifecycle"], events[2].after["lifecycle"])
        self.assertEqual(active["source_url"], reopened.list(False)[0].snapshot["source_url"])
        self.assertEqual(events[3:], reopened.changes(watch.id, events[2].id, 10))

    def test_reenrollment_preserves_baseline_and_source_revisions(self):
        watch = self.monitor.add("iek", "source", "https://www.iek.ru/catalog.pdf", None, 24)
        self.monitor.check(lambda _: ("matched", "", {"sha256": "A"}))
        self.assertTrue(self.monitor.disable(watch.id))
        self.assertFalse(self.monitor.disable(watch.id))
        self.assertEqual([], self.monitor.check(lambda _: self.fail("disabled watch checked"), force=True))
        resumed = self.monitor.add(watch.vendor, watch.kind, watch.target, None, 2)
        self.assertEqual(watch.id, resumed.id)
        self.assertEqual({"sha256": "A"}, resumed.snapshot)
        self.assertEqual("changed", self.monitor.check(lambda _: ("matched", "", {"sha256": "B"}))[0].result)
        self.assertEqual({"sha256": "A"}, self.monitor.changes(watch.id, 1, 1)[0].before)

    def test_another_process_cannot_check_a_claimed_watch(self):
        self.monitor.add("iek", "article", "OLD-1", None, 24)
        started, release = Event(), Event()

        def fetch(_):
            started.set()
            if not release.wait(5):
                raise AssertionError("Claim was not released in time")
            return "matched", "", {"name": "old"}

        worker = Thread(target=lambda: self.monitor.check(fetch))
        worker.start()
        try:
            self.assertTrue(started.wait(5))
            self.assertEqual([], Monitor(self.path).check(lambda _: self.fail("double claim"), force=True))
        finally:
            release.set()
            worker.join(5)
        self.assertFalse(worker.is_alive())
        self.assertEqual(1, len(self.monitor.changes(None, 0, 10)))

    @patch("equipment_catalog_mcp.monitor.Web")
    def test_html_navigation_churn_and_file_revision(self, web):
        read = web.return_value.__enter__.return_value.read
        url = "https://www.iek.ru/catalog"
        html = lambda dynamic, card: (
            f"<html><body><header>{dynamic}</header><main><a href='/old'>{card}</a></main></body></html>"
        ).encode()
        read.side_effect = [(html("1", "Old"), url, "utf8"), (html("2", "Old"), url, "utf8"),
                            (html("3", "New"), url, "utf8"), (html("4", "Error"), url, "utf8")]
        first, same, changed = [read_source(Iek(), url) for _ in range(3)]
        self.assertEqual(first["sha256"], same["sha256"])
        self.assertNotEqual(first["sha256"], changed["sha256"])
        with self.assertRaises(SourceError):
            read_source(Iek(), url + ".pdf")
