"""The server kit (deploy/, scripts/backup.py, docs/DEPLOY.md): the backup script for real, the health probe, and the
consistency of the files that only run on the Linux server (every timer has its task, every task its script, no access
log, one gunicorn process, Unix line endings, bash syntax when a bash is available)."""
import gzip
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from qa_support import ApiCase  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
DEPLOY = ROOT / "deploy"
SYSTEMD = DEPLOY / "systemd"
sys.path.insert(0, str(ROOT / "scripts"))
import backup  # noqa: E402  (scripts/backup.py)

from kronvenue.engine import Engine  # noqa: E402


class Backup(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.dir = Path(self._tmp.name)
        self.db = self.dir / "live.sqlite"
        self.out = self.dir / "backups"

    def tearDown(self):
        self._tmp.cleanup()

    def restore(self, gz: Path) -> sqlite3.Connection:
        plain = self.dir / f"restored-{time.time_ns()}.sqlite"
        with gzip.open(gz, "rb") as fin, open(plain, "wb") as fout:
            shutil.copyfileobj(fin, fout)
        return sqlite3.connect(plain)

    def test_copy_of_a_live_engine_database_restores_with_its_data(self):
        eng = Engine(str(self.db), b"backup-test-master-secret")
        v = eng.create_venue("owner@example.com")
        try:
            path = backup.backup(self.db, self.out, now=1_800_000_000)
        finally:
            eng.close()
        self.assertEqual(path.name, "kronvenue-20270115-080000.sqlite.gz")
        conn = self.restore(path)
        try:
            self.assertEqual(conn.execute("PRAGMA integrity_check").fetchone()[0], "ok")
            ids = [r[0] for r in conn.execute("SELECT id FROM venues")]
            self.assertEqual(ids, [v["venue_id"]])
        finally:
            conn.close()
        self.assertEqual([p.name for p in self.out.iterdir()], [path.name], "no temporary file is left behind")

    def test_an_open_write_transaction_is_not_copied_and_does_not_block(self):
        conn = sqlite3.connect(self.db, isolation_level=None)
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("CREATE TABLE t (x INTEGER)")
        conn.execute("INSERT INTO t VALUES (1)")
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("INSERT INTO t VALUES (2)")          # not committed while the backup runs
        try:
            path = backup.backup(self.db, self.out)
        finally:
            conn.execute("ROLLBACK")
            conn.close()
        copy = self.restore(path)
        try:
            self.assertEqual([r[0] for r in copy.execute("SELECT x FROM t")], [1])
        finally:
            copy.close()

    def test_prune_deletes_only_old_files_it_wrote(self):
        self.out.mkdir()
        now = time.time()
        old = self.out / "kronvenue-20260101-033000.sqlite.gz"
        new = self.out / "kronvenue-20261127-033000.sqlite.gz"
        other = self.out / "notes.txt"
        for p in (old, new, other):
            p.write_bytes(b"x")
        os.utime(old, (now - 20 * 86400, now - 20 * 86400))
        os.utime(other, (now - 400 * 86400, now - 400 * 86400))
        gone = backup.prune(self.out, 14, now=now)
        self.assertEqual(gone, [old])
        self.assertTrue(new.exists() and other.exists())

    def test_command_line(self):
        sqlite3.connect(self.db).close()
        with mock.patch("sys.stdout"), mock.patch("sys.stderr"):
            self.assertEqual(backup.main(["--db", str(self.db), "--out", str(self.out)]), 0)
            self.assertEqual(backup.main(["--db", str(self.dir / "missing.sqlite"), "--out", str(self.out)]), 1)
            self.assertEqual(backup.main(["--db", str(self.db), "--out", str(self.out), "--keep-days", "0"]), 2)
        self.assertEqual(len([p for p in self.out.iterdir() if backup.NAME.match(p.name)]), 1)


class Health(ApiCase):
    def test_healthz_checks_the_database(self):
        r = self.req("GET", "/healthz")
        self.assertEqual((r.status, r.json()), (200, {"ok": True}))
        with mock.patch.object(self.engine, "ping", side_effect=sqlite3.OperationalError("disk I/O error")):
            r = self.req("GET", "/healthz")
        self.assertEqual((r.status, r.json()), (503, {"ok": False}))
        self.assertNotIn("disk", r.text, "no detail is given out")


def read(p: Path) -> str:
    return p.read_text(encoding="utf-8")


class KitFiles(unittest.TestCase):
    def tasks(self) -> set[str]:
        return set(re.findall(r"^\s{2}([a-z-]+)\)", read(DEPLOY / "run-task"), re.M))

    def timers(self) -> dict[str, str]:
        """Timer file -> the kronvenue-task@ instance it starts (the backup timer has its own unit)."""
        out = {}
        for p in sorted(SYSTEMD.glob("*.timer")):
            if p.name == "kronvenue-backup.timer":
                continue
            m = re.search(r"^Unit=kronvenue-task@([a-z-]+)\.service$", read(p), re.M)
            self.assertTrue(m, f"{p.name} names no kronvenue-task@ unit")
            out[p.name] = m.group(1)
        return out

    def test_every_timer_has_a_task_and_every_task_a_timer(self):
        timers = self.timers()
        self.assertEqual(set(timers.values()), self.tasks())
        for name, task in timers.items():
            self.assertEqual(name, f"kronvenue-{task}.timer")

    def test_backup_runs_as_root_out_of_the_web_process_reach(self):
        self.assertIn("Unit=kronvenue-backup.service", read(SYSTEMD / "kronvenue-backup.timer"))
        unit = read(SYSTEMD / "kronvenue-backup.service")
        self.assertIn("User=root", unit)
        self.assertIn("ExecStart=/bin/bash /srv/kronvenue/deploy/backup.sh", unit)
        self.assertIn("/var/backups/kronvenue", unit)
        self.assertNotIn("/var/backups", read(SYSTEMD / "kronvenue-task@.service"))
        self.assertNotIn("backup", self.tasks())
        setup = read(DEPLOY / "setup.sh")
        self.assertIn("install -d -o root -g root -m 0700 /var/backups/kronvenue", setup)
        self.assertNotRegex(read(ROOT / "docs" / "DEPLOY.md"), r"chown kronvenue[^\n]*backup_key")
        update = read(DEPLOY / "update.sh")
        self.assertIn("systemctl start kronvenue-backup.service", update)
        self.assertIn("update stopped", update)            # a failed backup stops the update with a message

    def test_rerunning_setup_keeps_the_mode_the_caddyfile_and_waits_for_apt(self):
        setup = read(DEPLOY / "setup.sh")
        self.assertIn('MODE=""', setup)
        self.assertRegex(setup, r'if \[ -n "\$APP_ENV" \]; then\s+sed -i -e "s\|\^KRONVENUE_ENV=')
        mark = read(DEPLOY / "Caddyfile.template").splitlines()[0]
        self.assertEqual(mark, "# managed by KronVenue deploy/setup.sh")
        self.assertIn(f'MARK="{mark}"', setup)
        self.assertIn("DPkg::Lock::Timeout=300", setup)
        self.assertLess(setup.index("health ||"), setup.index("enable --now kronvenue-backup.timer"),
                        "timers start after the app has created its database")
        update = read(DEPLOY / "update.sh")
        self.assertNotIn("checkout $BEFORE", update)       # a detached HEAD would break the next git pull
        self.assertIn("reset --hard $BEFORE", update)

    def test_every_task_runs_an_existing_script(self):
        text = read(DEPLOY / "run-task")
        for script in re.findall(r"(scripts/[a-z_]+\.py)", text):
            self.assertTrue((ROOT / script).is_file(), script)
        for sh in re.findall(r"/srv/kronvenue/(deploy/[a-z.-]+)", text):
            self.assertTrue((ROOT / sh).is_file(), sh)

    def test_setup_and_update_enable_the_safe_timers_only(self):
        # retention is safe too: it only reports until KRONVENUE_RETENTION=on (kronvenue/privacy.py)
        default = {"kronvenue-backup.timer", "kronvenue-webhooks.timer", "kronvenue-notify.timer", "kronvenue-retention.timer"}
        for name in ("setup.sh", "update.sh"):
            lines = re.findall(r"enable (?:--now )?([^\n]+)", read(DEPLOY / name))
            enabled = {t for line in lines for t in re.findall(r"(kronvenue-[a-z-]+\.timer)", line)}
            self.assertEqual(enabled, default, name)
        guide = read(ROOT / "docs" / "DEPLOY.md")
        for name in [*self.timers(), "kronvenue-backup.timer", "kronvenue-backup.service"]:
            self.assertIn(name, guide, f"{name} is not explained in docs/DEPLOY.md")

    def test_one_gunicorn_process_on_localhost_behind_caddy(self):
        unit = read(SYSTEMD / "kronvenue.service")
        self.assertIn("--bind 127.0.0.1:8000", unit)
        self.assertIn("--workers 1", unit)        # rate limits and caches live in memory
        self.assertIn("EnvironmentFile=/etc/kronvenue/env", unit)
        self.assertIn("ReadWritePaths=/var/lib/kronvenue", unit)
        caddy = read(DEPLOY / "Caddyfile.template")
        self.assertIn("reverse_proxy 127.0.0.1:8000", caddy)
        live = "\n".join(line for line in caddy.splitlines() if not line.lstrip().startswith("#"))
        self.assertNotRegex(live, r"(?m)^\s*log\b", "no access log: invite tokens travel in query strings")
        self.assertNotRegex(live, r"(?m)^\s*basicauth\b", "the pilot password stays optional")

    def test_mail_sender_service(self):
        unit = read(SYSTEMD / "kronvenue-mail.service")
        self.assertIn("User=kronvenue", unit)
        self.assertIn("ExecStart=/usr/bin/python3 scripts/send_mail.py --watch", unit)
        self.assertTrue((ROOT / "scripts" / "send_mail.py").is_file())
        self.assertIn("Restart=on-failure", unit)
        self.assertIn("RestartPreventExitStatus=2", unit)   # wrong settings: no restart loop
        self.assertIn("ReadWritePaths=/var/lib/kronvenue", unit)
        for name in ("setup.sh", "update.sh"):
            self.assertIn("systemctl restart kronvenue-mail.service", read(DEPLOY / name), name)
        env = read(DEPLOY / "env.template")
        for key in ("KRONVENUE_SMTP_HOST=", "KRONVENUE_SMTP_PORT=587", "KRONVENUE_SMTP_TLS=starttls",
                    "KRONVENUE_SMTP_USER=", "KRONVENUE_SMTP_PASSWORD=", "KRONVENUE_MAIL_FROM="):
            self.assertIn(key, env)
        self.assertIn("kronvenue-mail", read(ROOT / "docs" / "DEPLOY.md"))

    def test_env_template_holds_placeholders_not_secrets(self):
        env = read(DEPLOY / "env.template")
        self.assertIn("TICKET_MASTER_SECRET=__SECRET__", env)
        for key in ("KRONVENUE_ENV=__ENV__", "KRONVENUE_BASE_URL=https://__DOMAIN__", "KRONVENUE_DB=/var/lib/kronvenue/",
                    "KRONVENUE_MEDIA_DIR=", "KRONVENUE_OUTBOX=", "KRONVENUE_TRUST_PROXY=1", "KRONVENUE_BACKUP_TARGET="):
            self.assertIn(key, env)
        for line in env.splitlines():                  # systemd EnvironmentFile: KEY=value, no quotes, no spaces
            if line and not line.startswith("#"):
                self.assertRegex(line, r"^[A-Z0-9_]+=[^\s\"']*$", line)

    def test_the_secret_is_never_printed(self):
        for name in ("setup.sh", "update.sh", "backup.sh", "kv", "run-task"):
            text = read(DEPLOY / name)
            self.assertNotRegex(text, r"echo[^\n]*\$SECRET", name)
            self.assertNotRegex(text, r"echo[^\n]*TICKET_MASTER_SECRET=", name)

    def test_unix_line_endings(self):
        files = [p for p in DEPLOY.rglob("*") if p.is_file()]
        self.assertGreater(len(files), 10)
        for p in files:
            self.assertNotIn(b"\r\n", p.read_bytes(), f"{p.relative_to(ROOT)} has Windows line endings")
        self.assertIn("deploy/** text eol=lf", read(ROOT / ".gitattributes"))

    def test_bash_syntax(self):
        candidates = [Path(r"C:\Program Files\Git\bin\bash.exe")] if os.name == "nt" else [Path(shutil.which("bash") or "")]
        bash = next((p for p in candidates if p.name and p.is_file()), None)
        if bash is None:
            self.skipTest("no bash here")
        for name in ("setup.sh", "update.sh", "backup.sh", "kv", "run-task"):
            r = subprocess.run([str(bash), "-n", str(DEPLOY / name)], capture_output=True, text=True, timeout=30)
            self.assertEqual(r.returncode, 0, f"{name}: {r.stderr}")


if __name__ == "__main__":
    unittest.main()
