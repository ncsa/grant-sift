"""Digest emails must not show subscribers each other's addresses (#92).

Stdlib only:  python -m unittest discover tests
"""

import argparse
import os
import smtplib
import tempfile
import unittest
from email import message_from_bytes, policy
from unittest import mock

import run
from grant_sift import db

SUBSCRIBERS = ["alice@example.test", "bob@example.test", "carol@example.test"]


class CapturingSMTP(smtplib.SMTP):
    """The real smtplib.send_message, with the network replaced.

    send_message works out the envelope and flattens the message (dropping
    Bcc) before calling sendmail, so what lands here is exactly what a relay
    would receive.
    """

    sent = []

    def __init__(self, *args, **kwargs):
        super().__init__()  # no host: does not connect

    def ehlo_or_helo_if_needed(self):
        pass  # no server to greet

    def sendmail(self, from_addr, to_addrs, msg, mail_options=(), rcpt_options=()):
        CapturingSMTP.sent.append((from_addr, list(to_addrs), msg))
        return {}


class DigestSend(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        path = os.path.join(self.dir.name, "t.db")
        db.init(path)
        self.conn = db.connect(path)
        for email in SUBSCRIBERS:
            db.set_subscriptions(self.conn, email, ["closing-soon"])
        CapturingSMTP.sent = []

    def tearDown(self):
        self.conn.close()
        self.dir.cleanup()

    def send(self):
        args = argparse.Namespace(feed="closing-soon", since=7, send=True)
        with mock.patch.object(run.smtplib, "SMTP", CapturingSMTP), \
             mock.patch.object(run.pipeline, "load_config", return_value=({}, [])), \
             mock.patch.object(run.pipeline, "build_digest", return_value=[{"id": "x"}]), \
             mock.patch.object(run.pipeline, "render_digest", return_value="1 call closing soon"), \
             mock.patch.object(run.pipeline, "mark_sent"), \
             mock.patch("builtins.print"):
            run.cmd_digest(self.conn, args)
        self.assertEqual(len(CapturingSMTP.sent), 1, "one message per digest")
        return CapturingSMTP.sent[0]

    def test_envelope_is_exactly_the_subscribers(self):
        # Not the sender: SMTP_FROM may have no mailbox, and a copy sent to it
        # bounces every night.
        _, to_addrs, _ = self.send()
        self.assertEqual(sorted(to_addrs), SUBSCRIBERS)

    def test_no_subscriber_address_in_any_header(self):
        _, _, raw = self.send()
        sent = message_from_bytes(raw if isinstance(raw, bytes) else raw.encode(), policy=policy.default)
        self.assertIsNone(sent["Bcc"], "Bcc must be stripped before sending")
        headers = "\n".join(f"{k}: {v}" for k, v in sent.items())
        for email in SUBSCRIBERS:
            self.assertNotIn(email, headers)
        self.assertEqual(sent["To"], run.SMTP_FROM)

    def test_body_is_the_digest(self):
        _, _, raw = self.send()
        sent = message_from_bytes(raw if isinstance(raw, bytes) else raw.encode(), policy=policy.default)
        self.assertIn("1 call closing soon", sent.get_content())


if __name__ == "__main__":
    unittest.main()
