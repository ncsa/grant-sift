"""The nightly run must not hold SQLite's write lock across a fetch or a model
call (#90), and a page whose extraction failed must be read again next run.

Stdlib only:  python -m unittest discover tests
"""

import os
import sqlite3
import tempfile
import unittest
from unittest import mock

from grant_sift import adapters, db

URL = "https://funder.example/calls"
PAGE = "<main>" + "<p>Call for proposals: research software. Deadline soon.</p>" * 40 + "</main>"
CALL = {"program_name": "Research Software Fund", "synopsis": "s", "deadline": None}


class Resp:
    """Just enough of a requests.Response."""

    def __init__(self, text):
        self.text = text
        self.status_code = 200

    def raise_for_status(self):
        pass


class WriteLock(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.dir.name, "t.db")
        db.init(self.path)
        self.conn = db.connect(self.path)

    def tearDown(self):
        self.conn.close()
        self.dir.cleanup()

    def dashboard_save(self):
        """A dashboard write on its own connection, as a request makes one.

        A short busy timeout instead of the real 30 s: a held lock fails the
        test at once rather than after the timeout.
        """
        other = sqlite3.connect(self.path)
        try:
            other.execute("PRAGMA busy_timeout=200")
            other.row_factory = sqlite3.Row
            return db.set_subscriptions(other, "someone@example.test", ["closing-soon"])
        finally:
            other.close()

    def read_page(self, extract):
        with mock.patch.object(adapters.requests, "get", return_value=Resp(PAGE)), \
             mock.patch.object(adapters.llm, "extract_calls", side_effect=extract) as stub:
            got = adapters.foundation_page(self.conn, "Funder", URL)
        return got, stub

    def cached(self):
        return self.conn.execute(
            "SELECT count(*) FROM page_cache WHERE url = ?", (URL,)).fetchone()[0]

    def test_dashboard_can_save_while_a_page_is_extracted(self):
        # The model call is where a run spends its time. A save made during it
        # must not wait on the run.
        saved = []

        def extract(text, name, conn):
            saved.append(self.dashboard_save())
            return [CALL]

        got, _ = self.read_page(extract)
        self.assertEqual(saved, [["closing-soon"]])
        self.assertEqual([r["title"] for r in got], ["Research Software Fund"])

    def test_page_read_leaves_no_transaction_open(self):
        self.read_page(lambda text, name, conn: [CALL])
        self.assertFalse(self.conn.in_transaction)
        self.assertEqual(self.cached(), 1)

    def test_failed_extraction_is_retried_next_run(self):
        def down(text, name, conn):
            raise RuntimeError("No healthy endpoints for model")

        with self.assertRaises(RuntimeError):
            self.read_page(down)
        self.assertEqual(self.cached(), 0)
        self.assertFalse(self.conn.in_transaction)
        # Next run: the page reads as changed, so it is extracted this time.
        got, stub = self.read_page(lambda text, name, conn: [CALL])
        stub.assert_called_once()
        self.assertEqual(len(got), 1)

    def test_unchanged_page_skips_the_model(self):
        self.read_page(lambda text, name, conn: [CALL])
        got, stub = self.read_page(lambda text, name, conn: [CALL])
        self.assertIsNone(got)
        stub.assert_not_called()

    def test_page_with_no_calls_is_still_recorded(self):
        # Read successfully and found nothing is a real answer, unlike a failure.
        got, _ = self.read_page(lambda text, name, conn: [])
        self.assertEqual(got, [])
        self.assertEqual(self.cached(), 1)

    def test_source_run_bookkeeping_is_committed(self):
        db.record_source_run(self.conn, "Funder", "page", URL, True, 0, unchanged=True)
        self.assertFalse(self.conn.in_transaction)
        self.assertEqual(self.dashboard_save(), ["closing-soon"])

    def test_failed_source_run_is_committed(self):
        db.record_source_run(self.conn, "Funder", "page", URL, False, 0, "timed out")
        self.assertFalse(self.conn.in_transaction)


if __name__ == "__main__":
    unittest.main()
