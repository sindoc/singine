"""Tests for `singine wp` that need no Docker: argument handling and plugin checks."""

import tempfile
import unittest
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from singine import wp
from singine.command import main


class WpCommandTest(unittest.TestCase):
    def _run(self, *args):
        stdout = StringIO()
        with patch("sys.stdout", stdout):
            code = main(list(args))
        return code, stdout.getvalue()

    def test_cli_passes_arguments_through_and_drops_leading_separator(self):
        with patch("singine.wp._wp_cli") as wp_cli:
            wp_cli.return_value.returncode = 0
            code, _ = self._run("wp", "cli", "--", "--info")
        self.assertEqual(code, 0)
        self.assertEqual(wp_cli.call_args.args[1], ["--info"])

    def test_cli_keeps_options_after_the_command(self):
        with patch("singine.wp._wp_cli") as wp_cli:
            wp_cli.return_value.returncode = 0
            self._run("wp", "cli", "post", "list", "--post_type=page", "--format=csv")
        self.assertEqual(wp_cli.call_args.args[1], ["post", "list", "--post_type=page", "--format=csv"])

    def test_cli_returns_wp_cli_exit_status(self):
        with patch("singine.wp._wp_cli") as wp_cli:
            wp_cli.return_value.returncode = 1
            code, _ = self._run("wp", "cli", "dociito", "consent")
        self.assertEqual(code, 1)

    def test_cli_without_arguments_is_a_usage_error(self):
        code, out = self._run("wp", "cli")
        self.assertEqual(code, 2)
        self.assertIn("usage", out)

    def test_plugin_header_is_found_in_a_top_level_php_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "helpers.php").write_text("<?php // no header\n")
            (root / "my-plugin.php").write_text("<?php\n/**\n * Plugin Name: My Plugin\n */\n")
            self.assertEqual(wp._plugin_header(root), root / "my-plugin.php")

    def test_plugin_without_header_is_refused_before_touching_docker(self):
        with tempfile.TemporaryDirectory() as tmp, patch("singine.wp._run") as run:
            (Path(tmp) / "index.php").write_text("<?php\n")
            code, out = self._run("wp", "plugin", tmp)
        self.assertEqual(code, 1)
        self.assertIn("Plugin Name", out)
        run.assert_not_called()

    def test_theme_needs_a_style_css_with_a_theme_name(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.assertIsNone(wp._theme_header(root))
            (root / "style.css").write_text("/*\nTheme Name: Client\nTemplate: twentytwentyfive\n*/\n")
            self.assertEqual(wp._theme_header(root), root / "style.css")

    def test_theme_without_header_is_refused_before_touching_docker(self):
        with tempfile.TemporaryDirectory() as tmp, patch("singine.wp._run") as run:
            (Path(tmp) / "style.css").write_text("body {}\n")
            code, out = self._run("wp", "theme", tmp)
        self.assertEqual(code, 1)
        self.assertIn("Theme Name", out)
        run.assert_not_called()


if __name__ == "__main__":
    unittest.main()
