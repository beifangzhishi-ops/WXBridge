"""Synthetic protocol tests; no sockets, chat data, or real key cache."""

import io
import socket
import json
from pathlib import Path
import subprocess
from wxbridge import api
import unittest
from urllib import error as urlerror
from unittest.mock import patch

from wxbridge.api import (API_VERSION, READER_TIMEOUT_SECONDS,
                          ExclusiveHTTPServer, make_handler, run_query, valid_query_args)
from wxbridge.frontend import main
from wxbridge.remote import (QUERY_TIMEOUT_SECONDS, RemoteError, query_remote)


class TestRemoteApi(unittest.TestCase):
    @unittest.skipUnless(__import__("os").name == "nt", "Windows socket binding semantics")
    def test_api_listener_does_not_share_port_with_other_servers(self):
        with ExclusiveHTTPServer(("127.0.0.1", 0), make_handler("fictional-test-token")) as server:
            port = server.server_address[1]
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                with self.assertRaises(OSError):
                    sock.bind(("127.0.0.1", port))

    def test_background_worker_starts_without_a_query(self):
        with patch.object(api, "_worker") as worker:
            worker.process = None
            ExclusiveHTTPServer.service_actions(None)
            worker.start.assert_called_once()
            worker.request.assert_not_called()

    def test_only_read_commands(self):
        for name in ("chats", "messages", "files", "moments"):
            self.assertTrue(valid_query_args([name, "--limit", "2"]))
        self.assertTrue(valid_query_args(["media-read", "--chat", "fiction"]))
        for args in ([], ["send", "hello"], ["forward"],
                     ["preflight"], ["sessions", ""], "sessions",
                     ["sessions", "a" * 301], ["sessions"] * 33):
            with self.subTest(args=args):
                self.assertFalse(valid_query_args(args))

    def test_client_rejects_unconfigured_and_public_endpoint(self):
        with self.assertRaisesRegex(RemoteError, "remote_api_not_configured"):
            query_remote(["sessions"], url="http://100.96.30.32:18763",
                         token="")
        with self.assertRaisesRegex(RemoteError, "remote_endpoint_not_tailscale"):
            query_remote(["sessions"], url="http://example.com:18763",
                         token="synthetic-test-token")
        with self.assertRaisesRegex(RemoteError, "unknown_remote_node"):
            query_remote(["sessions"], node="untrusted", url="http://100.96.30.32:18763",
                         token="synthetic-test-token")

    def test_uses_wire_protocol_without_proxy(self):
        payload = json.dumps({
            "protocol": API_VERSION, "exitCode": 0,
            "data": {"sessions": [{"id": "invented"}]},
        }).encode()

        class Response:
            def __enter__(self):
                return self

            def __exit__(self, *_):
                return False

            def read(self, _limit):
                return payload

        class Opener:
            def open(self, req, timeout):
                self.request = req
                self.timeout = timeout
                return Response()

        opener = Opener()
        with patch("wxbridge.remote.request.build_opener", return_value=opener) as mock:
            code, result = query_remote(
                ["sessions", "--limit", "1"],
                url="http://100.96.30.32:18763",
                token="synthetic-test-token",
            )
        self.assertEqual(code, 0)
        self.assertEqual(result["sessions"][0]["id"], "invented")
        self.assertEqual(opener.timeout, QUERY_TIMEOUT_SECONDS)
        self.assertGreater(QUERY_TIMEOUT_SECONDS, READER_TIMEOUT_SECONDS)
        self.assertEqual(json.loads(opener.request.data)["args"],
                         ["sessions", "--limit", "1"])
        self.assertTrue(mock.called)

    def test_second_node_uses_identical_transport(self):
        with patch("wxbridge.remote.request.build_opener") as opener:
            class FakeResponse:
                def __enter__(self):
                    return self

                def __exit__(self, *_):
                    pass

                def read(self, _):
                    return json.dumps({"protocol": API_VERSION, "exitCode": 0, "data": {"node": "6v"}}).encode()
            opener.return_value.open.return_value = FakeResponse()
            code, result = query_remote(
                ["self"], node="6v",
                url="http://100.76.74.124:18763", token="synthetic-test-token")
        self.assertEqual((code, result["node"]), (0, "6v"))

    def test_protocol_mismatch_has_a_specific_error(self):
        with patch("wxbridge.remote.request.build_opener") as opener:
            opener.return_value.open.side_effect = urlerror.HTTPError(
                "http://100.76.74.124:18763/query", 409, "conflict", {}, None)
            with self.assertRaisesRegex(RemoteError, "remote_protocol_mismatch"):
                query_remote(["chats"], node="6v", url="http://100.76.74.124:18763", token="test")

    def test_timeout_is_distinct_from_connection_failure(self):
        cases = (
            (TimeoutError("timed out"), "remote_timeout"),
            (urlerror.URLError(socket.timeout("timed out")), "remote_timeout"),
            (urlerror.URLError(ConnectionRefusedError("refused")), "remote_unreachable"),
            (urlerror.URLError(PermissionError("denied")), "remote_access_denied"),
            (ConnectionResetError("reset"), "remote_unreachable"),
        )
        with patch("wxbridge.remote._private_config",
                   return_value=("http://100.76.74.124:18763", "synthetic-test-token")):
            with patch("wxbridge.remote.request.build_opener") as opener:
                for exc, expected in cases:
                    with self.subTest(error=type(exc).__name__):
                        opener.return_value.open.side_effect = exc
                        with self.assertRaisesRegex(RemoteError, "^" + expected + "$"):
                            query_remote(["chats"], node="6v")
                        self.assertEqual(opener.return_value.open.call_count, 1)
                        opener.reset_mock()

    def test_local_reader_deadline_is_not_a_connection_failure(self):
        worker = api.Worker()
        with patch.object(api, "_worker", worker), patch.object(api, "READER_TIMEOUT_SECONDS", 0.2):
            import sys
            worker.process = subprocess.Popen(
                [sys.executable, "-c", "import time; time.sleep(10)"],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, creationflags=api.NO_CONSOLE_FLAGS)
            child = worker.process
            self.assertEqual(run_query(["chats"]), (4, {"error": "local_reader_timeout"}))
            self.assertIsNotNone(child.poll())
            self.assertIsNone(worker.process)
        self.assertFalse(api._reader_slot.locked())

    def test_contention_does_not_start_another_worker(self):
        self.assertLess(api.QUEUE_TIMEOUT_SECONDS + READER_TIMEOUT_SECONDS, QUERY_TIMEOUT_SECONDS)
        with api._reader_slot, patch.object(api, "QUEUE_TIMEOUT_SECONDS", 0), patch.object(api._worker, "request") as worker:
            self.assertEqual(run_query(["chats"]), (4, {"error": "local_reader_busy"}))
            worker.assert_not_called()

    def test_local_reader_start_failure_is_separate(self):
        with patch("wxbridge.api.subprocess.Popen", side_effect=OSError("synthetic")):
            code, result = run_query(["sessions"])
        self.assertEqual((code, result), (4, {"error": "local_reader_unavailable"}))

    def test_new_public_cli_never_opens_local_db(self):
        with patch("wxbridge.frontend.query_remote", side_effect=RemoteError("remote_unreachable")):
            with patch("wxbridge.cached.open_cached_reader") as reader:
                with patch("sys.stderr", new_callable=io.StringIO):
                    code = main(["--node", "6v", "chats"])
        self.assertEqual(code, 4)
        reader.assert_not_called()


if __name__ == "__main__":
    unittest.main()
