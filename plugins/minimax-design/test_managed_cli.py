"""Version binding and single dispatch of locally installed Colab CLI commands."""
from importlib.metadata import EntryPoint, EntryPoints, PackageNotFoundError
import sys
import unittest
from unittest.mock import patch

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
