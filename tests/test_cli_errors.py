"""Unit tests for CLI exception boundary tightening and `--debug` flag."""

from __future__ import annotations

import io
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

SRC = Path(__file__).resolve().parents[1] / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from jlc_fabgate import EXIT_ERROR, cli


class CliErrorBoundaryTest(unittest.TestCase):
    def test_invalid_order_json_reports_input_error(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            bad_order = Path(td) / "bad_order.json"
            bad_order.write_text("{invalid json", encoding="utf-8")
            buf = io.StringIO()
            with redirect_stderr(buf):
                rc = cli.main(["fab-gates", "fixtures/fixture1_small_2layer", "--order", str(bad_order)])
        self.assertEqual(rc, EXIT_ERROR)
        err = buf.getvalue()
        self.assertIn("输入错误", err)
        self.assertNotIn("内部错误", err)

    def test_value_error_reports_input_error(self) -> None:
        buf = io.StringIO()
        with mock.patch.object(cli, "_cmd_inspect", side_effect=ValueError("bad value")):
            with redirect_stderr(buf):
                rc = cli.main(["inspect", "fixtures/fixture1_small_2layer"])
        self.assertEqual(rc, EXIT_ERROR)
        err = buf.getvalue()
        self.assertIn("输入错误", err)
        self.assertIn("bad value", err)
        self.assertNotIn("内部错误", err)

    def test_internal_type_error_without_debug_is_not_masked_as_input_error(self) -> None:
        buf = io.StringIO()
        with mock.patch.object(cli, "_cmd_inspect", side_effect=TypeError("unexpected none")):
            with redirect_stderr(buf):
                rc = cli.main(["inspect", "fixtures/fixture1_small_2layer"])
        self.assertEqual(rc, EXIT_ERROR)
        err = buf.getvalue()
        self.assertIn("内部错误", err)
        self.assertIn("TypeError", err)
        self.assertIn("--debug", err)
        self.assertNotIn("输入错误", err)
        self.assertNotIn("Traceback", err)

    def test_internal_type_error_with_debug_prints_traceback(self) -> None:
        for argv in (
            ["--debug", "inspect", "fixtures/fixture1_small_2layer"],
            ["inspect", "fixtures/fixture1_small_2layer", "--debug"],
        ):
            with self.subTest(argv=argv):
                buf = io.StringIO()
                with mock.patch.object(cli, "_cmd_inspect", side_effect=TypeError("boom")):
                    with redirect_stderr(buf):
                        rc = cli.main(argv)
                self.assertEqual(rc, EXIT_ERROR)
                err = buf.getvalue()
                self.assertIn("Traceback", err)
                self.assertIn("TypeError", err)
                self.assertIn("boom", err)
                self.assertNotIn("输入错误", err)

    def test_debug_flag_position_parsed_without_clobber(self) -> None:
        parser = cli.build_parser()
        args_default = parser.parse_args(["inspect", "proj"])
        self.assertFalse(args_default.debug)
        args_before = parser.parse_args(["--debug", "inspect", "proj"])
        self.assertTrue(args_before.debug)
        args_after = parser.parse_args(["inspect", "proj", "--debug"])
        self.assertTrue(args_after.debug)
        args_both = parser.parse_args(["--debug", "inspect", "proj", "--debug"])
        self.assertTrue(args_both.debug)

    def test_help_succeeds_for_top_level_and_all_subcommands(self) -> None:
        subcommands = (
            "inspect",
            "fab-gates",
            "dfm",
            "bom-cost",
            "guardrails",
            "audit",
            "diff",
            "emit-lceda-script",
            "mcp",
        )
        argvs = [["--help"], ["--debug", "--help"], *([cmd, "--help"] for cmd in subcommands)]
        for argv in argvs:
            with self.subTest(argv=argv):
                out = io.StringIO()
                err = io.StringIO()
                with redirect_stdout(out), redirect_stderr(err):
                    with self.assertRaises(SystemExit) as ctx:
                        cli.main(argv)
                self.assertEqual(ctx.exception.code, 0)
                self.assertIn("usage:", out.getvalue())

    def test_base_exceptions_propagate_from_main(self) -> None:
        with mock.patch.object(cli, "_cmd_inspect", side_effect=KeyboardInterrupt()):
            with self.assertRaises(KeyboardInterrupt):
                cli.main(["inspect", "fixtures/fixture1_small_2layer"])

        with mock.patch.object(cli, "_cmd_inspect", side_effect=SystemExit(7)):
            with self.assertRaises(SystemExit) as ctx:
                cli.main(["inspect", "fixtures/fixture1_small_2layer"])
        self.assertEqual(ctx.exception.code, 7)


if __name__ == "__main__":
    unittest.main()
