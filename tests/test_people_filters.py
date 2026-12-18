"""Advanced search by staff member and by roster contact (#97).

Stdlib only:  python -m unittest discover tests
"""

import os
import tempfile
import unittest
from datetime import date, timedelta
from unittest import mock

from fastapi.testclient import TestClient

from grant_sift import catalogue, db, server

LATER = (date.today() + timedelta(days=60)).isoformat()
COMMA = "Praveen Kumar (PI, Civil and Environmental Engineering)"

ROB = {"name": "Rob Kooper", "email": "kooper@illinois.edu"}
JANE = {"name": "Jane Smith", "email": "jsmith@illinois.edu"}
NOMAIL = {"name": "Jong Lee", "email": None}

# Roster party -> our people who know them: what pipeline.contact_index gives.
CONTACTS = {
    "ada lovelace": {"our_contact": [ROB]},
    "grace hopper": {"our_contact": [ROB, JANE]},
    COMMA.lower(): {"our_contact": [NOMAIL]},
}


class PeopleFilters(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.path = os.path.join(self.dir.name, "t.db")
        db.init(self.path)
        self.conn = db.connect(self.path)
        self.addCleanup(self.conn.close)
        for oid, match in (("a", "Ada Lovelace"), ("g", "Grace Hopper"),
                           ("p", COMMA), ("n", None)):
            db.upsert_opportunity(self.conn, {
                "id": oid, "source": "grants.gov", "agency": "NSF",
                "title": f"Call {oid}", "url": f"https://example.org/{oid}",
                "deadline": LATER, "synopsis": "x"})
            db.save_assessment(self.conn, oid, {
                "score": 70, "category": "ci_program", "match_name": match,
                "match_kind": "collaboration" if match else None}, "m", "h")
        self.conn.commit()
        self.rows = catalogue.load(self.conn, CONTACTS)

    def ids(self, **kw):
        return sorted(o["id"] for o in catalogue.search(self.conn, self.rows, None, **kw))

    # --- staff -------------------------------------------------------------

    def test_staff_by_address(self):
        self.assertEqual(self.ids(staff=["kooper@illinois.edu"]), ["a", "g"])
        self.assertEqual(self.ids(staff=["jsmith@illinois.edu"]), ["g"])

    def test_staff_is_case_insensitive(self):
        self.assertEqual(self.ids(staff=["Kooper@Illinois.EDU"]), ["a", "g"])

    def test_staff_with_no_address_goes_by_name(self):
        self.assertEqual(self.ids(staff=["jong lee"]), ["p"])

    def test_several_staff_match_any(self):
        self.assertEqual(self.ids(staff=["jsmith@illinois.edu", "jong lee"]), ["g", "p"])

    def test_unknown_staff_is_empty_not_an_error(self):
        self.assertEqual(self.ids(staff=["nobody@illinois.edu"]), [])

    # --- roster contact ----------------------------------------------------

    def test_roster_contact_by_name(self):
        self.assertEqual(self.ids(roster_contact=["grace hopper"]), ["g"])

    def test_roster_contact_with_commas_in_the_name(self):
        self.assertEqual(self.ids(roster_contact=[COMMA]), ["p"])

    def test_both_together_must_both_hold(self):
        self.assertEqual(self.ids(staff=["kooper@illinois.edu"],
                                  roster_contact=["Ada Lovelace"]), ["a"])

    def test_no_constraint_keeps_everything(self):
        self.assertEqual(self.ids(staff=[], roster_contact=None), ["a", "g", "n", "p"])

    # --- facets ------------------------------------------------------------

    def test_facets_count_each_person_and_party(self):
        staff = {"Rob Kooper": ROB, "Jane Smith": JANE,
                 "Idle Person": {"name": "Idle Person", "email": "idle@illinois.edu"}}
        f = catalogue.facets(self.conn, self.rows, staff)
        self.assertEqual(
            [(p["name"], p["value"], p["count"]) for p in f["staff"]],
            [("Idle Person", "idle@illinois.edu", 0),    # on the list, on no call
             ("Jane Smith", "jsmith@illinois.edu", 1),
             ("Jong Lee", "jong lee", 1),               # on a card, not on the list
             ("Rob Kooper", "kooper@illinois.edu", 2)])
        self.assertEqual([(p["name"], p["count"]) for p in f["roster_contacts"]],
                         [("Ada Lovelace", 1), ("Grace Hopper", 1), (COMMA, 1)])

    # --- over HTTP ---------------------------------------------------------

    def test_api_takes_repeated_params(self):
        with mock.patch.object(server, "DB_PATH", self.path), \
             mock.patch.object(server, "_roster", return_value=CONTACTS):
            client = TestClient(server.app)
            r = client.get("/api/opportunities", params=[
                ("roster_contact", COMMA), ("roster_contact", "Ada Lovelace")])
            self.assertEqual(r.status_code, 200, r.text)
            self.assertEqual(sorted(o["id"] for o in r.json()["opportunities"]), ["a", "p"])
            r = client.get("/api/opportunities", params={"staff": "jsmith@illinois.edu"})
            self.assertEqual([o["id"] for o in r.json()["opportunities"]], ["g"])

    def test_a_direct_call_without_them_is_unfiltered(self):
        # The MCP tools call the handler as a function; leaving these out must
        # not hand catalogue.search FastAPI's Query marker.
        with mock.patch.object(server, "DB_PATH", self.path), \
             mock.patch.object(server, "_roster", return_value=CONTACTS):
            page = server.list_opportunities(mock.MagicMock())
        self.assertEqual(page["total"], 4)


if __name__ == "__main__":
    unittest.main()
