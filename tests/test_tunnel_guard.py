import unittest
from unittest.mock import patch, call

from tools import tunnel_guard as guard


class GuardTests(unittest.TestCase):
    def run_checks(self, results, parent_ids, name="sshd"):
        with patch.object(guard, "check", side_effect=results), \
                patch.object(guard.time, "sleep"), \
                patch.object(guard.os, "getppid", side_effect=parent_ids), \
                patch.object(guard.os, "getuid", return_value=101, create=True), \
                patch.dict(guard.os.environ, SSH_CONNECTION="test"), \
                patch.object(guard, "Path") as path, \
                patch.object(guard.os, "kill") as kill:
            proc = path.return_value.__truediv__.return_value
            proc.stat.return_value.st_uid = 101
            proc.__truediv__.return_value.read_text.return_value = name
            guard.monitor(28766, 123)
            return kill.call_args_list

    def test_release_after_three_timeouts(self):
        self.assertEqual(self.run_checks([False] * 3, [123] * 4),
                         [call(123, guard.signal.SIGTERM)])

    def test_success_clears_timeout_count(self):
        self.assertFalse(self.run_checks([False, False, True, False], [123] * 4 + [1]))

    def test_never_signal_other_process(self):
        self.assertFalse(self.run_checks([False] * 3, [123] * 3 + [1]))
        self.assertFalse(self.run_checks([False] * 3, [123] * 4, "bash"))
