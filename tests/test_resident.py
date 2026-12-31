"""Use SQLite-generated WALs with identity decoding and synthetic data."""
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
import sqlite3
import tempfile
import unittest

from wxbridge.resident import Images, commits, FRAME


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
        self.cache = Images()
        self.addCleanup(self.cache.clear)
        self.calls = []

    def decode(self, page, number):
        self.calls.append(number)
        return page

    def read(self):
        conn = self.cache.read(self.path, self.decode, str)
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
        self.assertIn(1, self.calls)
        with self.assertRaises(sqlite3.OperationalError):
            self.cache.entries[self.path].conn.execute("DELETE FROM demo")

    def test_batch_pins_lease_until_next_request(self):
        rel = "message/message_0.db"
        db = SimpleNamespace(account_dir="fake", _keys={rel: b"x"*32},
                             _db_files=[(rel, str(self.path), 0)], _db_path=lambda _: self.path)
        upstream = SimpleNamespace(_decrypt_page=lambda _, page, n: self.decode(page, n),
                                   _sqlite_text_factory=str)
        self.cache.bind(db, upstream)
        with closing(db._open(rel)) as first:
            self.assertEqual(db._shard_label(first), "message__message_0.db")
        self.writer.execute("INSERT INTO demo VALUES (4)")
        sql = "SELECT COUNT(*) FROM demo"
        self.assertEqual(db._open(rel).execute(sql).fetchone()[0], 0)
        self.cache.bind(db, upstream)
        self.assertEqual(db._open(rel).execute(sql).fetchone()[0], 1)
        db.account_dir = "other"
        self.cache.bind(db, upstream)
        self.assertFalse(self.cache.entries)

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
