"""Version binding and single dispatch of locally installed Colab CLI commands."""
from importlib.metadata import EntryPoint, EntryPoints, PackageNotFoundError
from pathlib import Path
import sys
import tempfile
from threading import Event
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import managed_cli


class NativeLauncherTests(unittest.TestCase):
    def test_matching_entry_failure_does_not_replay_command(self):
        args = ["new", "-s", "test"]
        with (patch("importlib.metadata.distribution") as distribution,
              patch("subprocess.call") as fallback,
              patch.object(sys, "argv", []),
              patch.object(EntryPoint, "load") as load):
            package = distribution.return_value
            package.version = "0.8.0"
            package.entry_points = EntryPoints([EntryPoint("colab", "colab_cli.cli:main", "console_scripts")])
            load.return_value.return_value = 42
            self.assertEqual(managed_cli.run_installed("0.8.0", args), 42)
            self.assertEqual(sys.argv, ["colab", *args])
            load.return_value.assert_called_once_with()
            fallback.assert_not_called()

    def test_missing_or_mismatched_distribution_uses_original_pinned_command(self):
        args = ["--auth", "adc", "--config", "sessions.json", "new", "-s", "test"]
        with (patch("importlib.metadata.distribution") as distribution,
              patch("subprocess.call", return_value=3) as fallback):
            distribution.return_value.version = "0.9.0"
            for missing in (False, True):
                if missing:
                    distribution.side_effect = PackageNotFoundError
                self.assertEqual(managed_cli.run_installed("0.8.0", args), 3)
                self.assertEqual(fallback.call_args.args[0], managed_cli.prefix("0.8.0") + args)
                self.assertEqual(fallback.call_count, 1)
                fallback.reset_mock()

    def test_readonly_observer_keeps_its_timeout_in_the_pinned_environment(self):
        args = ["--config", "sessions.json", "exec", "-s", "test", "--timeout", "44"]
        with (patch("importlib.metadata.distribution", side_effect=PackageNotFoundError),
              patch("subprocess.call", return_value=75) as fallback):
            self.assertEqual(managed_cli.run_installed("0.8.0", args, 54), 75)
            command = fallback.call_args.args[0]
            self.assertIn("google-colab-cli==0.8.0", command)
            self.assertEqual(command[command.index("--pinned-poll"):], ["--pinned-poll", "54", "0.8.0", *args])
            with self.assertRaisesRegex(RuntimeError, "pinned official"):
                managed_cli.run_installed("0.8.0", args, 54, pinned=True)
            self.assertEqual(fallback.call_count, 1)


class ConfiguredWSLExecTests(unittest.TestCase):
    def setUp(self):
        self.profile = {"transport": "wsl", "executable": "/env/bin/colab",
                        "verified_email": "fixture@example.invalid"}
        self.legacy = Mock(MAX_STDIN_BYTES=100)
        self.legacy.colab_accounts.resolve.return_value = self.profile
        self.legacy._credential_present.return_value = True
        self.client = managed_cli.configured(self.legacy, self.profile)

    def test_passes_only_exec_through_the_official_venv_with_same_config_and_wall_limit(self):
        args = ["exec", "-s", "h3-job", "--timeout", "20"]
        self.legacy._validate_argv.return_value = args
        self.legacy.target_path.return_value = "/mnt/c/path with spaces/managed_cli.py"
        prefix = ["wsl.exe", "--distribution", "Ubuntu", "--exec", "/usr/bin/env",
                  "GOOGLE_APPLICATION_CREDENTIALS=/mnt/c/adc.json"]
        suffix = ["/env/bin/colab", "--auth", "adc", "--config", "/home/u/sessions.json", *args]
        env = {"NO_COLOR": "1"}
        self.legacy.build_process.return_value = (prefix + suffix, env)
        self.client.run_colab("owned", args, timeout_seconds=28, stdin="print('ok')")
        self.legacy._run_process.assert_called_once_with(self.profile, args, prefix + [
            "python3", "-I", "-B", "-u", "/mnt/c/path with spaces/managed_cli.py",
            "--wsl-exec", "28",
        ] + suffix, env, 28, "print('ok')", None)
        self.legacy.run_colab.assert_not_called()

        self.client.run_colab("owned", ["new", "-s", "h3-job"], allocation_id="existing-id")
        self.legacy.run_colab.assert_called_once_with("owned", ["new", "-s", "h3-job"],
            timeout_seconds=60, stdin=None, on_output=None, allocation_id="existing-id")

    def test_failed_credentials_do_not_launch_and_explicit_routes_keep_their_transport(self):
        self.legacy._credential_present.return_value = False
        self.legacy.build_process.return_value = ([], {})
        self.assertEqual(self.client.run_colab("owned", ["exec"], stdin="x")["exit_code"], 78)
        self.legacy._run_process.assert_not_called()
        for changes in ({"network_route_spec": "frozen.json"}, {"transport": "native"}, {"executable": "colab"}):
            with self.subTest(changes=changes):
                self.assertIs(managed_cli.configured(self.legacy, {**self.profile, **changes}), self.legacy)

    def test_older_transport_can_still_execute_read_only_commands(self):
        def run_colab(account, argv, timeout_seconds=60, stdin=None, on_output=None):
            return {"stdout": account + " " + " ".join(argv)}

        self.legacy.run_colab = run_colab
        self.assertEqual(self.client.run_colab("owned", ["whoami"]), {"stdout": "owned whoami"})
        without_process_adapter = SimpleNamespace(run_colab=run_colab)
        self.assertIs(managed_cli.configured(without_process_adapter, self.profile), without_process_adapter)

    def test_system_bootstrap_preserves_an_official_cli_launcher_outside_a_venv(self):
        with tempfile.TemporaryDirectory() as folder:
            cli = str(Path(folder) / "bin" / "colab")
            args = ["--config", "sessions.json", "exec", "-s", "test"]
            with patch.object(managed_cli.os, "execv", side_effect=SystemExit(0)) as launch:
                with self.assertRaises(SystemExit):
                    managed_cli.wsl_exec(30, cli, args)
            launch.assert_called_once_with(cli, [cli, *args])

    def test_official_keyword_wait_allows_the_prelude_to_dispatch(self):
        ready = Event()

        class Client:
            connection_ready = ready
            connection_thread = SimpleNamespace(is_alive=lambda: True)
            timeout = 10

            def start_channels(self):
                ready.set()
                assert self.connection_ready.wait(timeout=self.timeout)

            def _run_websocket(self):
                raise AssertionError("fixture connects in start_channels")

        class Runtime:
            _kernel_client = None

            @property
            def kernel_client(self):
                client = Client()
                client.start_channels()
                self._kernel_client = SimpleNamespace(_manager=SimpleNamespace(client=client))
                return self._kernel_client

            def execute_code(self, code):
                return code

            def stop(self):
                raise AssertionError("a connected prelude needs no recovery")

        fake_modules = {"websocket": SimpleNamespace(WebSocketConnectionClosedException=ConnectionError),
                        "colab_cli.runtime": SimpleNamespace(ColabRuntime=Runtime),
                        "jupyter_kernel_client": SimpleNamespace(wsclient=SimpleNamespace(
                            KernelWebSocketClient=Client, Thread=lambda **kwargs: None))}
        with (patch.dict(sys.modules, fake_modules),
              patch("importlib.metadata.version", side_effect=["0.8.0", "0.9.0"])):
            self.assertTrue(managed_cli.install_exec_compat(30))
            self.assertEqual(Runtime().execute_code(managed_cli.EXEC_PRELUDE), managed_cli.EXEC_PRELUDE)
