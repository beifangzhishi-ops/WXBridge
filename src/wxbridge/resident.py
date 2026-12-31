"""Local SQLite mirrors for the serialized local Reader."""
from __future__ import annotations

from contextlib import closing, contextmanager, ExitStack
import hashlib
import json
import os
import shutil
import threading
import time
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


def stamp(path):
    stat = path.stat()
    return [stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns]


def digest(data):
    return hashlib.sha256(data).hexdigest()


def readonly(path):
    conn = sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)
    conn.execute("PRAGMA query_only=ON")
    conn.execute("PRAGMA temp_store=MEMORY")
    conn.execute("PRAGMA cache_size=-1024")
    return conn


def mirror_name(rel):
    return rel.replace("\\", "__").replace("/", "__")


class Mirrors:
    """One writer stages a file without blocking reads of the published copy."""
    def __init__(self, root):
        self.root = root
        self.lock = threading.Lock()
        self.ready = threading.Event()
        self.account = None
        self.error = None

    def update(self, path, target, decode):
        meta = target.with_suffix(".json")
        stage = target.with_suffix(".tmp")
        stage.unlink(missing_ok=True)
        base = stamp(path)
        try:
            old = json.loads(meta.read_text("ascii"))
            if old["base"] != base or old["file"] != stamp(target):
                old = None
        except (OSError, ValueError, KeyError, TypeError):
            old = None
        wal_path = Path(str(path) + "-wal")
        try:
            wal = wal_path.read_bytes()
        except FileNotFoundError:
            wal = b""
        start = old["end"] if old else 0
        if old and (len(wal) < start or digest(wal[:start]) != old["prefix"]):
            old, start = None, 0
        end, pages, changes = commits(wal, start)
        if old and not pages:
            return False
        try:
            if old:
                shutil.copyfile(target, stage)
            else:
                with path.open("rb") as source, stage.open("xb") as out:
                    number = 0
                    while page := source.read(PAGE):
                        number += 1
                        if len(page) != PAGE:
                            raise ValueError("partial_database_page")
                        out.write(decode(page, number))
            with stage.open("r+b") as out:
                if pages:
                    if pages > stage.stat().st_size // PAGE + len(changes):
                        raise ValueError("invalid_commit_size")
                    out.truncate(pages * PAGE)
                    for number, page in changes.items():
                        if number <= pages:
                            out.seek((number - 1) * PAGE)
                            out.write(decode(page, number))
                    out.seek(28)
                    out.write(pages.to_bytes(4, "big"))
                out.seek(0)
                if out.read(16) != b"SQLite format 3\x00":
                    raise ValueError("invalid_database")
                out.seek(18)
                out.write(b"\x01\x01")
                out.flush()
                os.fsync(out.fileno())
            with closing(readonly(stage)) as check:
                if check.execute("PRAGMA quick_check(1)").fetchall() != [("ok",)]:
                    raise ValueError("invalid_image")
            if stamp(path) != base:
                raise ValueError("checkpoint_during_read")
            with self.lock:
                stage.replace(target)
            record = dict(base=base, file=stamp(target), end=end, prefix=digest(wal[:end]))
            pending = meta.with_suffix(".pending")
            pending.write_text(json.dumps(record), "ascii")
            pending.replace(meta)
            return True
        finally:
            stage.unlink(missing_ok=True)

    def refresh(self, db, upstream):
        folder = self.root / digest(os.fsencode(db.account_dir))
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        wanted = set(db._message_dbs())
        for rel, filename, _ in db._db_files:
            name = Path(filename).name
            if name in ("session.db", "contact.db", "sns.db", "message_resource.db") or name.startswith("media_"):
                wanted.add(rel)
        for rel in sorted(wanted):
            path = Path(db._db_path(rel))
            key = db._keys[rel]
            if len(key) == 48:
                with path.open("rb") as source:
                    if upstream._verify_enc_key(key[:32], source.read(PAGE)):
                        key = key[:32]
            self.update(path, folder / mirror_name(rel),
                        lambda page, number: upstream._decrypt_page(key, page, number))
        with self.lock:
            self.account = db.account_dir
            self.error = None
            self.ready.set()

    @contextmanager
    def bind(self, db, upstream):
        if not self.ready.wait(75):
            raise ValueError("mirror_initializing")
        with self.lock:
            if self.error or self.account != db.account_dir:
                raise ValueError("mirror_unavailable")
            folder = self.root / digest(os.fsencode(db.account_dir))
            with ExitStack() as handles:
                def open_image(rel):
                    db._db_path(rel)
                    conn = handles.enter_context(closing(readonly(folder / mirror_name(rel))))
                    conn.row_factory = sqlite3.Row
                    conn.text_factory = upstream._sqlite_text_factory
                    return conn

                db._open = open_image
                db._invalidate_cache = lambda: None
                yield


def watch(folder):
    """Native Windows change notifications coalesced with a five-second rescan."""
    if os.name != "nt":
        while True:
            time.sleep(5)
            yield
    import ctypes
    from ctypes import wintypes
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    first = kernel.FindFirstChangeNotificationW
    first.argtypes = [wintypes.LPCWSTR, wintypes.BOOL, wintypes.DWORD]
    first.restype = wintypes.HANDLE
    handle = wintypes.HANDLE(first(str(folder), True, 1 | 2 | 8 | 16))
    try:
        while handle.value != ctypes.c_void_p(-1).value:
            result = kernel.WaitForSingleObject(handle, 5000)
            if result == 0:
                time.sleep(0.4)
                if not kernel.FindNextChangeNotification(handle):
                    return
            elif result != 258:
                return
            yield
    finally:
        if handle.value != ctypes.c_void_p(-1).value:
            kernel.FindCloseChangeNotification(handle)
