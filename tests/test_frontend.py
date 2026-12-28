"""Synthetic tests for the one-EXE routing boundary (no network/WeChat)."""

import io
import json
from contextlib import redirect_stdout
import unittest
from unittest.mock import patch

from wxbridge import frontend
from wxbridge.identity import local_identity
from wxbridge.api import valid_query_args


class FrontendTests(unittest.TestCase):
    def test_no_arguments_are_help_only(self):
        out = io.StringIO()
        with patch.object(frontend, "query_identity") as probe, redirect_stdout(out):
            self.assertEqual(frontend.main([]), 0)
        probe.assert_not_called()
        self.assertIn("chats,messages,files,moments", out.getvalue())

    def run_cli(self, *argv):
        out = io.StringIO()
        with redirect_stdout(out):
            code = frontend.main(list(argv))
        return code, json.loads(out.getvalue())

    @patch.object(frontend, "_config", return_value={})
    def test_both_sources_are_returned_independently(self, config):
        for other in ("one", "two"):
            def identity(node):
                return {"accountId": "one" if node == "6v" else other}
            def read(argv, *, node):
                self.assertEqual(argv, ["sessions", "--limit", "2"])
                return 0, {"sessions": [node], "environment_id": "wrong"}
            with patch.object(frontend, "query_identity", side_effect=identity), patch.object(
                    frontend, "query_remote", side_effect=read) as query:
                code, data = self.run_cli("chats", "--limit", "2")
            self.assertEqual((code, data["status"], query.call_count), (0, "ok", 2))
            for node, env in frontend.ENVIRONMENTS.items():
                result = data["results"][node]
                self.assertEqual((result["sessions"], result["environment_id"]), ([node], env))
                self.assertEqual(result["account_id"], "one" if node == "6v" else other)

    def test_explicit_node_uses_one_matching_cache(self):
        cfg = {"default": "primary", "aliases": {"primary": "one"}}
        with patch.object(frontend, "_config", return_value=cfg), patch.object(
                frontend, "query_identity", return_value={"accountId": "one"}) as probe, patch.object(
                frontend, "query_remote", return_value=(0, {})) as query:
            code, data = self.run_cli("--node", "noha", "chats")
        probe.assert_called_once_with("noha")
        query.assert_called_once_with(["sessions", "--limit", "20"], node="noha")
        self.assertEqual((code, data), (0, {"environment_id": "noha", "account_id": "one"}))

    @patch.object(frontend, "_config", return_value={})
    def test_partial_read_preserves_success_and_error(self, config):
        def identity(node):
            if node == "noha":
                raise frontend.RemoteError("remote_timeout")
            return {"accountId": "one"}
        with patch.object(frontend, "query_identity", side_effect=identity), patch.object(
                frontend, "query_remote", return_value=(0, {"sessions": []})) as query:
            code, data = self.run_cli("chats")
            self.assertEqual((code, data["status"]), (4, "partial"))
            self.assertEqual(data["results"]["6v"]["sessions"], [])
            self.assertEqual(data["results"]["noha"]["error"], "remote_timeout")
            code, data = self.run_cli("--account", "other", "chats")
            self.assertEqual((code, data["status"]), (4, "failed"))
            self.assertEqual(data["results"]["6v"]["error"], "cached_account_not_found")
            query.assert_called_once()

    @patch.object(frontend, "_config", return_value={})
    def test_explicit_failure_never_switches_node(self, config):
        from contextlib import redirect_stderr
        err = io.StringIO()
        with patch.object(frontend, "query_identity", side_effect=frontend.RemoteError("remote_unreachable")) as probe, redirect_stderr(err):
            self.assertEqual(frontend.main(["--node", "6v", "moments"]), 4)
        probe.assert_called_once_with("6v")
        self.assertEqual(json.loads(err.getvalue()), {"error": "remote_unreachable"})

    @patch.object(frontend, "_config", return_value={})
    def test_per_node_query_failure_does_not_discard_peer(self, config):
        def read(argv, *, node):
            return (4, {"error": "local_reader_timeout"}) if node == "6v" else (0, {"moments": []})
        with patch.object(frontend, "query_identity", return_value={"accountId": "one"}), patch.object(
                frontend, "query_remote", side_effect=read):
            code, data = self.run_cli("moments")
        self.assertEqual((code, data["status"]), (4, "partial"))
        self.assertEqual(data["results"]["6v"]["error"], "local_reader_timeout")
        self.assertEqual(data["results"]["noha"]["moments"], [])

    def test_public_operations_forward_existing_api_commands(self):
        ns = frontend.parser().parse_args(["files", "--chat", "wxid_person", "--id", "message__message_3.db:602"])
        with patch.object(frontend, "_query", return_value={"status": "available"}) as query:
            self.assertEqual(frontend._dispatch("noha", ns)["status"], "available")
        query.assert_called_once_with("noha", "media-read", "--chat", "wxid_person",
                                      "--message-id", "message__message_3.db:602")

    def test_unique_partial_nickname_resolves_for_messages(self):
        def api(_node, command, *_args):
            if command == "sessions":
                return {"sessions": []}
            if command == "contacts":
                return {"contacts": [{"username": "wxid_fictional", "nick_name": "狂人朋友"}]}
            raise AssertionError(command)
        with patch.object(frontend, "_query", side_effect=api):
            self.assertEqual(frontend._resolve_chat("noha", "狂人"), "wxid_fictional")

    def test_ambiguous_partial_nicknames_are_not_guessed(self):
        def api(_node, command, *_args):
            return ({"sessions": []} if command == "sessions" else
                    {"contacts": [{"username": "wxid_a", "nick_name": "狂人一"},
                                  {"username": "wxid_b", "nick_name": "狂人二"}]})
        with patch.object(frontend, "_query", side_effect=api):
            with self.assertRaisesRegex(frontend.FrontendError, "ambiguous_chat"):
                frontend._resolve_chat("noha", "狂人")

    def test_group_name_resolves_when_no_contact_matches(self):
        def api(_node, command, *_args):
            return {"sessions": []} if command == "sessions" else (
                {"contacts": []} if command == "contacts" else
                {"groups": [{"username": "fictional@chatroom", "name": "测试交流群"}]})
        with patch.object(frontend, "_query", side_effect=api):
            self.assertEqual(frontend._resolve_chat("noha", "交流群"), "fictional@chatroom")

    def test_api_only_exposes_bounded_read_operations(self):
        self.assertTrue(valid_query_args(["file-list", "--chat", "wxid_person"]))
        self.assertFalse(valid_query_args(["send", "hello"]))

    def test_identity_reads_only_cache(self):
        with patch("wxbridge.identity.unseal_keys", return_value=("wxid_demo_abcd", "hash", {})):
            self.assertEqual(local_identity(), {"accountId": "wxid_demo"})
        with patch("wxbridge.identity.unseal_keys", side_effect=OSError()):
            self.assertEqual(local_identity(), {"accountId": None})


if __name__ == "__main__":
    unittest.main()
