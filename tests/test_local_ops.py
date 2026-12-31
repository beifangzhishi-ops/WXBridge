"""Internal API subprocess dispatch; no public legacy CLI."""

import io
import json
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch

from wxbridge import local_ops


class LocalOpsTests(unittest.TestCase):
    def test_reader_is_bounded_and_internal(self):
        p = local_ops.parser()
        args = p.parse_args(["messages", "--chat", "wxid_fictional"])
        self.assertEqual(args.limit, 30)
        with self.assertRaises(SystemExit):
            p.parse_args(["send"])
        with self.assertRaises(SystemExit):
            p.parse_args(["messages", "--chat", "fictional", "--limit", "999"])

    def test_local_operation_emits_json(self):
        out = io.StringIO()
        with patch.object(local_ops, "execute", return_value={"sessions": []}):
            with redirect_stdout(out):
                self.assertEqual(local_ops.main(["sessions"]), 0)
        self.assertEqual(json.loads(out.getvalue()), {"sessions": []})

    def run_worker(self, *argv, contacts=(), groups=(), sessions=()):
        with patch.object(local_ops, "open_cached_reader") as opened:
            reader = opened.return_value.__enter__.return_value
            reader.db.wxid = "wxid_test"
            reader.db.search_contact.return_value = list(contacts)
            reader.db.get_groups.return_value = list(groups)
            reader.sessions.return_value = {"sessions": list(sessions)}
            reader.messages.return_value = {"messages": []}
            data = local_ops.execute(local_ops.parser().parse_args(argv))
            opened.assert_called_once_with()
            self.assertEqual(data["account_id"], "wxid_test")
            return reader, data

    def test_lookup_and_read_share_a_single_reader(self):
        contact = {"username": "wxid_a", "nick_name": "Alice Smith"}
        group = {"username": "demo@chatroom", "name": "Alice Group", "members": ["hidden"]}
        _, result = self.run_worker("chats", "--keyword", "Alice", contacts=[contact],
                                    sessions=[{"id": "wxid_a", "name": "Alice Smith"}], groups=[group])
        self.assertEqual(result["count"], 2)
        self.assertNotIn("members", result["chats"][1])
        for contacts, groups, ident in [([contact], [], "wxid_a"), ([], [group], "demo@chatroom")]:
            reader, _ = self.run_worker("messages", "--chat", "Alice", "--keyword", "test",
                                        "--before", "20260101", contacts=contacts, groups=groups)
            reader.messages.assert_called_once_with(chat=ident, keyword="test", offset=0, limit=30, end="20260101")

    def test_ambiguous_names_fail_and_exact_names_win(self):
        matches = [{"username": "one", "name": "Alice"}, {"username": "two", "name": "Alicia"}]
        with self.assertRaisesRegex(local_ops.QueryError, "ambiguous_chat"):
            self.run_worker("messages", "--chat", "Ali", contacts=matches)
        reader, _ = self.run_worker("messages", "--chat", "Alice", contacts=matches)
        self.assertEqual(reader.messages.call_args.kwargs["chat"], "one")

    def test_files_and_moments_use_local_reader(self):
        with patch("wxbridge.extras.locate_file", return_value={"status": "available"}) as locate:
            reader, _ = self.run_worker("files", "--chat", "wxid_demo", "--id", "message__message_3.db:602")
            reader.sessions.assert_not_called()
            locate.assert_called_once_with(reader.db, "wxid_demo", "message__message_3.db:602")
        with patch("wxbridge.extras.load_moment_db") as load:
            moments = load.return_value.return_value
            moments.get_moments.return_value = []
            self.run_worker("moments", "--user", "Ali", contacts=[{"name": "Alice", "username": "one"}])
            self.assertEqual(moments.get_moments.call_args.kwargs["username"], "one")
        with self.assertRaisesRegex(local_ops.QueryError, "incompatible_moments_options"):
            self.run_worker("moments", "--id", "1", "--interactions")

    def test_no_recursive_api_route(self):
        # Internal module has no network routing imports or node/environment flags.
        self.assertNotIn("--node", local_ops.parser().format_help())
        self.assertNotIn("--account", local_ops.parser().format_help())

    def test_batch_uses_one_reader_and_keeps_lookup_errors_in_order(self):
        reader, result = self.run_worker("messages", "--chat", "wxid_a",
                                         "--chat", "missing", "--chat", "wxid_b")
        self.assertEqual(reader.messages.call_count, 2)
        self.assertEqual(result["errors"], 1)
        self.assertEqual([x["query"] for x in result["conversations"]],
                         ["wxid_a", "missing", "wxid_b"])
        self.assertIn("error", result["conversations"][1])
        with self.assertRaisesRegex(local_ops.QueryError, "too_many_chats"):
            self.run_worker("messages", *(["--chat", "wxid_a"] * 11))


if __name__ == "__main__":
    unittest.main()
