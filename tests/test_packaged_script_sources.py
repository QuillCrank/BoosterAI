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


# This release inherits these reviewed package bodies from its public parent.
# Read their pinned paths from the manifest commit, which shallow CI already fetches.
_INHERITED_SCRIPT_SOURCE = "80ae7402aa82ff15aa28df4cc293ce4c4a6d3c67"
_INHERITED_SCRIPT_ROOT = "plugins/booster-ai/runtime/"
_INHERITED_SCRIPT_BLOBS = {
    "scripts/archive_profile.py": "fc0eef346183346f0fb9916c889d2d27b8af848c",
    "scripts/archive_sync.py": "2504c1749fb1038786a6aecbbff97cc394c09f7e",
    "scripts/booster.py": "f20026b4f5093b79e7183b59456c96e5bcfe3633",
    "scripts/claim_guard_8d31f72a.py": "b0e7cca3579c9ad33dd9f1fb71f011555abd2ba9",
    "scripts/continuity_plan_64e9b1c2.py": "81ee62a3aab35ab89e1682ff59abca863c1b3c35",
    "scripts/find_directory.py": "31e3036f75e30aca160663e4fd2f6a0455ea13c1",
    "scripts/flow_cards_f930b1a6.py": "99d8d3aabcae8df0c83345cd943700c47dbf2dbc",
    "scripts/harness_5b7e9c31.py": "66edb13ead8e179c7a09cff06fbfd66c9473ef86",
    "scripts/project_index_freshness_a62e9d47.py": "0b09f18f5588c5e23820b826c00f18af4e2b90cf",
    "scripts/project_tools.py": "b42eb895898ea8a09e8eff94ec5b973e827993f9",
    "scripts/publication_scan_91c4e6b2.py": "9e74b62ab282da738c634fbbdd80ef18516caa20",
    "scripts/review_delivery_74b6a203.py": "4843145a5b17f4695f0c37d9f6f2685a8233c003",
    "scripts/review_receipt_9d1b4c72.py": "ba9dab1480218514755dc4743cf413e4978e427f",
    "scripts/task_cards_a61e2c97.py": "eba71fcc3ac0a14eac2327b905d7fb54f814808c",
}


def _verify(verifier, pin, *options):
    return subprocess.run(
        [sys.executable, "-I", "-S", "-B", str(verifier), "--expected-manifest-sha256", pin, *options],
        capture_output=True, check=False, timeout=60,
    )


class PackagedScriptSourceTests(unittest.TestCase):
    def test_marketplace_checkout_preserves_package_control_file_bytes(self):
        package = "plugins/booster-ai/"
        members = (
            package + ".gitattributes",
            package + "runtime/hooks/dispatcher-python.cmd",
        )
        checkout = workspace(self)
        environment = {
            name: value for name, value in os.environ.items()
            if not name.upper().startswith("GIT_")
        }
        project_environment = {
            **environment, "GIT_NO_LAZY_FETCH": "1", "GIT_NO_REPLACE_OBJECTS": "1",
        }

        def project_git(*arguments):
            return subprocess.check_output(
                ["git", *arguments], cwd=ROOT, env=project_environment, timeout=60,
            )

        attribute_paths = [
            (parent / ".gitattributes").as_posix()
            for parent in PurePosixPath(members[-1]).parents
        ]
        tracked = {}
        entries = project_git("ls-tree", "-rz", "HEAD", "--", *attribute_paths, members[-1])
        for entry in entries.decode("ascii").split("\0")[:-1]:
            metadata, path = entry.split("\t", 1)
            mode, kind, blob = metadata.split()
            self.assertEqual(kind, "blob", path)
            self.assertIn(mode, ("100644", "100755"), path)
            tracked[path] = (mode, project_git("cat-file", "blob", blob))
        self.assertTrue(set(members) <= tracked.keys(), "package control file is not tracked")

        # Apply the same attribute hierarchy in a small, independent checkout.
        fixture_environment = environment.copy()
        fixture_environment.update(
            GIT_CONFIG_NOSYSTEM="1",
            GIT_CONFIG_GLOBAL=str(checkout / "missing-global-config"),
            GIT_ATTR_NOSYSTEM="1",
        )

        def git(*arguments, input_bytes=None):
            return subprocess.run(
                ["git", "-c", f"core.attributesFile={checkout / 'missing-global-attributes'}",
                 *arguments],
                cwd=checkout, env=fixture_environment, input=input_bytes,
                stdout=subprocess.PIPE, check=True, timeout=60,
            ).stdout

        git("init", "--quiet", "--template=")
        for path, (mode, contents) in tracked.items():
            # Insert raw blobs without applying worktree-to-index conversion.
            blob = git("hash-object", "-w", "--stdin", input_bytes=contents).strip().decode("ascii")
            git("update-index", "--add", "--cacheinfo", f"{mode},{blob},{path}")
        tree = git("write-tree").strip().decode("ascii")
        commit = git(
            "-c", "user.name=Checkout Fixture", "-c", "user.email=checkout@example.invalid",
            "commit-tree", tree, "-m", "Package checkout byte fixture",
        ).strip().decode("ascii")
        git("read-tree", "--empty")
        git("-c", "core.autocrlf=true", "checkout", "--quiet", "--detach", commit)

        for path in members:
            with self.subTest(path=path):
                self.assertEqual((checkout / path).read_bytes(), tracked[path][1])

    def test_packaged_scripts_match_declared_source_commit(self):
        verifier = ROOT / _RELATIVE_VERIFIER
        manifest_bytes = (verifier.parent / "runtime" / "manifest.json").read_bytes()
        pin = hashlib.sha256(manifest_bytes).hexdigest()
        initial = _verify(verifier, pin)
        self.assertEqual(initial.stderr, b"")
        self.assertEqual(initial.returncode, 0, initial.stdout.decode("utf-8"))
        source_commit = json.loads(initial.stdout)["source_commit"]
        manifest_files = json.loads(manifest_bytes)["files"]
        names = sorted(name for name in manifest_files if name.startswith("scripts/"))
        inherited = _INHERITED_SCRIPT_BLOBS if source_commit == _INHERITED_SCRIPT_SOURCE else {}
        source_paths = ["scripts/"]
        if inherited:
            self.assertTrue(inherited.keys() <= set(names), "manifest omits an approved inherited script")
            self.assertEqual(len(names) - len(inherited), 11, "unexpected direct script count")
            source_paths.append(_INHERITED_SCRIPT_ROOT + "scripts/")

        # Materialize immutable blobs rather than comparing the frozen package
        # with unrelated edits to the current checkout.
        checkout = workspace(self)
        # Pass an explicit environment block so Windows retains empty Git config values.
        git_environment = os.environ.copy()
        entries = {}
        tree = subprocess.check_output(
            ["git", "ls-tree", "-rz", source_commit, "--", *source_paths],
            cwd=ROOT, env=git_environment, timeout=60,
        )
        for entry in tree.split(b"\0")[:-1]:
            metadata, name = entry.split(b"\t", 1)
            mode, kind, blob = metadata.split()
            entries[name] = mode, kind, blob

        for name in names:
            expected_blob = inherited.get(name)
            origin = name if expected_blob is None else _INHERITED_SCRIPT_ROOT + name
            entry = entries.get(origin.encode("utf-8"))
            if expected_blob is not None:
                self.assertIsNotNone(entry, f"approved inherited script origin is missing: {origin}")
            if entry is None:
                continue  # The verifier reports the missing source by its manifest path.
            mode, kind, blob = entry
            self.assertIn(mode, (b"100644", b"100755"), f"package source is not a regular file: {name}")
            self.assertEqual(kind, b"blob", f"package source is not a Git blob: {name}")
            if expected_blob is not None:
                self.assertEqual(blob.decode("ascii"), expected_blob, f"inherited script blob differs: {origin}")
            data = subprocess.check_output(
                ["git", "cat-file", "blob", blob.decode("ascii")],
                cwd=ROOT, env=git_environment, timeout=60,
            )
            if inherited:
                self.assertEqual(hashlib.sha256(data).hexdigest(), manifest_files[name],
                                 f"raw package source bytes differ: {name}")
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
