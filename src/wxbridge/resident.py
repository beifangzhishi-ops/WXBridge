"""Memory-only SQLite images for the serialized local Reader."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import sqlite3
import struct


PAGE = 4096
FRAME = PAGE + 24


def checksum(data, order, state=(0, 0)):
    """SQLite WAL rolling checksum over pairs of 32-bit words."""
    a, b = state
    for x, y in struct.iter_unpack(order + "II", data):
        a = (a + x + b) & 0xffffffff
        b = (b + y + a) & 0xffffffff
    return a, b


def commits(raw, start):
    """Return only complete commits within the current WAL generation."""
    if len(raw) < 32:
        return 0, 0, {}
    magic, version, size = struct.unpack_from(">III", raw)
    if magic not in (0x377f0682, 0x377f0683) or size != PAGE or version != 3007000:
        raise ValueError("invalid_wal_header")
    order = ">" if magic & 1 else "<"
    if checksum(raw[:24], order) != struct.unpack_from(">II", raw, 24):
        raise ValueError("invalid_wal_checksum")
    offset = max(32, start)
    # The preceding frame stores its checksum in the frame header, before
    # its page payload. The first frame instead follows the file header.
    state = struct.unpack_from(">II", raw, 24 if offset == 32 else offset - FRAME + 16)
    end, count = offset, 0
    changes, pending = {}, {}
    while offset + FRAME <= len(raw):
        header = raw[offset:offset + 24]
        number, pages = struct.unpack_from(">II", header)
        if not number or header[8:16] != raw[16:24]:
            break
        page = raw[offset + 24:offset + FRAME]
        state = checksum(page, order, checksum(header[:8], order, state))
        if state != struct.unpack_from(">II", header, 16):
            break  # SQLite may preallocate or recycle the trailing frames.
        pending[number] = page
        offset += FRAME
        if pages:
            changes.update(pending)
            pending.clear()
            count, end = pages, offset
    return end, count, changes


class Lease:
    """Upstream closes each query's handle. Only the cache closes SQLite."""
    def __init__(self, conn, name):
        self.conn, self.name = conn, name

    def execute(self, *args):
        return self.conn.execute(*args)

    def close(self):
        pass


@dataclass
class Image:
    stamp: tuple
    prefix: bytes
    conn: sqlite3.Connection


def stamp(path):
    stat = path.stat()
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns


def load_main(path, decode):
    data = bytearray()
    with path.open("rb") as source:
        while page := source.read(PAGE):
            if len(page) != PAGE:
                raise ValueError("partial_database_page")
            data.extend(decode(page, len(data) // PAGE + 1))
    return data


class Images:
    def __init__(self):
        self.entries = {}
        self.identity = None

    def clear(self):
        for image in self.entries.values():
            image.conn.close()
        self.entries.clear()
        self.identity = None

    def read(self, path, decode, text_factory):
        old = self.entries.get(path)
        base = stamp(path)
        try:
            wal = Path(str(path) + "-wal").read_bytes()
        except FileNotFoundError:
            wal = b""
        reuse = old and old.stamp == base and wal.startswith(old.prefix)
        start = len(old.prefix) if reuse else 0
        end, pages, changes = commits(wal, start)
        if reuse and not pages:
            if stamp(path) != base:
                raise ValueError("checkpoint_during_read")
            return old.conn

        data = bytearray(old.conn.serialize()) if reuse else load_main(path, decode)
        if pages:
            if pages > len(data) // PAGE + len(changes):
                raise ValueError("invalid_commit_size")
            del data[pages * PAGE:]
            if len(data) < pages * PAGE:
                data.extend(bytes(pages * PAGE - len(data)))
            for number, page in changes.items():
                if number <= pages:
                    data[(number-1)*PAGE:number*PAGE] = decode(page, number)
            data[28:32] = pages.to_bytes(4, "big")
        if stamp(path) != base:
            raise ValueError("checkpoint_during_read")
        if not data.startswith(b"SQLite format 3\x00"):
            raise ValueError("invalid_database")
        # The image already includes committed WAL pages. SQLite's in-memory
        # pager must not try to open an external journal.
        data[18:20] = b"\x01\x01"
        conn = sqlite3.connect(":memory:")
        try:
            conn.deserialize(data)
            conn.execute("PRAGMA temp_store=MEMORY")
            conn.execute("PRAGMA query_only=ON")
            if conn.execute("PRAGMA quick_check(1)").fetchall() != [("ok",)]:
                raise ValueError("invalid_image")
            conn.row_factory = sqlite3.Row
            conn.text_factory = text_factory
        except BaseException:
            conn.close()
            raise
        if old:
            old.conn.close()
        self.entries[path] = Image(base, wal[:end], conn)
        return conn

    def bind(self, db, upstream):
        identity = (db.account_dir, tuple(sorted(db._keys.items())))
        if self.identity != identity:
            self.clear()
            self.identity = identity
        paths = {Path(path) for _, path, _ in db._db_files}
        for removed in self.entries.keys() - paths:
            self.entries.pop(removed).conn.close()
        pinned = {}

        def open_image(rel):
            if rel not in pinned:
                path = Path(db._db_path(rel))
                key = db._keys[rel]
                if len(key) == 48:
                    with path.open("rb") as source:
                        if upstream._verify_enc_key(key[:32], source.read(PAGE)):
                            key = key[:32]
                def decode(page, number):
                    return upstream._decrypt_page(key, page, number)
                for attempt in range(2):
                    try:
                        pinned[rel] = self.read(path, decode, upstream._sqlite_text_factory)
                        break
                    except (OSError, sqlite3.Error, ValueError):
                        stale = self.entries.pop(path, None)
                        if stale:
                            stale.conn.close()
                        if attempt:
                            raise
            return Lease(pinned[rel], rel.replace(chr(92), "__").replace("/", "__"))

        def invalidate():
            pinned.clear()
            self.clear()

        db._open = open_image
        db._shard_label = lambda conn: conn.name
        db._invalidate_cache = invalidate
