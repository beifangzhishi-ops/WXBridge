"""Synthetic protocol tests; no sockets, chat data, or real key cache."""

import io
import socket
import json
import unittest
from urllib import error as urlerror
from unittest.mock import patch

from wxbridge.api import (API_VERSION, READER_TIMEOUT_SECONDS,
                          ExclusiveHTTPServer, make_handler, run_query, valid_query_args)
from wxbridge.frontend import main
from wxbridge.remote import (QUERY_TIMEOUT_SECONDS, RemoteError, query_identity, query_remote)


class TestRemoteApi(unittest.TestCase):
    @unittest.skipUnless(__import__("os").name == "nt", "Windows socket binding semantics")
    def test_api_listener_does_not_share_port_with_other_servers(self):
        with ExclusiveHTTPServer(("127.0.0.1", 0), make_handler("fictional-test-token")) as server:
            port = server.server_address[1]
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                with self.assertRaises(OSError):
                    sock.bind(("127.0.0.1", port))

    def test_only_read_commands(self):
        self.assertTrue(valid_query_args(["sessions", "--limit", "2"]))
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

    def test_identity_contract(self):
        payload = {"protocol": API_VERSION, "accountId": "demo"}
        with patch("wxbridge.remote._private_config", return_value=("http://100.76.74.124:18763", "demo")), patch(
                "wxbridge.remote.request.build_opener") as opener:
            response = opener.return_value.open.return_value.__enter__.return_value
            response.read.return_value = json.dumps(payload).encode()
            self.assertEqual(query_identity("6v"), payload)
            for changes, error in [({"protocol": 1}, "remote_protocol_mismatch"),
                                   ({"accountId": ""}, "remote_invalid_response"),
                                   ({"accountId": 1}, "remote_invalid_response")]:
                response.read.return_value = json.dumps({**payload, **changes}).encode()
                with self.assertRaisesRegex(RemoteError, error):
                    query_identity("6v")

    def test_timeout_is_distinct_from_connection_failure_for_both_endpoints(self):
        cases = (
            (TimeoutError("timed out"), "remote_timeout"),
            (urlerror.URLError(socket.timeout("timed out")), "remote_timeout"),
            (urlerror.URLError(ConnectionRefusedError("refused")), "remote_unreachable"),
            (ConnectionResetError("reset"), "remote_unreachable"),
        )
        with patch("wxbridge.remote._private_config",
                   return_value=("http://100.76.74.124:18763", "synthetic-test-token")):
            with patch("wxbridge.remote.request.build_opener") as opener:
                for exc, expected in cases:
                    for operation in ("query", "identity"):
                        with self.subTest(error=type(exc).__name__, operation=operation):
                            opener.return_value.open.side_effect = exc
                            call = (lambda: query_remote(["sessions"], node="6v")
                                    if operation == "query" else query_identity("6v"))
                            with self.assertRaisesRegex(RemoteError, "^" + expected + "$"):
                                call()

    def test_local_reader_deadline_is_not_a_connection_failure(self):
        import subprocess
        with patch("wxbridge.api.subprocess.run",
                   side_effect=subprocess.TimeoutExpired("fictional-worker", 90)):
            code, result = run_query(["messages", "--chat", "fictional", "--limit", "5"])
        self.assertEqual((code, result), (4, {"error": "local_reader_timeout"}))

    def test_local_reader_start_failure_is_separate(self):
        with patch("wxbridge.api.subprocess.run", side_effect=OSError("synthetic")):
            code, result = run_query(["sessions"])
        self.assertEqual((code, result), (4, {"error": "local_reader_unavailable"}))

    def test_new_public_cli_never_opens_local_db(self):
        with patch("wxbridge.frontend.query_identity", side_effect=RemoteError("remote_unreachable")):
            with patch("wxbridge.cached.open_cached_reader") as reader:
                with patch("sys.stderr", new_callable=io.StringIO):
                    code = main(["--node", "6v", "chats"])
        self.assertEqual(code, 4)
        reader.assert_not_called()


if __name__ == "__main__":
    unittest.main()
