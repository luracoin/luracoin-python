"""Offline tests. No kernel changes, service launches or live connections."""

import errno
from pathlib import Path
import socket
import unittest
from unittest.mock import MagicMock, Mock, call, patch

if __package__:
    from . import guard
else:
    import guard


class GuardTest(unittest.TestCase):
    def test_unknown_role_cannot_select_an_arbitrary_script(self):
        with patch.object(guard.sys, "argv", ["guard.py", "../other"]):
            with self.assertRaises(SystemExit):
                guard.main()

    def test_only_fixed_siblings_run_after_the_correct_policy(self):
        for role, port in (("collector", 8000), ("uploader", 443)):
            script = str(
                Path(guard.__file__).resolve().with_name(role + ".py")
            )
            args = ["guard.py", role, "--outbox", "/example"]
            steps = Mock()
            with (
                patch.object(guard.sys, "argv", args),
                patch.object(guard, "install", steps.install),
                patch.object(guard.runpy, "run_path", steps.run),
            ):
                guard.main()
                self.assertEqual(guard.sys.argv, [script, *args[2:]])
                self.assertEqual(
                    steps.mock_calls,
                    [
                        call.install(port),
                        call.run(script, run_name="__main__"),
                    ],
                )

    def test_unsupported_platform_never_runs_the_service(self):
        with (
            patch.object(guard.sys, "argv", ["guard.py", "collector"]),
            patch.object(guard.sys, "platform", "darwin"),
            patch.object(guard.runpy, "run_path") as run,
        ):
            with self.assertRaises(RuntimeError):
                guard.main()
            run.assert_not_called()

    def test_landlock_denies_bind_and_only_allows_the_selected_port(self):
        libc = Mock()
        libc.prctl.return_value = 0
        libc.syscall.side_effect = [4, 42, 0, 0]
        with patch.object(guard.os, "close") as close:
            guard.landlock(libc, 8000)
        libc.prctl.assert_called_once_with(38, 1, 0, 0, 0)
        version, create, add, restrict = libc.syscall.call_args_list
        self.assertEqual(version, call(444, None, 0, 1))
        self.assertEqual(create.args[0], 444)
        self.assertEqual(list(create.args[1]._obj), [0, 3])
        self.assertEqual(create.args[2:], (16, 0))
        self.assertEqual(add.args[:3], (445, 42, 2))
        self.assertEqual(list(add.args[3]._obj), [2, 8000])
        self.assertEqual(restrict, call(446, 42, 0))
        close.assert_called_once_with(42)

    def test_landlock_errors_fail_closed_and_release_any_fd(self):
        for results in ([3], [-1], [4, -1], [4, 42, -1], [4, 42, 0, -1]):
            libc = Mock()
            libc.prctl.return_value = 0
            libc.syscall.side_effect = results
            with patch.object(guard.os, "close") as close:
                with self.assertRaises(RuntimeError):
                    guard.landlock(libc, 443)
                self.assertEqual(close.call_count, int(42 in results))

    def test_seccomp_permits_only_ipv4_tcp_streams_and_honors_flags(self):
        lib = Mock()
        lib.seccomp_init.return_value = 123
        lib.seccomp_syscall_resolve_name.side_effect = lambda name: (
            198 if name == b"socket" else 0
        )
        lib.seccomp_rule_add_array.return_value = 0
        lib.seccomp_load.return_value = 0
        guard.stream_only(lib)
        lib.seccomp_load.assert_called_once_with(123)
        lib.seccomp_release.assert_called_once_with(123)
        filters = [
            item.args[4]._obj
            for item in lib.seccomp_rule_add_array.call_args_list
            if item.args[2] == 198
        ]

        def permits(*args):
            for rule in filters:
                value = args[rule.arg]
                if {
                    1: value != rule.a,
                    4: value == rule.a,
                    6: value > rule.a,
                    7: value & rule.a == rule.b,
                }[rule.op]:
                    return False
            return True

        for kind in range(16):
            self.assertEqual(permits(2, kind | 0x80800, 6), kind == 1)
        self.assertTrue(permits(2, 1, 0))
        self.assertFalse(permits(1, 1, 0))
        self.assertFalse(permits(10, 1, 6))
        self.assertFalse(permits(2, 1, 132))
        lib.seccomp_load.return_value = -1
        with self.assertRaises(RuntimeError):
            guard.stream_only(lib)

    def test_self_check_never_launches_the_service_or_reads_a_response(self):
        for role, port in (("collector", 8000), ("uploader", 443)):
            tcp = MagicMock()
            tcp.__enter__.return_value = tcp
            denied = PermissionError(errno.EACCES, "denied")
            args = ["guard.py", role, "--self-check"]
            with (
                patch.object(guard.sys, "argv", args),
                patch.object(guard, "install") as install,
                patch.object(socket, "socket") as create,
                patch.object(guard.runpy, "run_path") as run,
                patch("builtins.print") as output,
            ):
                create.side_effect = [denied] * 4 + [tcp, tcp]
                tcp.connect_ex.side_effect = [errno.EACCES, errno.EAGAIN]
                guard.main()
                install.assert_called_once_with(port)
                self.assertEqual(
                    tcp.connect_ex.call_args_list,
                    [call(("127.0.0.1", 1)), call(("127.0.0.2", port))],
                )
                tcp.recv.assert_not_called()
                run.assert_not_called()
                output.assert_called_once_with(role + " guard OK")

    def test_self_check_rejects_success_and_an_unfiltered_closed_port(self):
        with patch.object(socket, "socket") as create:
            with self.assertRaises(RuntimeError):
                guard.self_check(443)
            for result in (0, errno.ECONNREFUSED):
                denied = PermissionError(errno.EACCES, "denied")
                tcp = MagicMock()
                tcp.__enter__.return_value = tcp
                tcp.connect_ex.side_effect = [errno.EACCES, result]
                create.side_effect = [denied] * 4 + [tcp, tcp]
                with self.assertRaises(RuntimeError):
                    guard.self_check(443)


if __name__ == "__main__":
    unittest.main()
