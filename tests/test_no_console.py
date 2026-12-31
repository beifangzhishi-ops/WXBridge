"""The headless API and Reader must never spawn a visible console."""

from pathlib import Path
import subprocess
import unittest
from unittest.mock import patch

from wxbridge import api, snapshot, upstream_extra
from wxbridge.process import NO_CONSOLE_FLAGS


class NoConsoleTests(unittest.TestCase):
    @unittest.skipUnless(hasattr(subprocess, "CREATE_NO_WINDOW"), "Windows I/O priority")
    def test_reader_resets_only_its_own_io_priority(self):
        from wxbridge.process import normal_reader_io
        import ctypes
        with patch("ctypes.WinDLL") as dll:
            normal_reader_io()
        handle, info_class, value, size = dll.return_value.NtSetInformationProcess.call_args.args
        self.assertEqual(handle.value, ctypes.c_void_p(-1).value)
        self.assertEqual((info_class, value._obj.value, size), (33, 2, 4))

    def assert_hidden_calls(self, run, count, priority=0):
        self.assertEqual(run.call_count, count)
        for call in run.call_args_list:
            self.assertEqual(call.kwargs["creationflags"], NO_CONSOLE_FLAGS | priority)
            self.assertEqual(call.kwargs["stdin"], subprocess.DEVNULL)
            self.assertTrue(call.kwargs["capture_output"])
        if hasattr(subprocess, "CREATE_NO_WINDOW"):
            self.assertNotEqual(NO_CONSOLE_FLAGS, 0)

    def test_api_worker_preserves_json_and_suppresses_console(self):
        worker = api.Worker()
        with patch.object(api.subprocess, "Popen") as launch:
            child = launch.return_value
            child.poll.return_value = None
            child.stdout.readline.return_value = b'[0,{"count":1}]\n'
            for _ in range(2):
                self.assertEqual(worker.request(["sessions"]), (0, {"count": 1}))
            launch.assert_called_once()
            self.assertEqual(launch.call_args.kwargs["creationflags"],
                             NO_CONSOLE_FLAGS | getattr(subprocess, "NORMAL_PRIORITY_CLASS", 0))
            self.assertNotIn("WXBRIDGE_API_TOKEN", launch.call_args.kwargs["env"])
            worker.close()

    def test_snapshot_git_verification_suppresses_console(self):
        def synthetic_git(args, **kwargs):
            output = snapshot.PIN if "HEAD" in args else "fictional-hash"
            return subprocess.CompletedProcess(args, 0, output, "")

        with patch.object(snapshot, "_upstream_dir", return_value=Path("synthetic")):
            with patch.object(Path, "is_file", return_value=True):
                with patch.object(snapshot, "frozen", return_value=False):
                    with patch.object(snapshot.subprocess, "run",
                                      side_effect=synthetic_git) as run:
                        with patch.object(snapshot.importlib.util,
                                          "spec_from_file_location",
                                          return_value=None):
                            with self.assertRaisesRegex(
                                snapshot.SnapshotError, "upstream_db_module_missing"
                            ):
                                snapshot._load_upstream()
        self.assert_hidden_calls(run, 3)

    def test_extra_git_verification_suppresses_console(self):
        def synthetic_git(args, **kwargs):
            output = snapshot.PIN if "HEAD" in args else "fictional-hash"
            return subprocess.CompletedProcess(args, 0, output, "")

        with patch.object(upstream_extra, "_upstream_dir",
                          return_value=Path("synthetic")):
            with patch.object(Path, "is_file", return_value=True):
                with patch.object(upstream_extra, "frozen", return_value=False):
                    with patch.object(upstream_extra.subprocess, "run",
                                      side_effect=synthetic_git) as run:
                        self.assertEqual(upstream_extra._source("media.py"),
                                         Path("synthetic/wechatauto/media.py"))
        self.assert_hidden_calls(run, 3)


if __name__ == "__main__":
    unittest.main()
