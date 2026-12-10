"""Check packaged script parity through the standalone verifier selected by CI."""

import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import subprocess
import sys
import unittest

from repo_temp import ROOT, workspace


_RELATIVE_VERIFIER = Path("plugins/booster-ai/verify_runtime_a84e3f19.py")
_ALPHA = "scripts/alpha.py"
_ZETA = "scripts/zeta.py"
_CONTENT = b"# Reviewed script\nprint('fixture only')\n"


def _verify(verifier, pin, *options):
    return subprocess.run(
        [sys.executable, "-I", "-S", "-B", str(verifier), "--expected-manifest-sha256", pin, *options],
        capture_output=True, check=False, timeout=60,
    )


class PackagedScriptSourceTests(unittest.TestCase):
    def test_packaged_scripts_match_declared_source_commit(self):
        verifier = ROOT / _RELATIVE_VERIFIER
        manifest_bytes = (verifier.parent / "runtime" / "manifest.json").read_bytes()
        pin = hashlib.sha256(manifest_bytes).hexdigest()
        initial = _verify(verifier, pin)
        self.assertEqual(initial.stderr, b"")
        self.assertEqual(initial.returncode, 0, initial.stdout.decode("utf-8"))
        source_commit = json.loads(initial.stdout)["source_commit"]
        names = sorted(name for name in json.loads(manifest_bytes)["files"] if name.startswith("scripts/"))

        # Materialize immutable blobs rather than comparing the frozen package
        # with unrelated edits to the current checkout.
        checkout = workspace(self)
        # Pass an explicit environment block so Windows retains empty Git config values.
        git_environment = os.environ.copy()
        entries = {}
        tree = subprocess.check_output(
            ["git", "ls-tree", "-rz", source_commit, "--", "scripts/"],
            cwd=ROOT, env=git_environment, timeout=60,
        )
        for entry in tree.split(b"\0")[:-1]:
            metadata, name = entry.split(b"\t", 1)
            mode, kind, blob = metadata.split()
            entries[name] = mode, kind, blob

        for name in names:
            entry = entries.get(name.encode("utf-8"))
            if entry is None:
                continue  # The verifier reports the missing source by its manifest path.
            mode, kind, blob = entry
            self.assertIn(mode, (b"100644", b"100755"), f"package source is not a regular file: {name}")
            self.assertEqual(kind, b"blob", f"package source is not a Git blob: {name}")
            data = subprocess.check_output(
                ["git", "cat-file", "blob", blob.decode("ascii")],
                cwd=ROOT, env=git_environment, timeout=60,
            )
            target = checkout.joinpath(*PurePosixPath(name).parts)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)

        result = _verify(verifier, pin, "--checkout-root", str(checkout), "--checkout-scripts-only")
        self.assertEqual(result.stderr, b"")
        self.assertEqual(result.returncode, 0, result.stdout.decode("utf-8"))
        self.assertIs(json.loads(result.stdout)["checkout_match"], True)


class PackagedScriptVerifierTests(unittest.TestCase):
    def setUp(self):
        self.root = workspace(self)
        self.verifier = self.root / "plugin" / _RELATIVE_VERIFIER.name
        self.checkout = self.root / "checkout"
        runtime = self.verifier.parent / "runtime"
        runtime.mkdir(parents=True)
        self.verifier.write_bytes((ROOT / _RELATIVE_VERIFIER).read_bytes())
        files = {_ZETA: _CONTENT, _ALPHA: _CONTENT, "references/guide.md": b"Different packaged documentation.\n"}
        for name, data in files.items():
            path = runtime / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)

        manifest = json.dumps({
            "format": "boosterai-plugin-runtime-v1", "source_commit": "1" * 40,
            "files": {name: hashlib.sha256(data).hexdigest() for name, data in files.items()},
        }).encode("utf-8")
        self.manifest = runtime / "manifest.json"
        self.manifest.write_bytes(manifest)
        self.pin = hashlib.sha256(manifest).hexdigest()
        (self.checkout / "scripts").mkdir(parents=True)
        (self.checkout / _ALPHA).write_bytes(_CONTENT)
        (self.checkout / _ZETA).write_bytes(_CONTENT)

    def run_cli(self):
        files = sorted(path for path in self.root.rglob("*") if path.is_file())

        def snapshot():
            return [(path.read_bytes(), path.stat().st_mtime_ns) for path in files]

        before = snapshot()
        result = _verify(self.verifier, self.pin, "--checkout-root", str(self.checkout), "--checkout-scripts-only")
        self.assertEqual(result.stderr, b"")
        self.assertEqual(snapshot(), before)
        self.assertEqual(sorted(path for path in self.root.rglob("*") if path.is_file()), files)
        return result.returncode, json.loads(result.stdout)

    def assert_match(self):
        self.assertEqual(self.run_cli(), (0, {
            "status": "VERIFIED", "checkout_match": True, "source_commit": "1" * 40,
            "manifest_sha256": self.pin, "expected_manifest_match": True, "file_count": 3, "source_match": None,
        }))

    def test_matching_scripts_pass(self):
        self.assert_match()

    def test_documented_checkout_line_ending_conversion_passes(self):
        (self.checkout / _ALPHA).write_bytes(_CONTENT.replace(b"\n", b"\r\n"))
        self.assert_match()

    def test_stale_script_fails_with_its_relative_path(self):
        (self.checkout / _ZETA).write_bytes(b"# changed content\n")
        self.assertEqual(self.run_cli(), (1, {
            "status": "INVALID", "error": f"checkout source differs: {_ZETA}",
            "checkout_mismatches": [_ZETA], "checkout_comparison_complete": True,
        }))

    def test_missing_script_fails_with_its_relative_path(self):
        (self.checkout / _ALPHA).unlink()
        self.assertEqual(self.run_cli(), (1, {
            "status": "INVALID", "error": f"checkout source differs: {_ALPHA}",
            "checkout_mismatches": [_ALPHA], "checkout_comparison_complete": True,
        }))
