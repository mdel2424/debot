import errno
import os
from pathlib import Path
import signal
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, call, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
import start


class LauncherTest(unittest.TestCase):
    def test_windows_uses_npm_cmd_and_venv_python_exe(self):
        with patch.object(start, "WINDOWS", True), patch.object(start.shutil, "which", side_effect=["node", "npm.cmd"]) as which, \
                patch.object(start.subprocess, "check_output", return_value="v24.13.1\n"):
            self.assertEqual(start.node_tools(), ("node", "npm.cmd", "v24.13.1"))
        self.assertEqual(which.call_args_list, [call("node"), call("npm.cmd")])

        with TemporaryDirectory() as directory:
            venv = Path(directory) / ".venv"
            python = venv / "Scripts" / "python.exe"
            python.parent.mkdir(parents=True)
            python.touch()
            with patch.object(start, "VENV", venv), patch.object(start, "WINDOWS", True), \
                    patch.object(start, "VITE", python), patch.object(start, "current", return_value=True), \
                    patch.object(start, "check", return_value=True) as check:
                self.assertEqual(start.setup("npm.cmd", "v24.13.1", False), python)
            self.assertTrue(all(args[0][0] == str(python) for args, _ in check.call_args_list))
            self.assertTrue(all(kwargs["quiet"] for _, kwargs in check.call_args_list))

    def test_port_collision_selects_ephemeral_port(self):
        probe = Mock()
        probe.bind.side_effect = [OSError(errno.EADDRINUSE, "busy"), None]
        probe.getsockname.return_value = ("127.0.0.1", 56123)
        with patch.object(start, "WINDOWS", False), \
                patch.object(start.socket, "socket") as make_socket:
            make_socket.return_value.__enter__.return_value = probe
            self.assertEqual(start.free_port("127.0.0.1", 8000), 56123)
        self.assertEqual(probe.bind.call_args_list, [call(("127.0.0.1", 8000)), call(("127.0.0.1", 0))])

    def test_vite_proxy_and_readiness_use_selected_ports(self):
        backend, frontend = Mock(), Mock()
        with patch.dict(os.environ, {
            "DEBOT_BACKEND_HOST": "127.0.0.1", "DEBOT_FRONTEND_HOST": "127.0.0.1",
        }), patch.object(start, "free_port", side_effect=[56123, 56234]), \
                patch.object(start, "launch", side_effect=[backend, frontend]) as launch, \
                patch.object(start, "wait_for") as wait_for, \
                patch.object(start, "require_running", side_effect=KeyboardInterrupt), \
                patch.object(start, "stop") as stop:
            with self.assertRaises(KeyboardInterrupt):
                start.serve("python", "node", no_open=True)
        self.assertEqual(launch.call_args_list[1].kwargs["env"]["DEBOT_BACKEND_URL"], "http://127.0.0.1:56123")
        self.assertEqual([invocation.args[0] for invocation in wait_for.call_args_list], [
            "http://127.0.0.1:56123/api/search/retailers",
            "http://127.0.0.1:56234",
            "http://127.0.0.1:56234/api/search/retailers",
        ])
        stop.assert_called_once_with([("Backend", backend), ("Frontend", frontend)])

    def test_windows_timeout_stops_process_tree(self):
        process = Mock(pid=42)
        process.poll.return_value = None
        process.wait.side_effect = [subprocess.TimeoutExpired("vite", 3), 0]
        with patch.object(start, "WINDOWS", True), patch.object(signal, "CTRL_BREAK_EVENT", 1, create=True), \
                patch.object(start.subprocess, "run") as run:
            start.stop([("Frontend", process)])
        process.send_signal.assert_called_once_with(1)
        self.assertEqual(run.call_args.args[0], ["taskkill", "/PID", "42", "/T", "/F"])
