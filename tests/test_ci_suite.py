"""Exercise the optional CI runtime preparation without network or execution."""

import hashlib
import importlib.util
import io
from email.message import Message
from pathlib import Path
import stat
import unittest
import urllib.request
from unittest.mock import patch
import zipfile

from repo_temp import workspace


ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location('ci_suite_tested', ROOT / 'tests/ci_suite_c4e2b179.py')
ci = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(ci)


def zip_bytes(members):
    """Build an in-memory ZIP containing the supplied controlled member entries.

    ``members`` is a sequence of ``(name_or_info, bytes)`` pairs. No filesystem
    objects or actual links are created, and the resulting bytes are inert.
    """
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, 'w', compression=zipfile.ZIP_DEFLATED) as archive:
        for name, content in members:
            archive.writestr(name, content)
    return buffer.getvalue()


class FixtureResponse(io.BytesIO):
    """Represent a bounded, network-free response with an explicit final URL."""

    def __init__(self, payload, url):
        """Keep the caller's inert bytes and final URL in memory."""
        super().__init__(payload)
        self.url = url

    def geturl(self):
        """Return the fake final URL without making any request."""
        return self.url


class CIRuntimePreparationTests(unittest.TestCase):
    """Verify integrity, scope and extraction barriers in owned fixtures."""

    def setUp(self):
        """Register immediate cleanup of a unique repository-local fixture."""
        self.operation = workspace(self)

    def opener_for(self, payload, final_url=None):
        """Return a mock opener supplying bytes without touching the network."""
        response = FixtureResponse(payload, final_url or ci.PYTHON_310_URL)
        opener = unittest.mock.Mock()
        opener.open.return_value = response
        return opener

    def test_matching_fixture_extracts_but_does_not_execute(self):
        """A digest-matching, contained test ZIP returns inert runtime bytes."""
        payload = zip_bytes([('LICENSE.txt', b'fixture license'), ('python.exe', b'not executable')])
        opener = self.opener_for(payload)
        with patch.object(ci, 'PYTHON_310_BYTES', len(payload)), \
             patch.object(ci, 'PYTHON_310_SHA256', hashlib.sha256(payload).hexdigest()), \
             patch.object(ci.urllib.request, 'build_opener', return_value=opener) as build, \
             patch.object(ci.subprocess, 'run') as execute:
            executable = ci.prepare_official_python_310(self.operation)
        self.assertEqual(executable, self.operation / 'python310/python.exe')
        self.assertEqual(executable.read_bytes(), b'not executable')
        self.assertEqual((executable.parent / 'LICENSE.txt').read_bytes(), b'fixture license')
        self.assertIsInstance(build.call_args.args[0], ci.RejectRedirect)
        opener.open.assert_called_once_with(ci.PYTHON_310_URL, timeout=45)
        execute.assert_not_called()

    def test_digest_mismatch_stops_before_runtime_extraction(self):
        """Tampered data is refused before a runtime or child process is created."""
        payload = b'tampered bytes'
        opener = self.opener_for(payload)
        with patch.object(ci, 'PYTHON_310_BYTES', len(payload)), \
             patch.object(ci.urllib.request, 'build_opener', return_value=opener), \
             patch.object(ci.subprocess, 'run') as execute:
            with self.assertRaisesRegex(ValueError, 'pinned digest'):
                ci.prepare_official_python_310(self.operation)
        self.assertFalse((self.operation / 'python310').exists())
        opener.open.assert_called_once()
        execute.assert_not_called()

    def test_oversized_response_stops_before_runtime_extraction(self):
        """The reader stops once actual bytes exceed the fixed archive bound."""
        payload = b'five!'
        opener = self.opener_for(payload)
        with patch.object(ci, 'PYTHON_310_BYTES', len(payload) - 1), \
             patch.object(ci.urllib.request, 'build_opener', return_value=opener), \
             patch.object(ci.subprocess, 'run') as execute:
            with self.assertRaisesRegex(ValueError, 'exceeds pinned size'):
                ci.prepare_official_python_310(self.operation)
        self.assertFalse((self.operation / 'python310').exists())
        opener.open.assert_called_once()
        execute.assert_not_called()

    def test_redirect_is_rejected_without_following_target(self):
        """A real urllib redirect chain makes no request to the second host."""
        requests = []

        class RedirectResponse(FixtureResponse):
            """Expose a synthetic 302 response to urllib's own redirect handler."""

            def __init__(self, url):
                """Return an empty 302 response pointing at a non-routable host."""
                super().__init__(b'', url)
                self.code = 302
                self.status = 302
                self.msg = 'Found'
                self.headers = Message()
                self.headers['Location'] = 'https://unexpected.invalid/runtime.zip'

            def info(self):
                """Return synthetic redirect headers without a network access."""
                return self.headers

        class MemoryHTTPSHandler(urllib.request.HTTPSHandler):
            """Supply one fake redirect and record every attempted request."""

            def https_open(self, request):
                """Record the requested URL and return a local 302 response."""
                requests.append(request.full_url)
                return RedirectResponse(request.full_url)

        opener = urllib.request.build_opener(ci.RejectRedirect(), MemoryHTTPSHandler())
        with patch.object(ci.urllib.request, 'build_opener', return_value=opener), \
             patch.object(ci.subprocess, 'run') as execute:
            with self.assertRaisesRegex(ValueError, 'redirected'):
                ci.prepare_official_python_310(self.operation)
        self.assertEqual(requests, [ci.PYTHON_310_URL])
        self.assertFalse((self.operation / 'python310').exists())
        execute.assert_not_called()

    def test_zip_traversal_and_link_entries_are_rejected(self):
        """Malicious member metadata cannot escape or create a filesystem link."""
        link = zipfile.ZipInfo('link-entry')
        link.create_system = 3
        link.external_attr = (stat.S_IFLNK | 0o777) << 16
        for name in ('../escape.txt', link):
            with self.subTest(member=str(name)):
                operation = self.operation / ('traversal' if isinstance(name, str) else 'link')
                operation.mkdir()
                payload = zip_bytes([(name, b'not executable')])
                opener = self.opener_for(payload)
                with patch.object(ci, 'PYTHON_310_BYTES', len(payload)), \
                     patch.object(ci, 'PYTHON_310_SHA256', hashlib.sha256(payload).hexdigest()), \
                     patch.object(ci.urllib.request, 'build_opener', return_value=opener), \
                     patch.object(ci.subprocess, 'run') as execute:
                    with self.assertRaisesRegex(ValueError, 'unsafe official Python archive member'):
                        ci.prepare_official_python_310(operation)
                self.assertFalse((operation / 'escape.txt').exists())
                self.assertFalse((operation / 'python310/link-entry').exists())
                execute.assert_not_called()

    def test_checkout_root_is_rejected_before_any_request(self):
        """A caller cannot put the runtime directly into the repository root."""
        with patch.object(ci.urllib.request, 'build_opener') as opener:
            with self.assertRaisesRegex(ValueError, 'inside checkout scratch'):
                ci.prepare_official_python_310(ROOT)
        opener.assert_not_called()


class CISelectionWorkspaceTests(unittest.TestCase):
    """Exercise the CI workspace context without selecting or running product tests."""

    def test_selection_workspace_restores_caller_settings(self):
        """Restore present and absent settings after normal and exceptional exit."""
        root = workspace(self)
        names = ('TEMP', 'TMP', 'TMPDIR')
        for absent in (*names, None):
            for fail in (False, True):
                with self.subTest(absent=absent, fail=fail):
                    previous = {name: str(root / ('caller-' + name.lower())) for name in names
                                if name != absent}
                    caller_path = list(ci.sys.path)
                    original_entries = tuple(caller_path)
                    cached_tempdir = None if absent is None else str(root / 'caller-cache')
                    with (patch.dict(ci.os.environ, previous),
                          patch.object(ci.tempfile, 'tempdir', cached_tempdir),
                          patch.object(ci.sys, 'path', caller_path)):
                        if absent is not None:
                            ci.os.environ.pop(absent, None)
                        try:
                            with ci._selection_workspace(root):
                                operation = Path(ci.tempfile.tempdir)
                                self.assertEqual(operation.parent, root)
                                self.assertTrue(operation.is_dir())
                                self.assertEqual([ci.os.environ[name] for name in names],
                                                 [str(operation)] * len(names))
                                self.assertIsNot(ci.sys.path, caller_path)
                                self.assertEqual(tuple(ci.sys.path), original_entries)
                                ci.sys.path.insert(0, str(operation))
                                ci.os.environ.pop(names[0])
                                if fail:
                                    raise RuntimeError('fixture exception')
                        except RuntimeError as error:
                            self.assertTrue(fail)
                            self.assertEqual(str(error), 'fixture exception')
                        else:
                            self.assertFalse(fail)
                        self.assertIs(ci.sys.path, caller_path)
                        self.assertEqual(tuple(ci.sys.path), original_entries)
                        self.assertEqual(ci.tempfile.tempdir, cached_tempdir)
                        self.assertEqual({name: ci.os.environ[name] for name in names
                                          if name in ci.os.environ}, previous)
                    self.assertEqual(tuple(root.iterdir()), ())


class CISelectionLoadTests(unittest.TestCase):
    """Exercise module loads using only explicitly owned inert test files."""

    def test_module_load_results_keep_running_eligible_peers(self):
        """Keep errors and skips distinct, including a selection that only skips."""
        scenarios = (
            ('errors_and_skip',
             {'a_import': "raise ImportError('fixture unavailable')",
              'b_runtime': "raise RuntimeError('fixture failed')",
              'c_syntax': 'def incomplete(',
              'd_skip': "import unittest; raise unittest.SkipTest('fixture optional')"},
             True, 1, 'FAILED (errors=3, skipped=1)', 5),
            ('skip_and_success',
             {'a_skip': "import unittest; raise unittest.SkipTest('fixture optional')"},
             True, 0, 'OK (skipped=1)', 2),
            ('all_skipped',
             {'a_skip': "import unittest; raise unittest.SkipTest('fixture optional')"},
             False, None, 'OK (skipped=1)', 1),
            ('setup_skipped',
             {'a_setup': "import unittest\n"
                         "def setUpModule():\n"
                         "    raise unittest.SkipTest('fixture setup skipped')\n"
                         "class Fixture(unittest.TestCase):\n"
                         "    def test_unreachable(self):\n"
                         "        self.fail('skipped fixture ran')"},
             False, None, 'skipped=1', 1),
            ('empty', {}, False, 0, 'Ran 0 tests', 0),
        )
        for label, modules, healthy, expected, summary, count in scenarios:
            with self.subTest(label=label):
                root = workspace(self)
                tests = root / 'tests'
                tests.mkdir()
                prefix = 'test_ci_load_fixture_' + label + '_'
                for name, body in modules.items():
                    (tests / (prefix + name + '.py')).write_text(body + '\n', encoding='utf-8')
                if healthy:
                    self.addCleanup(ci.sys.modules.pop, prefix + 'z_healthy', None)
                    (tests / (prefix + 'z_healthy.py')).write_text(
                        "import unittest\n"
                        "class Healthy(unittest.TestCase):\n"
                        "    def test_peer(self):\n"
                        "        print('healthy peer ran')\n", encoding='utf-8')
                stdout, stderr = io.StringIO(), io.StringIO()
                original_path = ci.sys.path
                original_entries = tuple(original_path)
                original_tempdir = ci.tempfile.tempdir
                names = ('TEMP', 'TMP', 'TMPDIR')
                original_env = tuple(ci.os.environ.get(key) for key in names)
                with (patch.object(ci, 'ROOT', root),
                      patch.object(ci, 'test_workspace', return_value=root),
                      patch.object(ci.subprocess, 'run') as bootstrap,
                      patch.object(ci.sys, 'stdout', stdout),
                      patch.object(ci.sys, 'stderr', stderr)):
                    bootstrap.return_value.returncode = 0
                    if expected is None:
                        with self.assertRaisesRegex(ValueError, '^no selected tests completed$'):
                            ci.run_selected()
                    else:
                        self.assertEqual(ci.run_selected(), expected)
                    bootstrap.assert_called_once()
                self.assertEqual(('healthy peer ran' in stdout.getvalue()), healthy)
                self.assertIn(f'Selected {count} tests;', stdout.getvalue())
                self.assertIn(summary, stderr.getvalue())
                if label == 'errors_and_skip':
                    for error in ('ImportError: fixture unavailable',
                                  'RuntimeError: fixture failed', 'SyntaxError:'):
                        self.assertIn(error, stderr.getvalue())
                self.assertIs(ci.sys.path, original_path)
                self.assertEqual(tuple(ci.sys.path), original_entries)
                self.assertEqual(ci.tempfile.tempdir, original_tempdir)
                self.assertEqual(tuple(ci.os.environ.get(key) for key in names), original_env)
                self.assertEqual(tuple(root.iterdir()), (tests,))


if __name__ == '__main__':
    unittest.main()
