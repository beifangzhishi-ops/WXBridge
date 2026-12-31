"""Read-only Tailscale HTTP API for a Windows WXBridge Python installation.

The API starts a resident local Reader. Only the public EXE routes
between machines, and upstream's CLI is never invoked.
"""

from __future__ import annotations

import argparse
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import ipaddress
import json
import os
import socket
import subprocess
import sys
import threading

from .remote import API_VERSION
from .runtime import app_root
from .process import NO_CONSOLE_FLAGS


ALLOWED_COMMANDS = frozenset((
    "chats", "messages", "files", "sessions", "search", "self", "contacts", "groups",
    "group-members", "labels", "message-chats", "new-messages",
    "message-storage", "media-status", "media-read",
    "moments", "moment", "moment-interactions", "articles", "file-list",
))
MAX_BODY = 8 * 1024
READER_TIMEOUT_SECONDS = 90
QUEUE_TIMEOUT_SECONDS = 10
_reader_slot = threading.Lock()


def valid_query_args(value: object) -> bool:
    """Only data commands with bounded arguments; never expose UI commands."""
    return (isinstance(value, list) and 1 <= len(value) <= 32
            and all(isinstance(v, str) and 0 < len(v) <= 300 and "\x00" not in v for v in value)
            and value[0] in ALLOWED_COMMANDS)


def run_query(argv: list[str]) -> tuple[int, object]:
    if not _reader_slot.acquire(timeout=QUEUE_TIMEOUT_SECONDS):
        return 4, {"error": "local_reader_busy"}
    try:
        return _worker.request(argv)
    finally:
        _reader_slot.release()


class Worker:
    """Single serialized pipe. Discard the process after any framing failure."""
    def __init__(self):
        self.process = None

    def close(self):
        child, self.process = self.process, None
        if child is not None:
            child.stdin.close()
            if child.poll() is None:
                child.kill()
            child.wait()
            child.stdout.close()

    def start(self):
        env = os.environ.copy()
        env.pop("WXBRIDGE_API_TOKEN", None)
        env["PYTHONPATH"] = str(app_root() / "src")
        python = sys.executable
        if os.name == "nt" and env.get("WXBRIDGE_NODE_ID") == "6v":
            python = str(app_root() / ".vendor/replica-venv/Scripts/pythonw.exe")
        self.process = subprocess.Popen(
            [python, "-B", "-m", "wxbridge.local_ops", "--serve"],
            cwd=str(app_root()), env=env, stdin=subprocess.PIPE,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            creationflags=NO_CONSOLE_FLAGS | getattr(subprocess, "NORMAL_PRIORITY_CLASS", 0),
        )

    def request(self, argv):
        if self.process is None or self.process.poll() is not None:
            self.close()
            try:
                self.start()
            except OSError:
                return 4, {"error": "local_reader_unavailable"}
        child = self.process
        expired = threading.Event()

        def expire():
            expired.set()
            child.stdin.close()
            child.kill()

        timer = threading.Timer(READER_TIMEOUT_SECONDS, expire)
        timer.start()
        try:
            child.stdin.write(json.dumps(argv).encode("ascii") + b"\n")
            child.stdin.flush()
            line = child.stdout.readline(4 * 1024 * 1024 + 1)
        except (ValueError, OSError):
            line = b""
        finally:
            timer.cancel()
            timer.join()
        if expired.is_set():
            self.close()
            return 4, {"error": "local_reader_timeout"}
        if len(line) > 4 * 1024 * 1024:
            self.close()
            return 4, {"error": "remote_response_too_large"}
        try:
            code, data = json.loads(line)
            if code in (0, 4) and isinstance(data, dict):
                return code, data
        except (ValueError, TypeError):
            pass
        self.close()
        return 4, {"error": "local_reader_failed"}


_worker = Worker()


def make_handler(secret: str):
    """Create a handler with no mutable global secret and no access logs."""
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, _format, *_args):
            return

        def reply(self, status: int, data: dict):
            blob = json.dumps(data, ensure_ascii=True,
                              separators=(",", ":")).encode("ascii")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(blob)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(blob)

        def authorized(self):
            supplied = self.headers.get("X-WXBridge-Token", "")
            return bool(supplied) and hmac.compare_digest(supplied, secret)

        def do_GET(self):
            if not self.authorized():
                return self.reply(401, {"error": "unauthorized"})
            if self.path != "/status":
                return self.reply(404, {"error": "not_found"})
            return self.reply(200, {
                "service": "WXBridge", "protocol": API_VERSION,
                "node": os.environ.get("WXBRIDGE_NODE_ID", "unknown"),
                "apiReady": True,
                "readerReady": "not_checked",
            })

        def do_POST(self):
            if not self.authorized():
                return self.reply(401, {"error": "unauthorized"})
            if self.path != "/query":
                return self.reply(404, {"error": "not_found"})
            if self.headers.get("X-WXBridge-Protocol") != str(API_VERSION):
                return self.reply(409, {"error": "protocol_mismatch"})
            try:
                size = int(self.headers.get("Content-Length", "0"))
                if not 0 < size <= MAX_BODY:
                    return self.reply(413, {"error": "invalid_request_size"})
                payload = json.loads(self.rfile.read(size))
                args = payload["args"]
                if not valid_query_args(args):
                    return self.reply(400, {"error": "invalid_query_args"})
            except (ValueError, KeyError, TypeError, UnicodeDecodeError):
                return self.reply(400, {"error": "invalid_request"})
            code, result = run_query(args)
            if code == 0:
                return self.reply(200, {
                    "protocol": API_VERSION, "exitCode": 0, "data": result,
                })
            return self.reply(200, {
                "protocol": API_VERSION, "exitCode": code,
                "error": result.get("error", "remote_query_failed"),
            })
    return Handler


class ExclusiveHTTPServer(ThreadingHTTPServer):
    """Prevent a new API from sharing a port with a stale Windows process.

    Windows SO_REUSEADDR permits competing listeners, unlike Linux semantics.
    Fail startup instead of letting queries silently hit an older API.
    """

    allow_reuse_address = False

    def service_actions(self):
        # Warm the mirrors at API startup and recover an exited worker
        # independently of incoming queries.
        if _reader_slot.acquire(blocking=False):
            try:
                if _worker.process is None or _worker.process.poll() is not None:
                    _worker.close()
                    _worker.start()
            except OSError:
                pass
            finally:
                _reader_slot.release()

    def server_bind(self):
        if os.name == "nt":
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="WXBridge Tailscale-only API")
    parser.add_argument("--bind", required=True, help="Tailscale IPv4 address")
    parser.add_argument("--port", type=int, default=18763)
    args = parser.parse_args(argv)
    address = ipaddress.ip_address(args.bind)
    if (address not in ipaddress.ip_network("100.64.0.0/10")
            or not 1 <= args.port <= 65535):
        parser.error("bind a valid Tailscale IPv4 address and TCP port")
    secret = os.environ.get("WXBRIDGE_API_TOKEN", "")
    if len(secret) < 24:
        parser.error("WXBRIDGE_API_TOKEN must contain at least 24 characters")
    server = ExclusiveHTTPServer((args.bind, args.port), make_handler(secret))
    try:
        print("WXBridge API listening on Tailscale port %d" % args.port,
              flush=True)
        server.serve_forever()
    except KeyboardInterrupt:
        return 0
    finally:
        server.server_close()
        with _reader_slot:
            _worker.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
