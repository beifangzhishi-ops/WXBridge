"""One complete command per selected API, using synthetic responses only."""

from contextlib import redirect_stderr, redirect_stdout
import io
import json
import unittest
from unittest.mock import call, patch

from wxbridge import frontend


class FrontendTests(unittest.TestCase):
    def test_batch_partial_and_idna_preload(self):
        response = {"conversations": [{"count": 0}, {"error": "ambiguous_chat"}], "errors": 1}
        command = ["messages", "--chat", "one", "--chat", "two"]
        with patch.object(frontend.codecs, "lookup") as codec:
            def read(argv, *, node):
                codec.assert_any_call("idna")
                self.assertEqual(argv, command)
                return 0, response
            with patch.object(frontend, "query_remote", side_effect=read):
                code, result = self.run_cli(*command)
                self.assertEqual((code, result["status"]), (4, "partial"))
                self.assertEqual(self.run_cli("--node", "6v", *command)[0], 4)

    def run_cli(self, *argv):
        out = io.StringIO()
        with redirect_stdout(out), redirect_stderr(out):
            code = frontend.main(list(argv))
        return code, json.loads(out.getvalue())

    def test_help_and_invalid_options_do_not_query(self):
        out = io.StringIO()
        with patch.object(frontend, "query_remote") as remote, redirect_stdout(out), redirect_stderr(out):
            self.assertEqual(frontend.main([]), 0)
            self.assertIn("chats,messages,files,moments", out.getvalue())
            with self.assertRaises(SystemExit):
                frontend.main(["--account", "demo", "chats"])
        remote.assert_not_called()

    def test_one_complete_query_per_machine(self):
        commands = [
            ["chats", "--keyword", "Alice"],
            ["messages", "--chat", "Alice", "--keyword", "test", "--offset", "2"],
            ["files", "--chat", "Alice", "--id", "message__message_3.db:602"],
            ["moments", "--user", "Alice"],
        ]
        def read(argv, *, node):
            return 0, {"account_id": node, "environment_id": "wrong"}
        for command in commands:
            with self.subTest(command=command), patch.object(frontend, "query_remote", side_effect=read) as remote:
                code, data = self.run_cli(*command)
                self.assertEqual((code, data["status"], remote.call_count), (0, "ok", 2))
                remote.assert_has_calls([call(command, node=n) for n in frontend.ENVIRONMENTS], any_order=True)
                for node, env in frontend.ENVIRONMENTS.items():
                    self.assertEqual(data["results"][node], {"account_id": node, "environment_id": env})

    def test_explicit_node_does_not_probe_or_fail_over(self):
        for node in frontend.ENVIRONMENTS:
            with patch.object(frontend, "query_remote", return_value=(0, {"account_id": "one"})) as remote:
                code, data = self.run_cli("--node", node, "chats")
                remote.assert_called_once_with(["chats"], node=node)
                self.assertEqual((code, data), (0, {"account_id": "one", "environment_id": frontend.ENVIRONMENTS[node]}))
            with patch.object(frontend, "query_remote", side_effect=frontend.RemoteError("remote_timeout")) as remote:
                self.assertEqual(self.run_cli("--node", node, "chats"), (4, {"error": "remote_timeout"}))
                remote.assert_called_once_with(["chats"], node=node)

    def test_partial_and_failed_results_are_separate(self):
        def read(argv, *, node):
            if node == "noha":
                raise frontend.RemoteError("remote_unreachable")
            return response
        with patch.object(frontend, "query_remote", side_effect=read):
            response = (0, {"sessions": []})
            code, data = self.run_cli("chats")
            self.assertEqual((code, data["status"]), (4, "partial"))
            self.assertEqual(data["results"]["6v"]["sessions"], [])
            self.assertEqual(data["results"]["noha"]["error"], "remote_unreachable")
            response = (4, {"error": "local_reader_timeout"})
            code, data = self.run_cli("chats")
            self.assertEqual((code, data["status"]), (4, "failed"))
            self.assertEqual(data["results"]["6v"]["error"], "local_reader_timeout")


if __name__ == "__main__":
    unittest.main()
