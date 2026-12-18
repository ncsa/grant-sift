"""The staff list from the dashboard (#98): config/staff.yaml plus the people
added through the web app, merged into one list that resolves `our_contact`.

Runs in a scratch directory with its own config/ and database, so a real
config/staff.yaml on this machine never enters a test.

Stdlib only:  python -m unittest discover tests
"""

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from fastapi.testclient import TestClient

from grant_sift import db, pipeline, profile, server

STAFF_YAML = """\
- as_written: Jane Smyth
  name: Jane Smith
  email: jsmith@illinois.edu
- as_written: Jane Smith
  name: Jane Smith
  email: jsmith@illinois.edu
"""

ROSTER_YAML = """\
- name: Ada Lovelace
  areas: [computing]
  our_contact: [Rob Kooper]
  projects:
    - title: Analytical Engine
      years: "2025"
"""


class StaffFromDashboard(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        cwd = os.getcwd()
        os.chdir(self.dir.name)
        self.addCleanup(os.chdir, cwd)
        cfg = Path("config")
        cfg.mkdir()
        (cfg / "staff.yaml").write_text(STAFF_YAML)
        (cfg / "roster.yaml").write_text(ROSTER_YAML)
        (cfg / "sources.yaml").write_text("{}\n")

        self.db = str(Path(self.dir.name) / "t.db")
        db.init(self.db)
        org = dict(profile.PROFILE["org"], email_domain="illinois.edu")
        for p in (mock.patch.object(server, "DB_PATH", self.db),
                  mock.patch.dict(profile.PROFILE, {"org": org})):
            p.start()
            self.addCleanup(p.stop)
        server._hits.clear()
        server._reload_config()
        pipeline.use_staff_additions([])
        self.addCleanup(pipeline.use_staff_additions, [])
        self.addCleanup(server._reload_config)
        self.client = TestClient(server.app)

    def add(self, **kw):
        body = {"name": "Rob Kooper", "email": "kooper@illinois.edu"} | kw
        return self.client.post("/api/staff", json=body)

    def listed(self):
        return self.client.get("/api/staff").json()["entries"]

    # --- the list ------------------------------------------------------------

    def test_file_aliases_show_as_one_person(self):
        people = self.listed()
        self.assertEqual([p["name"] for p in people], ["Jane Smith"])
        self.assertEqual(people[0]["origin"], "file")

    def test_added_person_is_listed_without_the_join_key(self):
        r = self.add(title="Research Programmer")
        self.assertEqual(r.status_code, 200, r.text)
        rob = next(p for p in self.listed() if p["name"] == "Rob Kooper")
        self.assertEqual(rob["origin"], "dashboard")
        self.assertEqual(rob["email"], "kooper@illinois.edu")
        self.assertEqual(rob["title"], "Research Programmer")
        self.assertNotIn("as_written", rob)

    # --- what an address must be -------------------------------------------

    def test_outside_address_is_refused(self):
        r = self.add(email="kooper@gmail.com")
        self.assertEqual(r.status_code, 400)
        self.assertIn("illinois.edu", r.json()["detail"])

    def test_subdomain_of_ours_is_accepted(self):
        self.assertEqual(self.add(email="kooper@ncsa.illinois.edu").status_code, 200)

    def test_name_and_valid_email_are_required(self):
        self.assertEqual(self.add(name=" ").status_code, 400)
        self.assertEqual(self.add(email="kooper").status_code, 400)

    def test_email_is_stored_lowercase(self):
        self.add(email="Kooper@Illinois.EDU")
        self.assertIn("kooper@illinois.edu", [p["email"] for p in self.listed()])

    # --- duplicates --------------------------------------------------------

    def test_someone_in_the_file_is_not_added_again(self):
        r = self.add(name="Jane Smith", email="JSmith@illinois.edu")
        self.assertEqual(r.status_code, 409)
        self.assertIn("staff.yaml", r.json()["detail"])

    def test_someone_already_added_is_not_added_again(self):
        self.add()
        self.assertEqual(self.add(name="Robert Kooper").status_code, 409)

    def test_adding_a_retired_person_restores_them(self):
        new_id = self.add().json()["id"]
        self.client.post(f"/api/staff/{new_id}/retire")
        r = self.add()
        self.assertTrue(r.json().get("restored"))
        self.assertEqual(r.json()["id"], new_id)
        self.assertIn("Rob Kooper", [p["name"] for p in self.listed()])

    # --- retire ------------------------------------------------------------

    def test_retire_takes_them_off_the_list(self):
        new_id = self.add().json()["id"]
        self.assertEqual(self.client.post(f"/api/staff/{new_id}/retire").status_code, 200)
        self.assertNotIn("Rob Kooper", [p["name"] for p in self.listed()])

    def test_retire_unknown_is_404(self):
        self.assertEqual(self.client.post("/api/staff/999/retire").status_code, 404)

    # --- the merge ---------------------------------------------------------

    def test_an_added_person_resolves_our_contact_on_the_roster(self):
        # Before: the roster names Rob, but nobody knows his address.
        self.assertIsNone(server._roster()["ada lovelace"]["our_contact"][0]["email"])
        self.add()
        self.assertEqual(server._roster()["ada lovelace"]["our_contact"][0]["email"],
                         "kooper@illinois.edu")

    def test_retiring_them_drops_the_address_again(self):
        new_id = self.add().json()["id"]
        self.client.post(f"/api/staff/{new_id}/retire")
        self.assertIsNone(server._roster()["ada lovelace"]["our_contact"][0]["email"])

    def test_the_file_wins_on_the_same_key(self):
        pipeline.use_staff_additions([{"as_written": "Jane Smith", "name": "Jane Other",
                                       "email": "other@illinois.edu"}])
        self.assertEqual(pipeline.load_staff()["Jane Smith"]["email"], "jsmith@illinois.edu")

    def test_load_config_with_a_connection_brings_in_the_additions(self):
        self.add()
        pipeline.use_staff_additions([])
        conn = db.connect(self.db)
        try:
            _, roster = pipeline.load_config(conn=conn)
        finally:
            conn.close()
        self.assertEqual(roster[0]["our_contact"][0]["email"], "kooper@illinois.edu")

    def test_staff_never_become_roster_parties(self):
        self.add()
        conn = db.connect(self.db)
        try:
            _, roster = pipeline.load_config(conn=conn)
        finally:
            conn.close()
        self.assertEqual([e["name"] for e in roster], ["Ada Lovelace"])

    def test_an_added_name_is_scrubbed_from_the_prompt(self):
        self.add()
        pipeline.use_staff_additions([])
        # As cmd_assess does it: load the config with the connection, then score.
        conn = db.connect(self.db)
        try:
            pipeline.load_config(conn=conn)
        finally:
            conn.close()
        block = pipeline.roster_block([{
            "name": "Grace Hopper", "collaborator": "Grace Hopper", "domain": "compilers",
            "projects": [{"title": "COBOL", "years": "2025"}], "status": "warm",
            "notes": "Rob Kooper knows her well"}])
        self.assertNotIn("Rob Kooper", block)
        self.assertIn("our team", block)


if __name__ == "__main__":
    unittest.main()
