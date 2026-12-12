"""Offline tests for contribution routing. No backend imports or user code."""

import io
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

import contribute


class ContributionTests(unittest.TestCase):
    def setUp(self):
        environment = patch.dict(os.environ)
        environment.start()
        self.addCleanup(environment.stop)

    def test_guide_previews_and_test_paths(self):
        with patch.object(contribute.subprocess, "run") as run:
            for topic in contribute.SUITES:
                with self.subTest(topic=topic):
                    for language in ([], ["--zh"]):
                        with redirect_stdout(io.StringIO()) as output:
                            self.assertEqual(contribute.main([topic, *language]), 0)
                        self.assertIn(
                            f"contribute.py {topic} --check", output.getvalue()
                        )
                    for cwd, args in contribute.checks(topic):
                        for arg in args:
                            if arg.endswith(".py") or "/" in arg:
                                self.assertTrue((cwd / arg).exists(), arg)
            run.assert_not_called()

    def test_mcp_stops_on_failed_gateway_contract(self):
        with (
            patch.object(contribute.subprocess, "run") as run,
            redirect_stdout(io.StringIO()),
        ):
            run.return_value.returncode = 7
            self.assertEqual(contribute.main(["mcp", "--check"]), 7)
            self.assertEqual(run.call_count, 1)
            self.assertEqual(run.call_args.kwargs["cwd"], contribute.BACKEND)

    def test_file_must_match_selected_library(self):
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(contribute, "ROOT", Path(tmp).resolve()),
        ):
            folder = Path(tmp) / "library" / "indicators"
            folder.mkdir(parents=True)
            source = folder / "example.py"
            source.touch()
            self.assertEqual(
                contribute.library_path("indicator", source), source.resolve()
            )
            outside = folder / ".." / "unrelated.py"
            outside.touch()
            for topic, path in (
                ("strategy", source),
                ("indicator", outside),
                ("indicator", folder),
            ):
                with self.assertRaises(ValueError):
                    contribute.library_path(topic, path)

    def test_failed_file_validation_cannot_report_passing_suite(self):
        with (
            patch.object(contribute, "library_path"),
            patch.object(contribute, "validate_entry", return_value=False),
            patch.object(contribute.subprocess, "run") as run,
            redirect_stdout(io.StringIO()),
            redirect_stderr(io.StringIO()),
        ):
            self.assertEqual(
                contribute.main(["strategy", "--file", "example.py", "--check"]), 1
            )
            run.assert_not_called()

    def test_file_validation_requires_explicit_check(self):
        with (
            patch.object(contribute, "validate_entry") as validate,
            redirect_stderr(io.StringIO()),
        ):
            with self.assertRaises(SystemExit) as error:
                contribute.main(["indicator", "--file", "example.py"])
            self.assertEqual(error.exception.code, 2)
            validate.assert_not_called()


if __name__ == "__main__":
    unittest.main()
