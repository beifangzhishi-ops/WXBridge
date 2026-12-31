"""Local SQLite mirrors for the serialized local Reader."""
from __future__ import annotations

from contextlib import closing, contextmanager, ExitStack
import hashlib
import json
import os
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


def signature(page):
    return hashlib.sha256(page).digest()[:16]


def finish(out, count):
    out.seek(18)
    out.write(b"\x01\x01")
    out.seek(28)
    out.write(count.to_bytes(4, "big"))
    out.flush()
    os.fsync(out.fileno())


def validate(path, expected_pages=None):
    with closing(readonly(path)) as check:
        if expected_pages is not None:
            # The WAL checksum covers each committed frame. Keep the writer
            # lock short by checking the resulting size and schema here.
            if (path.stat().st_size != expected_pages * PAGE or
                    check.execute("PRAGMA page_count").fetchone()[0] != expected_pages):
                raise ValueError("invalid_image_size")
            check.execute("SELECT count(*) FROM sqlite_master").fetchone()
            return
        if check.execute("PRAGMA quick_check(1)").fetchall() != [("ok",)]:
            raise ValueError("invalid_image")


def patch_file(path, patch, count):
    with path.open("r+b") as out:
        size = path.stat().st_size
        undo = {0: out.read(PAGE)}
        try:
            for offset, data in patch.items():
                out.seek(offset)
                undo[offset] = out.read(PAGE)
                out.seek(offset)
                out.write(data)
            finish(out, count)
            validate(path, count)
        except BaseException:
            for offset, data in undo.items():
                out.seek(offset)
                out.write(data)
            out.truncate(size)
            raise


class SourceChanged(Exception):
    """A checkpoint changed the base file during a refresh."""


class Lease:
    """The upstream closes each lookup. Share one connection per request."""
    def __init__(self, conn):
        self.execute = conn.execute

    def close(self):
        pass


class Mirrors:
    """One writer publishes validated changes between read requests."""
    def __init__(self, root):
        self.root = root
        self.lock = threading.Lock()
        self.ready = threading.Event()
        self.hashes = {}
        self.account = None
        self.error = None

    def update(self, path, target, decode):
        meta = target.with_suffix(".json")
        stage = target.with_suffix(".tmp")
        stage.unlink(missing_ok=True)
        base = stamp(path)
        try:
            old = json.loads(meta.read_text("ascii"))
            if old["file"] != stamp(target):
                old = None
        except (OSError, ValueError, KeyError, TypeError):
            old = None
        try:
            wal = Path(str(path) + "-wal").read_bytes()
        except FileNotFoundError:
            wal = b""
        start = old["end"] if old else 0
        append = (old and old["base"] == base and len(wal) >= start
                  and digest(wal[:start]) == old["prefix"])
        end, pages, changes = commits(wal, start if append else 0)
        if append and not pages:
            return False

        size = base[2] // PAGE
        if base[2] % PAGE or pages > size + len(changes) + start // FRAME:
            raise ValueError("invalid_database_size")
        count = pages or size
        previous = self.hashes.get(target) if old else None
        # A checkpoint can rewrite only a handful of pages in a large file.
        # Track ciphertext fingerprints in RAM, never SQLite bodies.
        hashes = bytearray(previous[:count*16]) if previous is not None else bytearray()
        if previous is not None or not append:
            hashes.extend(bytes(count*16 - len(hashes)))

        def changed():
            if append:
                for number, page in changes.items():
                    if number <= count:
                        if hashes:
                            hashes[(number-1)*16:number*16] = signature(page)
                        yield number, decode(page, number)
                return
            with path.open("rb") as source:
                for number in range(1, count + 1):
                    page = source.read(PAGE)
                    page = changes.get(number, page)
                    if len(page) != PAGE:
                        raise ValueError("partial_database_page")
                    index = (number - 1) * 16
                    key = signature(page)
                    if previous is None or previous[index:index+16] != key:
                        hashes[index:index+16] = key
                        yield number, decode(page, number)

        # Bound the rollback buffer. Initial builds, shrink and large rewrites
        # use a separate validated file. Normal commits touch only dirty pages.
        patch = {}
        full = not old or old["file"][2] > count * PAGE
        if not full:
            with target.open("rb") as before:
                for number, page in changed():
                    offset = (number - 1) * PAGE
                    before.seek(offset)
                    if before.read(PAGE) != page:
                        patch[offset] = page
                    if len(patch) > 1024:
                        full = True
                        break
        if full:
            previous = None
            start = 0
            if append:
                end, pages, changes = commits(wal, 0)
                append = False
            hashes = bytearray(count * 16)
            try:
                with stage.open("xb") as out:
                    for _, data in changed():
                        out.write(data)
                    finish(out, count)
                validate(stage)
                if stamp(path) != base:
                    raise SourceChanged
                with self.lock:
                    stage.replace(target)
            finally:
                stage.unlink(missing_ok=True)
        elif patch:
            if stamp(path) != base:
                raise SourceChanged
            with self.lock:
                # No reader can observe partial changes. A crash without
                # metadata forces a rebuild on the next process start.
                meta.unlink()
                self.hashes.pop(target, None)
                patch_file(target, patch, count)
        if hashes:
            self.hashes[target] = hashes
        record = dict(base=base, file=stamp(target), end=end, prefix=digest(wal[:end]))
        pending = meta.with_suffix(".pending")
        pending.write_text(json.dumps(record), "ascii")
        pending.replace(meta)
        return True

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
            target = folder / mirror_name(rel)
            for attempt in range(2):
                try:
                    self.update(path, target,
                                lambda page, number: upstream._decrypt_page(key, page, number))
                    break
                except SourceChanged:
                    if attempt and (self.account != db.account_dir or not target.is_file()):
                        raise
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
                opened = {}

                def open_image(rel):
                    if rel in opened:
                        return opened[rel]
                    db._db_path(rel)
                    conn = handles.enter_context(closing(readonly(folder / mirror_name(rel))))
                    conn.row_factory = sqlite3.Row
                    conn.text_factory = upstream._sqlite_text_factory
                    opened[rel] = Lease(conn)
                    return opened[rel]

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
