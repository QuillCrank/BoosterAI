"""Exercise manifest stability through the plugin verifier's CLI entry."""

from contextlib import redirect_stderr, redirect_stdout
from hashlib import sha256
from io import BytesIO, StringIO
import json
from pathlib import Path
import runpy
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from repo_temp import ROOT, workspace


VERIFIER = Path("plugins/booster-ai/verify_runtime_a84e3f19.py")
SOURCE_COMMIT = "1" * 40


class VerifyRuntimeProgramNameTests(unittest.TestCase):
    def test_parser_program_name_matches_direct_and_embedded_invocation(self):
        main = runpy.run_path(str(ROOT / VERIFIER))["main"]
        verify = Mock(side_effect=AssertionError("parser-only invocation reached verification"))
        launcher = "inert-verifier-launcher.py"
        cases = (
            (["--help"], 0),
            (["--help=sample-argument"], 2),
            (["--source-root"], 2),
            (["--unknown=sample-argument"], 2),
        )
        for arguments, code in cases:
            with self.subTest(arguments=arguments):
                streams = []
                for name in (VERIFIER.name, launcher):
                    with (
                        patch.object(sys, "argv", [name, *arguments]),
                        patch.dict(main.__globals__, verify_runtime=verify),
                        redirect_stdout(StringIO()) as stdout,
                        redirect_stderr(StringIO()) as stderr,
                    ):
                        with self.assertRaises(SystemExit) as error:
                            main(arguments)
                    self.assertEqual(error.exception.code, code)
                    streams.append((stdout.getvalue(), stderr.getvalue()))
                self.assertEqual(streams[0], streams[1])
                output, errors = streams[1]
                self.assertEqual(errors if code == 0 else output, "")
                usage = output if code == 0 else errors
                self.assertTrue(usage.startswith(f"usage: {VERIFIER.name} "), usage)
                self.assertNotIn(launcher, usage)
        verify.assert_not_called()


class VerifyRuntimeClosingManifestTests(unittest.TestCase):
    def setUp(self):
        self.directory = workspace(self)
        self.verifier = self.directory / VERIFIER.name
        self.verifier.write_bytes((ROOT / VERIFIER).read_bytes())
        runtime = self.directory / "runtime"
        runtime.mkdir()
        self.manifest_path = runtime / "manifest.json"
        self.matching_checkout = self.directory / "matching"
        self.mismatching_checkout = self.directory / "mismatching"
        self.matching_checkout.mkdir()
        self.mismatching_checkout.mkdir()
        files = {}
        for name in ("z.py", "a.py"):
            content = b"# Reviewed runtime fixture\n"
            files[name] = sha256(content).hexdigest()
            (runtime / name).write_bytes(content)
            (self.matching_checkout / name).write_bytes(content)
            (self.mismatching_checkout / name).write_bytes(b"# Ordinary checkout difference\n")
        self.manifest = json.dumps({
            "format": "boosterai-plugin-runtime-v1",
            "files": files,
            "source_commit": SOURCE_COMMIT,
        }).encode("utf-8")
        self.manifest_path.write_bytes(self.manifest)
        self.pin = sha256(self.manifest).hexdigest()
        self.main = runpy.run_path(str(self.verifier))["main"]

    def run_cli(self, checkout):
        output, errors = StringIO(), StringIO()
        with redirect_stdout(output), redirect_stderr(errors):
            status = self.main([
                "--expected-manifest-sha256", self.pin,
                "--checkout-root", str(checkout),
            ])
        self.assertEqual(errors.getvalue(), "")
        return status, json.loads(output.getvalue())

    def test_checkout_requires_at_least_one_comparable_source(self):
        """A verified runtime with only rendered docs does not verify a checkout."""
        plugin = self.directory / "docs-only"
        runtime = plugin / "runtime"
        runtime.mkdir(parents=True)
        verifier = plugin / self.verifier.name
        verifier.write_bytes(self.verifier.read_bytes())
        main = runpy.run_path(str(verifier))["main"]
        content = b"# Rendered guide\n"
        names = ("AGENTS.md", "README.md")
        for name in names:
            (runtime / name).write_bytes(content)
        manifest = json.dumps({
            "format": "boosterai-plugin-runtime-v1",
            "source_commit": SOURCE_COMMIT,
            "files": {name: sha256(content).hexdigest() for name in names},
        }).encode("utf-8")
        (runtime / "manifest.json").write_bytes(manifest)
        pin = ["--expected-manifest-sha256", sha256(manifest).hexdigest()]

        for explicit in (False, True):
            with self.subTest(explicit_checkout=explicit):
                output, errors = StringIO(), StringIO()
                checkout = ["--checkout-root", str(self.matching_checkout)] if explicit else []
                with redirect_stdout(output), redirect_stderr(errors):
                    code = main([*pin, *checkout])
                self.assertEqual(errors.getvalue(), "")
                result = json.loads(output.getvalue())
                if explicit:
                    self.assertEqual(code, 1)
                    self.assertEqual(result, {
                        "status": "INVALID", "error": "manifest contains no comparable checkout files",
                    })
                else:
                    self.assertEqual(code, 0)
                    self.assertEqual(result["status"], "VERIFIED")
                    self.assertIsNone(result["checkout_match"])

    def test_stable_manifest_preserves_success_and_ordered_mismatch(self):
        self.assertEqual(self.run_cli(self.matching_checkout), (0, {
            "status": "VERIFIED",
            "manifest_sha256": self.pin,
            "source_commit": SOURCE_COMMIT,
            "expected_manifest_match": True,
            "file_count": 2,
            "source_match": None,
            "checkout_match": True,
        }))
        self.assertEqual(self.run_cli(self.mismatching_checkout), (1, {
            "status": "INVALID",
            "error": "checkout source differs: a.py",
            "checkout_mismatches": ["a.py", "z.py"],
            "checkout_comparison_complete": True,
        }))

    def test_checkout_reports_only_the_different_member_without_writes(self):
        """Attribute one stale checkout file while preserving the verified runtime."""
        runtime = self.manifest_path.parent
        (self.matching_checkout / "z.py").write_bytes(b"# Stale checkout member\n")
        paths = (
            self.manifest_path, runtime / "a.py", runtime / "z.py",
            self.matching_checkout / "a.py", self.matching_checkout / "z.py",
        )

        def snapshot(path):
            info = path.stat()
            return path.read_bytes(), info.st_dev, info.st_ino, info.st_mtime_ns

        before = {path: snapshot(path) for path in paths}
        self.assertEqual(self.run_cli(self.matching_checkout), (1, {
            "status": "INVALID",
            "error": "checkout source differs: z.py",
            "checkout_mismatches": ["z.py"],
            "checkout_comparison_complete": True,
        }))
        self.assertEqual({path: snapshot(path) for path in paths}, before)

    def test_dot_manifest_path_is_rejected_before_runtime_walk(self):
        manifest = json.loads(self.manifest)
        manifest["files"]["."] = "0" * 64
        raw = json.dumps(manifest).encode("utf-8")
        self.manifest_path.write_bytes(raw)
        self.pin = sha256(raw).hexdigest()

        with patch("os.walk") as walk:
            result = self.run_cli(self.matching_checkout)
        walk.assert_not_called()
        self.assertEqual(result, (1, {
            "status": "INVALID",
            "error": "invalid manifest path",
        }))
        self.assertEqual(self.manifest_path.read_bytes(), raw)

    def test_manifest_decoder_recursion_is_invalid_before_runtime_walk(self):
        decoder = SimpleNamespace(
            loads=Mock(side_effect=RecursionError("controlled decoder detail")),
            dumps=json.dumps,
        )
        namespace = self.main.__globals__
        with patch.dict(namespace, json=decoder), patch("os.walk") as walk:
            result = self.run_cli(self.matching_checkout)
        decoder.loads.assert_called_once_with(
            self.manifest.decode("utf-8"), object_pairs_hook=namespace["_unique_object"],
        )
        walk.assert_not_called()
        self.assertEqual(result, (1, {
            "status": "INVALID",
            "error": "invalid manifest",
        }))
        self.assertEqual(self.manifest_path.read_bytes(), self.manifest)

    def test_opening_manifest_size_must_match_read_bytes(self):
        real_lstat = Path.lstat
        for offset in (-1, 1):
            with self.subTest(offset=offset):
                manifest_stats = 0

                def observed_lstat(path, *args, **kwargs):
                    nonlocal manifest_stats
                    info = real_lstat(path, *args, **kwargs)
                    if path != self.manifest_path:
                        return info
                    manifest_stats += 1
                    if manifest_stats != 1:
                        return info
                    return SimpleNamespace(
                        st_mode=info.st_mode,
                        st_size=info.st_size + offset,
                        st_dev=info.st_dev,
                        st_ino=info.st_ino,
                        st_mtime_ns=info.st_mtime_ns,
                        st_file_attributes=getattr(info, "st_file_attributes", 0),
                    )

                with patch.object(Path, "lstat", observed_lstat):
                    result = self.run_cli(self.matching_checkout)
                self.assertEqual(result, (1, {
                    "status": "INVALID",
                    "error": "manifest changed during verification",
                }))
                self.assertEqual(manifest_stats, 1)
                self.assertEqual(self.manifest_path.read_bytes(), self.manifest)

    def test_changed_or_missing_closing_manifest_refuses_both_results(self):
        real_open = Path.open
        for evidence in ("changed", "missing"):
            for checkout in (self.matching_checkout, self.mismatching_checkout):
                with self.subTest(evidence=evidence, checkout=checkout.name):
                    manifest_reads = 0

                    def observed_open(path, *args, **kwargs):
                        nonlocal manifest_reads
                        if path == self.manifest_path:
                            manifest_reads += 1
                            if manifest_reads == 2:
                                if evidence == "missing":
                                    raise FileNotFoundError("controlled closing manifest read")
                                return BytesIO(self.manifest.replace(b"1" * 40, b"2" * 40))
                        return real_open(path, *args, **kwargs)

                    with patch.object(Path, "open", observed_open):
                        result = self.run_cli(checkout)
                    self.assertEqual(result, (1, {
                        "status": "INVALID",
                        "error": "manifest changed during verification",
                    }))
                    self.assertEqual(manifest_reads, 2)
                    self.assertEqual(self.manifest_path.read_bytes(), self.manifest)


if __name__ == "__main__":
    unittest.main()
