"""Use SQLite-generated WALs with identity decoding and synthetic data."""
from contextlib import closing
from unittest.mock import patch
from pathlib import Path
from types import SimpleNamespace
import sqlite3
import tempfile
import unittest

from wxbridge.resident import Mirrors, commits, FRAME, readonly


class ResidentTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "synthetic.db"
        self.writer = sqlite3.connect(self.path, isolation_level=None)
        self.addCleanup(self.writer.close)
        self.writer.execute("PRAGMA page_size=4096")
        self.writer.execute("CREATE TABLE demo (n INTEGER)")
        self.writer.execute("PRAGMA journal_mode=WAL")
        self.writer.execute("PRAGMA wal_autocheckpoint=0")
        self.cache = Mirrors(Path(tmp.name) / "cache")
        self.target = Path(tmp.name) / "copy.db"
        self.calls = []

    def decode(self, page, number):
        self.calls.append(number)
        return page

    def read(self):
        self.cache.update(self.path, self.target, self.decode)
        with closing(readonly(self.target)) as conn:
            return [row[0] for row in conn.execute("SELECT n FROM demo ORDER BY n")]

    def test_cold_warm_append_reset(self):
        self.assertEqual(self.read(), [])
        self.calls.clear()
        self.writer.execute("INSERT INTO demo VALUES (1)")
        self.assertEqual(self.read(), [1])
        self.assertEqual(self.calls, [2])
        self.calls.clear()
        self.assertEqual(self.read(), [1])
        self.assertEqual(self.calls, [])
        self.writer.execute("INSERT INTO demo VALUES (2)")
        self.assertEqual(self.read(), [1, 2])
        self.assertEqual(self.calls, [2])
        self.writer.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        self.writer.execute("INSERT INTO demo VALUES (3)")
        self.assertEqual(self.read(), [1, 2, 3])
        self.assertIn(2, self.calls)
        with closing(readonly(self.target)) as conn, self.assertRaises(sqlite3.OperationalError):
            conn.execute("DELETE FROM demo")

    def test_batch_pins_lease_until_next_request(self):
        rel = "message/message_0.db"
        db = SimpleNamespace(account_dir="fake", _keys={rel: b"x"*32},
                             _db_files=[(rel, str(self.path), 0)], _db_path=lambda _: self.path)
        upstream = SimpleNamespace(_decrypt_page=lambda _, page, n: self.decode(page, n),
                                   _sqlite_text_factory=str)
        db._message_dbs = lambda: [rel]
        self.cache.refresh(db, upstream)
        sql = "SELECT COUNT(*) FROM demo"
        with self.cache.bind(db, upstream):
            with closing(db._open(rel)) as first:
                self.assertTrue(first.execute("PRAGMA database_list").fetchone()[2].endswith("message__message_0.db"))
            self.assertIs(db._open(rel), first)
            self.writer.execute("INSERT INTO demo VALUES (4)")
            self.assertEqual(db._open(rel).execute(sql).fetchone()[0], 0)
            self.assertFalse(self.cache.lock.acquire(blocking=False))
        self.cache.refresh(db, upstream)
        with self.cache.bind(db, upstream):
            self.assertEqual(db._open(rel).execute(sql).fetchone()[0], 1)
        db.account_dir = "other"
        with self.assertRaises(ValueError), self.cache.bind(db, upstream):
            pass

    def test_delta_preserves_file_and_rolls_back_failed_validation(self):
        self.assertEqual(self.read(), [])
        identity = self.target.stat().st_ino
        self.writer.execute("INSERT INTO demo VALUES (11)")
        self.assertEqual(self.read(), [11])
        self.assertEqual(identity, self.target.stat().st_ino)
        self.writer.execute("INSERT INTO demo VALUES (12)")
        with patch("wxbridge.resident.validate", side_effect=ValueError("bad")):
            with self.assertRaises(ValueError):
                self.read()
        with closing(readonly(self.target)) as conn:
            self.assertEqual(conn.execute("SELECT n FROM demo").fetchall(), [(11,)])
        self.assertFalse(self.target.with_suffix(".json").exists())
        self.assertEqual(self.read(), [11, 12])

    def test_restart_reuse_and_failed_publish(self):
        self.writer.execute("INSERT INTO demo VALUES (1)")
        self.assertEqual(self.read(), [1])
        self.cache = Mirrors(self.cache.root)
        self.calls.clear()
        self.assertEqual(self.read(), [1])
        self.assertEqual(self.calls, [])
        self.writer.execute("INSERT INTO demo VALUES (2)")
        with self.assertRaises(RuntimeError):
            self.cache.update(self.path, self.target, lambda *_: self.fail_decode())
        with closing(readonly(self.target)) as conn:
            self.assertEqual(conn.execute("SELECT n FROM demo").fetchall(), [(1,)])
        self.assertFalse(self.target.with_suffix(".tmp").exists())
        self.assertEqual(self.read(), [1, 2])

    def fail_decode(self):
        raise RuntimeError("synthetic")

    def test_truncated_corrupt_and_uncommitted_frames(self):
        self.writer.execute("INSERT INTO demo VALUES (7)")
        self.writer.execute("INSERT INTO demo VALUES (8)")
        raw = Path(str(self.path) + "-wal").read_bytes()
        end = 32 + FRAME
        self.assertEqual(commits(raw[:-5], 0)[0], end)
        damaged = bytearray(raw)
        damaged[-1] ^= 1
        self.assertEqual(commits(damaged, 0)[0], end)
        self.writer.execute("INSERT INTO demo VALUES (zeroblob(16000))")
        raw = Path(str(self.path) + "-wal").read_bytes()
        self.assertEqual(commits(raw[:-FRAME], 0)[0], end + FRAME)
