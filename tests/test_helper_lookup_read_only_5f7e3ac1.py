"""Check the helper registry reader and workspace creation boundary."""

from contextlib import redirect_stderr, redirect_stdout
from errno import ENOENT
import importlib.util
import io
import json
from pathlib import Path
import stat
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, Mock, call, patch


ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "project_tools_helper_lookup", ROOT / "scripts/project_tools.py",
)
PROJECT_TOOLS = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(PROJECT_TOOLS)


class HelperMetadataReadBudgetTests(unittest.TestCase):
    def test_regular_metadata_reads_only_the_opening_size_plus_one(self):
        """Accept fragmented reads and reject bytes outside the observed file size."""
        opening = SimpleNamespace(st_mode=stat.S_IFREG, st_size=4, st_mtime_ns=3)
        for label, chunks, requests in (
            ("stable", [b"  ", b"  ", b""], [call(5), call(3), call(1)]),
            ("growing", [b"    ", b" "], [call(5), call(1)]),
            ("truncated", [b"   ", b""], [call(5), call(2)]),
        ):
            with self.subTest(label=label):
                path = MagicMock(spec=Path)
                path.lstat.return_value = opening
                stream = path.open.return_value.__enter__.return_value
                stream.read.side_effect = chunks
                with patch.object(PROJECT_TOOLS.os, "fstat", return_value=opening):
                    if label == "stable":
                        self.assertEqual(PROJECT_TOOLS._read_helper_metadata(path), "    ")
                    else:
                        with self.assertRaisesRegex(ValueError, "^invalid helper metadata$"):
                            PROJECT_TOOLS._read_helper_metadata(path)

                path.open.assert_called_once_with("rb", buffering=0)
                self.assertEqual(stream.read.call_args_list, requests)

    def test_nonregular_metadata_stops_before_open_or_read(self):
        """Keep the fixed lookup error when the path or opened file is nonregular."""
        records = ROOT / "_boosterAI"
        for mode in (stat.S_IFDIR, stat.S_IFREG):
            with self.subTest(mode=mode):
                path = MagicMock(spec=Path)
                path.lstat.return_value.st_mode = mode
                stream = path.open.return_value.__enter__.return_value
                with (
                    patch.object(PROJECT_TOOLS, "workspace", return_value=records),
                    patch.object(PROJECT_TOOLS, "safe", return_value=path) as safe,
                    patch.object(PROJECT_TOOLS.os, "fstat", return_value=SimpleNamespace(st_mode=stat.S_IFCHR)),
                    patch.object(PROJECT_TOOLS, "sha") as digest,
                    self.assertRaisesRegex(ValueError, "^helper metadata unreadable$"),
                ):
                    PROJECT_TOOLS.helper_check(ROOT, "example", "1.0.0")

                if mode == stat.S_IFDIR:
                    path.open.assert_not_called()
                else:
                    path.open.assert_called_once_with("rb", buffering=0)
                stream.read.assert_not_called()
                safe.assert_called_once_with(records, "helpers/example/1.0.0/metadata.json")
                digest.assert_not_called()


class HelperLookupReadOnlyTests(unittest.TestCase):
    def setUp(self):
        reader = patch.object(PROJECT_TOOLS, "_read_helper_metadata")
        self.read_metadata = reader.start()
        self.addCleanup(reader.stop)

    def test_missing_records_stop_before_metadata_lookup(self):
        records = Mock(spec=Path)
        records.is_dir.return_value = False
        records.mkdir.side_effect = AssertionError("helper lookup tried to create records")

        with patch.object(PROJECT_TOOLS, "safe", return_value=records) as safe:
            with self.assertRaisesRegex(ValueError, "^project records directory missing$"):
                PROJECT_TOOLS.helper_check(ROOT, "example", "1.0.0")

        safe.assert_called_once_with(ROOT, "_boosterAI")
        records.mkdir.assert_not_called()

    def test_existing_helper_checks_integrity_without_creating_records(self):
        metadata = {
            "format": "boosterai-helper-v1",
            "name": "example",
            "version": "1.0.0",
            "code": "helpers/example/1.0.0/example_3b7e41a9.py",
            "evidence": "evidence/example.json",
            "code_sha256": "a" * 64,
            "evidence_sha256": "b" * 64,
            "tested_target": "Python CLI",
            "evidence_authenticated": False,
        }
        records = Mock(spec=Path)
        records.is_dir.return_value = True
        records.mkdir.side_effect = AssertionError("helper lookup tried to create records")
        metadata_path = Mock(spec=Path)
        self.read_metadata.return_value = json.dumps(metadata)
        code_path = Mock(spec=Path)
        code_path.is_file.return_value = True
        evidence_path = Mock(spec=Path)
        evidence_path.is_file.return_value = True

        with (
            patch.object(PROJECT_TOOLS, "safe", side_effect=[
                records, metadata_path, code_path, evidence_path,
            ]) as safe,
            patch.object(PROJECT_TOOLS, "sha", side_effect=[
                metadata["code_sha256"], metadata["evidence_sha256"],
            ]) as sha,
        ):
            result = PROJECT_TOOLS.helper_check(ROOT, "example", "1.0.0")

        records.mkdir.assert_not_called()
        self.read_metadata.assert_called_once_with(metadata_path)
        self.assertEqual(safe.call_args_list, [
            call(ROOT, "_boosterAI"),
            call(records, "helpers/example/1.0.0/metadata.json"),
            call(records, metadata["code"]),
            call(records, metadata["evidence"]),
        ])
        self.assertEqual(sha.call_args_list, [call(code_path), call(evidence_path)])
        self.assertEqual(result, {
            "path": metadata["code"],
            "metadata": metadata,
            "actual_runtime_retest_required_when_target_changes": True,
        })

    def test_code_outside_selected_version_stops_before_file_checks(self):
        """Reject a misplaced code reference before checking either digest."""
        records = ROOT / "_boosterAI"
        metadata = {
            "format": "boosterai-helper-v1",
            "name": "example",
            "version": "1.0.0",
            "evidence": "evidence/example.json",
            "code_sha256": "a" * 64,
            "evidence_sha256": "a" * 64,
        }
        for code in (
            "helpers/example/2.0.0/code.py",
            "helpers/other/1.0.0/code.py",
            "helpers/example/1.0.01/code.py",
            "helpers/example/1.0.0",
        ):
            metadata_path = Mock(spec=Path)
            self.read_metadata.return_value = json.dumps({**metadata, "code": code})
            with (
                self.subTest(code=code),
                patch.object(PROJECT_TOOLS, "workspace", return_value=records),
                patch.object(PROJECT_TOOLS, "safe", return_value=metadata_path) as safe,
                patch.object(PROJECT_TOOLS, "sha", return_value=metadata["code_sha256"]) as sha,
            ):
                with self.assertRaisesRegex(ValueError, "^invalid helper metadata$"):
                    PROJECT_TOOLS.helper_check(ROOT, "example", "1.0.0")

                safe.assert_called_once_with(records, "helpers/example/1.0.0/metadata.json")
                sha.assert_not_called()

    def test_default_workspace_still_requests_creation(self):
        records = Mock(spec=Path)
        with patch.object(PROJECT_TOOLS, "safe", return_value=records) as safe:
            result = PROJECT_TOOLS.workspace(ROOT)

        self.assertIs(result, records)
        safe.assert_called_once_with(ROOT, "_boosterAI")
        records.mkdir.assert_called_once_with(exist_ok=True)

    def test_cli_forwards_nonblank_root_unchanged(self):
        root = " selected project "
        argv = ["project_tools.py", "check-helper", "--root", root,
                "--name", "example", "--version", "1.0.0"]
        report = {"path": "helpers/example/1.0.0/example_3b7e41a9.py"}
        with (
            patch.object(sys, "argv", argv),
            patch.object(PROJECT_TOOLS, "helper_check", return_value=report) as check,
            redirect_stdout(io.StringIO()) as stdout,
            redirect_stderr(io.StringIO()) as stderr,
        ):
            self.assertEqual(PROJECT_TOOLS.main(), 0)

        check.assert_called_once_with(root, "example", "1.0.0")
        self.assertEqual(json.loads(stdout.getvalue()), report)
        self.assertEqual(stderr.getvalue(), "")

    def test_cli_reports_missing_helper_file_without_path(self):
        root, name, version = " selected project ", "example", "1.0.0"
        argv = ["project_tools.py", "check-helper", "--root", root,
                "--name", name, "--version", version]
        path_sentinel = "synthetic-private-helper-path"
        missing_path = str(Path("synthetic-project") / path_sentinel / "metadata.json")
        error = FileNotFoundError(ENOENT, "No such file or directory", missing_path)

        with (
            patch.object(sys, "argv", argv),
            patch.object(PROJECT_TOOLS, "helper_check", side_effect=error) as check,
            redirect_stdout(io.StringIO()) as stdout,
            redirect_stderr(io.StringIO()) as stderr,
        ):
            self.assertEqual(PROJECT_TOOLS.main(), 1)

        check.assert_called_once_with(root, name, version)
        output = stdout.getvalue()
        self.assertEqual(json.loads(output), {"error": "required helper file is missing"})
        self.assertEqual(stderr.getvalue(), "")
        self.assertNotIn(missing_path, output)
        self.assertNotIn(path_sentinel, output)

    def test_cli_masks_empty_option_values_before_lookup(self):
        marker = "sample"
        arguments = ["check-helper", "--root", "selected-project",
                     "--name", "example", "--version", "1.0.0"]
        expected = None
        for prefix in ([], ["--unknown-root-option"]):
            for option in ("--=", "--=" + marker):
                argv = ["project_tools.py", *prefix, *arguments, option]
                with (
                    self.subTest(prefix=prefix, option=option),
                    patch.object(sys, "argv", argv),
                    patch.object(PROJECT_TOOLS, "helper_check") as check,
                    redirect_stdout(io.StringIO()) as stdout,
                    redirect_stderr(io.StringIO()) as stderr,
                    self.assertRaises(SystemExit) as error,
                ):
                    PROJECT_TOOLS.main()
                check.assert_not_called()
                self.assertEqual(error.exception.code, 2)
                self.assertEqual(stdout.getvalue(), "")
                output = stderr.getvalue()
                self.assertIn("ambiguous option: --= ", output.splitlines()[-1])
                self.assertNotIn(marker, output)
                if expected is None:
                    expected = output
                self.assertEqual(output, expected)

    def test_cli_rejects_invalid_roots_before_helper_lookup(self):
        first, second = "first-private-root", "second-private-root"
        cases = (
            ["--root="],
            ["--root= "],
            ["--root=\t"],
            ["--root", first, f"--root={first}"],
            ["--root", first, "--root", second],
            ["--root", second, "--root", first],
        )
        for roots in cases:
            argv = ["project_tools.py", "check-helper", *roots,
                    "--name", "example", "--version", "1.0.0"]
            with (
                self.subTest(roots=roots),
                patch.object(sys, "argv", argv),
                patch.object(PROJECT_TOOLS, "helper_check") as check,
                redirect_stdout(io.StringIO()) as stdout,
                redirect_stderr(io.StringIO()) as stderr,
                self.assertRaises(SystemExit) as error,
            ):
                PROJECT_TOOLS.main()

            check.assert_not_called()
            self.assertEqual(error.exception.code, 2)
            self.assertEqual(stdout.getvalue(), "")
            output = stderr.getvalue()
            self.assertTrue(output.splitlines()[-1].endswith(
                "check-helper: error: exactly one nonblank --root is required"
            ), output)
            self.assertNotIn(first, output)
            self.assertNotIn(second, output)

    def test_cli_rejects_conflicting_versions_before_helper_lookup(self):
        root = "private-project-root"
        first, second = "1.2.3", "4.5.6"
        for before, after in ((first, second), (second, first)):
            with self.subTest(versions=(before, after)):
                argv = ["project_tools.py", "check-helper", "--root", root,
                        "--name", "example", "--version", before, f"--version={after}"]
                with (
                    patch.object(sys, "argv", argv),
                    patch.object(PROJECT_TOOLS, "helper_check") as check,
                    redirect_stdout(io.StringIO()) as stdout,
                    redirect_stderr(io.StringIO()) as stderr,
                    self.assertRaises(SystemExit) as error,
                ):
                    PROJECT_TOOLS.main()

                check.assert_not_called()
                self.assertEqual(error.exception.code, 2)
                self.assertEqual(stdout.getvalue(), "")
                output = stderr.getvalue()
                self.assertTrue(output.splitlines()[-1].endswith(
                    "check-helper: error: conflicting --version values"
                ), output)
                self.assertNotIn(root, output)
                self.assertNotIn(first, output)
                self.assertNotIn(second, output)

    def test_cli_forwards_identical_repeated_versions_once(self):
        root, version = "selected project", "01.0.0"
        argv = ["project_tools.py", "check-helper", "--root", root,
                "--name", "example", "--version", version, f"--version={version}"]
        report = {"path": "helpers/example/01.0.0/example_3b7e41a9.py"}
        with (
            patch.object(sys, "argv", argv),
            patch.object(PROJECT_TOOLS, "helper_check", return_value=report) as check,
            redirect_stdout(io.StringIO()) as stdout,
            redirect_stderr(io.StringIO()) as stderr,
        ):
            self.assertEqual(PROJECT_TOOLS.main(), 0)

        check.assert_called_once_with(root, "example", version)
        self.assertEqual(json.loads(stdout.getvalue()), report)
        self.assertEqual(stderr.getvalue(), "")

    def test_cli_rejects_conflicting_names_before_helper_lookup(self):
        root, version = "private-project-root", "1.2.3"
        first, second = "first-private-name", "second-private-name"
        cases = ((first, second), (second, first), ("", first), (first, ""))
        for before, after in cases:
            with self.subTest(names=(before, after)):
                argv = ["project_tools.py", "check-helper", "--root", root,
                        "--name", before, f"--name={after}", "--version", version]
                with (
                    patch.object(sys, "argv", argv),
                    patch.object(PROJECT_TOOLS, "helper_check") as check,
                    redirect_stdout(io.StringIO()) as stdout,
                    redirect_stderr(io.StringIO()) as stderr,
                    self.assertRaises(SystemExit) as error,
                ):
                    PROJECT_TOOLS.main()

                check.assert_not_called()
                self.assertEqual(error.exception.code, 2)
                self.assertEqual(stdout.getvalue(), "")
                output = stderr.getvalue()
                self.assertEqual(
                    output.splitlines()[-1],
                    "project_tools.py check-helper: error: conflicting --name values",
                )
                for value in (root, first, second, version):
                    self.assertNotIn(value, output)

    def test_cli_forwards_identical_repeated_names_once(self):
        root, name, version = " selected project ", "example-01", "01.0.0"
        argv = ["project_tools.py", "check-helper", "--root", root,
                "--name", name, f"--name={name}", "--version", version]
        report = {"path": "helpers/example-01/01.0.0/example_3b7e41a9.py"}
        with (
            patch.object(sys, "argv", argv),
            patch.object(PROJECT_TOOLS, "helper_check", return_value=report) as check,
            redirect_stdout(io.StringIO()) as stdout,
            redirect_stderr(io.StringIO()) as stderr,
        ):
            self.assertEqual(PROJECT_TOOLS.main(), 0)

        check.assert_called_once_with(root, name, version)
        self.assertEqual(json.loads(stdout.getvalue()), report)
        self.assertEqual(stderr.getvalue(), "")


if __name__ == "__main__":
    unittest.main()
