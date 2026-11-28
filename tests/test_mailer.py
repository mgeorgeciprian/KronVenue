"""Delivering the outbox over SMTP (kronvenue/mailer.py, scripts/send_mail.py) against a small SMTP server run by the
test: settings, the rewritten sender, a real order e-mail end to end, refusals, retries, a dead server, a bad login,
crash recovery, pruning and the command line. No real mail server is ever contacted."""
import base64
import email
import email.policy
import os
import socketserver
import sys
import threading
import time
import unittest
from email.message import EmailMessage
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from qa_support import ApiCase  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import send_mail  # noqa: E402  (scripts/send_mail.py)

from kronvenue import mailer  # noqa: E402


class _Handler(socketserver.StreamRequestHandler):
    def out(self, line: str) -> None:
        self.wfile.write((line + "\r\n").encode())
        self.wfile.flush()

    def handle(self):
        srv = self.server
        srv.connections += 1
        self.out("220 fake ESMTP")
        mail_from, rcpts = None, []
        while True:
            raw = self.rfile.readline()
            if not raw:
                return
            line = raw.decode("utf-8", "replace").rstrip("\r\n")
            up = line.upper()
            if up.startswith(("EHLO", "HELO")):
                self.wfile.write(b"250-fake\r\n250-AUTH PLAIN\r\n250 8BITMIME\r\n")
                self.wfile.flush()
            elif up.startswith("AUTH PLAIN"):
                token = line.split(" ", 2)[2] if len(line.split(" ")) > 2 else ""
                parts = base64.b64decode(token).split(b"\0")
                ok = parts[1:] == [srv.user.encode(), srv.password.encode()]
                self.out("235 ok" if ok else "535 bad credentials")
            elif up.startswith("MAIL"):
                mail_from = line[line.index("<") + 1:line.index(">")]
                self.out("250 ok")
            elif up.startswith("RCPT"):
                addr = line[line.index("<") + 1:line.index(">")]
                code = 550 if "reject" in addr else 451 if "busy" in addr else 250
                if code == 250:
                    rcpts.append(addr)
                self.out(f"{code} {'ok' if code == 250 else 'no'}")
            elif up == "DATA":
                self.out("354 go on")
                lines = []
                while True:
                    d = self.rfile.readline()
                    if d in (b".\r\n", b".\n", b""):
                        break
                    lines.append(d[1:] if d.startswith(b"..") else d)
                srv.messages.append((mail_from, list(rcpts), b"".join(lines)))
                mail_from, rcpts = None, []            # a transaction ends with the data
                self.out(srv.data_reply)
            elif up == "RSET":
                mail_from, rcpts = None, []
                self.out("250 ok")
            elif up == "NOOP":
                self.out("250 ok")
            elif up == "QUIT":
                self.out("221 bye")
                return
            else:
                self.out("502 not here")


class FakeSMTP(socketserver.ThreadingTCPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self):
        super().__init__(("127.0.0.1", 0), _Handler)
        self.messages, self.connections = [], 0
        self.user, self.password = "smtp-user", "s3cret-pass"
        self.data_reply = "250 queued"
        self.thread = threading.Thread(target=self.serve_forever, daemon=True)
        self.thread.start()

    @property
    def port(self) -> int:
        return self.server_address[1]

    def stop(self):
        self.shutdown()
        self.server_close()


ENV = {"KRONVENUE_SMTP_HOST": "127.0.0.1", "KRONVENUE_SMTP_TLS": "none", "KRONVENUE_SMTP_USER": "smtp-user",
       "KRONVENUE_SMTP_PASSWORD": "s3cret-pass", "KRONVENUE_MAIL_FROM": "bilete@kronvenue.example",
       "KRONVENUE_MAIL_REPLY_TO": "contact@kronvenue.example"}


def draft(to="buyer@example.ro", name="Clubul Ăla Bun", subject="Biletele tale") -> bytes:
    """An e-mail as the app writes it to the outbox."""
    msg = EmailMessage()
    msg["From"] = f"{name} <no-reply@kronvenue.invalid>"
    msg["To"] = to
    msg["Subject"] = subject
    msg["Message-ID"] = "<abc@kronvenue.invalid>"
    msg["X-KronVenue-Outbox"] = "saved-not-sent"
    msg.set_content("Mulțumim! Biletul tău: https://kronvenue.example/t/ord")
    return bytes(msg)


class Settings(unittest.TestCase):
    def test_no_host_means_nothing_is_sent(self):
        self.assertIsNone(mailer.config_from_env({}))
        self.assertIsNone(mailer.config_from_env({"KRONVENUE_SMTP_HOST": "  "}))

    def test_defaults_and_ports(self):
        env = {"KRONVENUE_SMTP_HOST": "smtp.example.com", "KRONVENUE_MAIL_FROM": "bilete@kronvenue.example"}
        cfg = mailer.config_from_env(env)
        self.assertEqual((cfg.port, cfg.tls, cfg.sender, cfg.user), (587, "starttls", "bilete@kronvenue.example", ""))
        self.assertEqual(mailer.config_from_env({**env, "KRONVENUE_SMTP_TLS": "ssl"}).port, 465)
        self.assertEqual(mailer.config_from_env({**env, "KRONVENUE_SMTP_PORT": "2525"}).port, 2525)

    def test_refused_settings(self):
        base = {"KRONVENUE_SMTP_HOST": "smtp.example.com", "KRONVENUE_MAIL_FROM": "bilete@kronvenue.example"}
        bad = [
            {**base, "KRONVENUE_SMTP_TLS": "none"},              # a password in clear text over the internet
            {**base, "KRONVENUE_SMTP_TLS": "maybe"},
            {**base, "KRONVENUE_SMTP_PORT": "smtp"},
            {**base, "KRONVENUE_SMTP_PORT": "70000"},
            {**base, "KRONVENUE_MAIL_FROM": ""},
            {**base, "KRONVENUE_MAIL_FROM": "no-reply@kronvenue.invalid"},
            {**base, "KRONVENUE_MAIL_FROM": "not an address"},
            {**base, "KRONVENUE_SMTP_USER": "only-user"},
            {**base, "KRONVENUE_MAIL_REPLY_TO": "nope"},
        ]
        for env in bad:
            with self.subTest(env=env), self.assertRaises(mailer.ConfigError):
                mailer.config_from_env(env)


class Finalize(unittest.TestCase):
    def test_sender_message_id_reply_to_and_no_marker(self):
        cfg = mailer.config_from_env(ENV)
        msg, to = mailer.finalize(draft(), cfg)
        self.assertEqual(to, ["buyer@example.ro"])
        self.assertEqual(msg["From"].addresses[0].addr_spec, "bilete@kronvenue.example")
        self.assertEqual(msg["From"].addresses[0].display_name, "Clubul Ăla Bun")   # the app's display name stays
        self.assertTrue(str(msg["Message-ID"]).endswith("@kronvenue.example>"))
        self.assertEqual(str(msg["Reply-To"]), "contact@kronvenue.example")
        self.assertIsNone(msg["X-KronVenue-Outbox"])

    def test_unsendable_files(self):
        cfg = mailer.config_from_env(ENV)
        for raw in (b"", b"Subject: no recipient\r\n\r\nbody", draft(to="nobody")):
            with self.subTest(raw=raw[:30]), self.assertRaises(mailer.BadMessage):
                mailer.finalize(raw, cfg)


class Delivery(unittest.TestCase):
    def setUp(self):
        self.smtp = FakeSMTP()
        self.cfg = mailer.config_from_env({**ENV, "KRONVENUE_SMTP_PORT": str(self.smtp.port)})
        self.dir = Path(self.enterContext(__import__("tempfile").TemporaryDirectory(ignore_cleanup_errors=True)))
        self.outbox = self.dir / "outbox"
        self.outbox.mkdir()

    def tearDown(self):
        self.smtp.stop()

    def put(self, name, **kw) -> Path:
        p = self.outbox / name
        p.write_bytes(draft(**kw))
        return p

    def names(self, sub="") -> list[str]:
        d = self.outbox / sub if sub else self.outbox
        return sorted(p.name for p in d.glob("*.eml")) if d.is_dir() else []

    def test_sends_logs_in_and_moves_to_sent(self):
        self.put("order-1.eml")
        self.put("member-code-2.eml", to="member@example.ro")
        res = mailer.deliver_outbox(self.outbox, self.cfg)
        self.assertEqual((res.sent, res.failed, res.retry, res.error), (2, 0, 0, ""))
        self.assertEqual(self.smtp.connections, 1, "one connection for the whole batch")
        self.assertEqual(sorted(r[0] for _, r, _ in self.smtp.messages), ["buyer@example.ro", "member@example.ro"])
        self.assertTrue(all(f == "bilete@kronvenue.example" for f, _, _ in self.smtp.messages))
        sent = email.message_from_bytes(self.smtp.messages[0][2], policy=email.policy.default)
        self.assertNotIn("X-KronVenue-Outbox", sent)
        self.assertEqual((self.names(), self.names("sent")), ([], ["member-code-2.eml", "order-1.eml"]))

    def test_permanent_refusal_goes_to_failed_and_the_rest_is_sent(self):
        self.put("a.eml", to="reject@example.ro")
        self.put("b.eml")
        res = mailer.deliver_outbox(self.outbox, self.cfg)
        self.assertEqual((res.sent, res.failed), (1, 1))
        self.assertEqual((self.names("failed"), self.names("sent")), (["a.eml"], ["b.eml"]))

    def test_temporary_refusal_is_retried_later_then_given_up(self):
        self.put("busy.eml", to="busy@example.ro")
        clock = [1000.0]
        state = {}
        res = mailer.deliver_outbox(self.outbox, self.cfg, state=state, now=lambda: clock[0])
        self.assertEqual((res.retry, self.names()), (1, ["busy.eml"]))
        self.assertEqual(state["busy.eml"][0], 1)
        res = mailer.deliver_outbox(self.outbox, self.cfg, state=state, now=lambda: clock[0] + 5)
        self.assertEqual((res.sent, res.retry), (0, 0), "not due yet: no new try")
        for _ in range(mailer.MAX_ATTEMPTS):
            clock[0] += mailer.BACKOFF_MAX + 1
            mailer.deliver_outbox(self.outbox, self.cfg, state=state, now=lambda: clock[0])
        self.assertEqual((self.names(), self.names("failed")), ([], ["busy.eml"]))
        self.assertNotIn("busy.eml", state)

    def test_a_dead_server_loses_nothing(self):
        self.put("order-9.eml")
        self.smtp.stop()
        res = mailer.deliver_outbox(self.outbox, self.cfg)
        self.assertEqual((res.sent, res.failed), (0, 0))
        self.assertTrue(res.error)
        self.assertEqual((self.names(), self.names("sending")), (["order-9.eml"], []))
        self.smtp = FakeSMTP()                         # tearDown stops this one

    def test_a_bad_login_stops_the_run_and_loses_nothing(self):
        self.put("order-3.eml")
        cfg = mailer.config_from_env({**ENV, "KRONVENUE_SMTP_PORT": str(self.smtp.port),
                                      "KRONVENUE_SMTP_PASSWORD": "wrong"})
        res = mailer.deliver_outbox(self.outbox, cfg)
        self.assertIn("SMTPAuthenticationError", res.error)
        self.assertNotIn("wrong", res.error)
        self.assertEqual((self.names(), self.smtp.messages), (["order-3.eml"], []))

    def test_rejected_data_is_permanent(self):
        self.smtp.data_reply = "554 spam"
        self.put("order-4.eml")
        res = mailer.deliver_outbox(self.outbox, self.cfg)
        self.assertEqual((res.failed, self.names("failed")), (1, ["order-4.eml"]))

    def test_unreadable_file_goes_to_failed(self):
        (self.outbox / "broken.eml").write_bytes(b"Subject: no recipient\r\n\r\nbody")
        self.assertEqual(mailer.deliver_outbox(self.outbox, self.cfg).failed, 1)
        self.assertEqual(self.names("failed"), ["broken.eml"])

    def test_a_crashed_claim_goes_back_to_the_queue(self):
        sending = self.outbox / "sending"
        sending.mkdir()
        old = sending / "order-5.eml"
        old.write_bytes(draft())
        t = time.time() - mailer.STALE_CLAIM - 5
        os.utime(old, (t, t))
        fresh = sending / "order-6.eml"
        fresh.write_bytes(draft())                     # another sender may be sending it right now
        res = mailer.deliver_outbox(self.outbox, self.cfg)
        self.assertEqual(res.sent, 1)
        self.assertEqual((self.names("sent"), self.names("sending")), (["order-5.eml"], ["order-6.eml"]))

    def test_prune_keeps_recent_files(self):
        for sub, name, age in (("sent", "old.eml", 40), ("sent", "new.eml", 2), ("failed", "oldf.eml", 31)):
            d = self.outbox / sub
            d.mkdir(exist_ok=True)
            p = d / name
            p.write_bytes(b"x")
            t = time.time() - age * 86400
            os.utime(p, (t, t))
        self.assertEqual(mailer.prune(self.outbox), 2)
        self.assertEqual((self.names("sent"), self.names("failed")), (["new.eml"], []))

    def test_command_line(self):
        self.put("order-7.eml")
        env = {**ENV, "KRONVENUE_SMTP_PORT": str(self.smtp.port), "KRONVENUE_OUTBOX": str(self.outbox)}
        with mock.patch("sys.stdout"), mock.patch("sys.stderr"):
            self.assertEqual(send_mail.main(["--check"], env=env), 0)
            self.assertEqual(send_mail.main([], env=env), 0)
            self.assertEqual(send_mail.main([], env={}), 0)                        # not configured: nothing to do
            self.assertEqual(send_mail.main([], env={**env, "KRONVENUE_SMTP_TLS": "nope"}), 2)
            self.assertEqual(send_mail.main(["--check"], env={**env, "KRONVENUE_SMTP_PASSWORD": "x"}), 1)
        self.assertEqual(self.names("sent"), ["order-7.eml"])

    def test_watch_sends_what_arrives(self):
        env = {**ENV, "KRONVENUE_SMTP_PORT": str(self.smtp.port), "KRONVENUE_OUTBOX": str(self.outbox)}
        calls = []

        class Stop(Exception):
            pass

        def fake_sleep(seconds):
            calls.append(seconds)
            if len(calls) == 1:
                self.put("arrived-later.eml")
                return
            raise Stop

        with mock.patch("sys.stdout"), mock.patch("signal.signal"), self.assertRaises(Stop):
            send_mail.main(["--watch", "--interval", "0.01"], env=env, sleep=fake_sleep)
        self.assertEqual(self.names("sent"), ["arrived-later.eml"])


class FromTheApp(ApiCase):
    """A real order e-mail written by the app, delivered, and never written again."""

    def test_order_email_is_sent_once(self):
        smtp = FakeSMTP()
        self.addCleanup(smtp.stop)
        cfg = mailer.config_from_env({**ENV, "KRONVENUE_SMTP_PORT": str(smtp.port)})
        key = self.venue()
        ev = self.event(key, price=0)
        r = self.checkout(ev, qty=2, email="fan@example.ro")
        self.assertEqual((r.status, r.json()["status"]), (200, "paid"), r.text)   # a free order is paid at once
        oid = r.json()["order_id"]
        outbox = Path(self.outbox)
        self.assertEqual([p.name for p in outbox.glob("*.eml")], [f"order-{oid}.eml"])
        res = mailer.deliver_outbox(outbox, cfg)
        self.assertEqual(res.sent, 1)
        frm, rcpts, data = smtp.messages[0]
        self.assertEqual((frm, rcpts), ("bilete@kronvenue.example", ["fan@example.ro"]))
        self.assertIn(oid, data.decode("utf-8", "replace"))
        self.app.save_email(oid)                       # a replayed webhook or a second call
        self.assertEqual(list(outbox.glob("*.eml")), [], "an e-mail already sent is not written again")
        self.assertTrue((outbox / "sent" / f"order-{oid}.eml").exists())


if __name__ == "__main__":
    unittest.main()
