"""Exercise the optional CI runtime preparation without network or execution."""

from contextlib import redirect_stderr, redirect_stdout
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


class CIHelpOutputTests(unittest.TestCase):
    """Verify standalone help delivery with controlled caller streams."""

    def test_missing_stdout_keeps_the_standalone_help_fallback(self):
        stderr = io.StringIO()
        with (redirect_stdout(None), redirect_stderr(stderr),
              patch.object(ci, '__name__', '__main__'),
              patch.object(ci.sys, 'argv', ['ci_suite', '--help']),
              patch.object(ci, 'test_workspace') as workspace_probe,
              patch.object(ci, 'run_selected') as suite):
            with self.assertRaises(SystemExit) as result:
                ci.main()
        self.assertEqual(result.exception.code, 0)
        self.assertIn('--python PYTHON', stderr.getvalue())
        workspace_probe.assert_not_called()
        suite.assert_not_called()

    def test_short_standalone_help_write_fails_without_closing_borrowed_stream(self):
        class ShortWrite(io.StringIO):
            def write(self, text):
                return super().write(text[:-1])

        stdout, stderr = ShortWrite(), io.StringIO()
        with (redirect_stdout(stdout), redirect_stderr(stderr),
              patch.object(ci, '__name__', '__main__'),
              patch.object(ci.sys, 'argv', ['ci_suite', '-h']),
              patch.object(ci, 'test_workspace') as workspace_probe,
              patch.object(ci, 'run_selected') as suite):
            with self.assertRaises(SystemExit) as failure:
                ci.main()
        self.assertEqual(failure.exception.code, 2)
        self.assertFalse(stdout.closed)
        self.assertEqual(stderr.getvalue(), 'CI runner error: could not write help\n')
        workspace_probe.assert_not_called()
        suite.assert_not_called()


class CIUnknownArgumentTests(unittest.TestCase):
    def test_unknown_arguments_omit_values_before_launch_or_selection(self):
        """Reject unknown options and operands without calling launch or selection."""
        version = '%d.%d' % ci.sys.version_info[:2]
        marker = 'controlled-private-value'
        cases = (
            ['--unexpected=' + marker],
            [marker],
            ['--execute', '--', marker],
        )
        for extra in cases:
            stdout, stderr = io.StringIO(), io.StringIO()
            with (
                self.subTest(extra=extra),
                redirect_stdout(stdout),
                redirect_stderr(stderr),
                patch.object(ci.sys, 'argv', ['ci_suite', '--python', version, *extra]),
                patch.object(ci, 'test_workspace', side_effect=AssertionError) as workspace_probe,
                patch.object(ci, 'find_interpreter', side_effect=AssertionError) as find,
                patch.object(ci, 'prepare_official_python_310', side_effect=AssertionError) as prepare,
                patch.object(ci.subprocess, 'run', side_effect=AssertionError) as launch,
                patch.object(ci, 'run_selected', side_effect=AssertionError) as select,
            ):
                with self.assertRaises(SystemExit) as result:
                    ci.main()
                self.assertEqual(result.exception.code, 2)
                self.assertEqual(stdout.getvalue(), '')
                self.assertEqual(stderr.getvalue().splitlines()[-1],
                                 'ci_suite: error: unrecognized arguments')
                self.assertNotIn(marker, stderr.getvalue())
                for probe in (workspace_probe, find, prepare, launch, select):
                    probe.assert_not_called()

    def test_value_free_options_reject_attached_values_without_echo(self):
        """Reject attached values without probing or launching a Python runtime."""
        version = '%d.%d' % ci.sys.version_info[:2]
        marker = 'controlled-private-value'
        for option, name in (('--execute=' + marker, '--execute'),
                             ('--help=' + marker, '-h/--help'),
                             ('-h=' + marker, '-h/--help'),
                             ('-h' + marker, '-h/--help'),
                             ('-hh' + marker, '-h/--help')):
            stdout, stderr = io.StringIO(), io.StringIO()
            with (
                self.subTest(option=option),
                redirect_stdout(stdout),
                redirect_stderr(stderr),
                patch.object(ci.sys, 'argv', ['ci_suite', '--python', version, option]),
                patch.object(ci, 'test_workspace', side_effect=AssertionError) as workspace_probe,
                patch.object(ci, 'find_interpreter', side_effect=AssertionError) as find,
                patch.object(ci, 'prepare_official_python_310', side_effect=AssertionError) as prepare,
                patch.object(ci.subprocess, 'run', side_effect=AssertionError) as launch,
                patch.object(ci, 'run_selected', side_effect=AssertionError) as select,
            ):
                with self.assertRaises(SystemExit) as result:
                    ci.main()
            self.assertEqual(result.exception.code, 2)
            self.assertEqual(stdout.getvalue(), '')
            self.assertEqual(stderr.getvalue().splitlines()[-1],
                             f'ci_suite: error: argument {name}: does not take a value')
            self.assertNotIn(marker, stderr.getvalue())
            for probe in (workspace_probe, find, prepare, launch, select):
                probe.assert_not_called()


class CISelectionTests(unittest.TestCase):
    """Distinguish an empty selection, skipped outcomes and completed peers."""

    def test_selection_requires_a_completed_outcome_and_keeps_healthy_peers(self):
        skipped_case = (
            "import unittest\n"
            "class Fixture(unittest.TestCase):\n"
            "    def test_skipped(self): self.skipTest('case skipped')\n"
        )
        module_skip = "import unittest\nraise unittest.SkipTest('module skipped')\n"
        module_error = "raise RuntimeError('fixture setup failed')\n"
        healthy = (
            "import unittest\n"
            "class Fixture(unittest.TestCase):\n"
            "    def test_healthy(self): print('healthy fixture ran')\n"
        )
        cases = (
            ({}, 2, 'CI runner error: no tests selected\n'),
            ({'test_ci_selection_case_skip': skipped_case}, 2,
             'CI runner error: no selected tests completed\n'),
            ({'test_ci_selection_module_skip': module_skip}, 2,
             'CI runner error: no selected tests completed\n'),
            ({'test_ci_selection_module_error': module_error,
              'test_ci_selection_peer': healthy}, 1, 'FAILED (errors=1)\n'),
            ({'test_ci_selection_module_skip': module_skip,
              'test_ci_selection_peer': healthy}, 0, 'OK (skipped=1)\n'),
        )
        actual = '%d.%d' % ci.sys.version_info[:2]
        for modules, expected_exit, diagnostic in cases:
            with self.subTest(modules=tuple(modules)):
                owned = workspace(self)
                tests = owned / 'tests'
                tests.mkdir()
                for name, body in modules.items():
                    (tests / (name + '.py')).write_text(body, encoding='utf-8')
                    self.addCleanup(ci.sys.modules.pop, name, None)

                stdout, stderr = io.StringIO(), io.StringIO()
                with (
                    patch.object(ci, 'ROOT', owned),
                    patch.object(ci, 'test_workspace', return_value=owned),
                    patch.dict(ci.os.environ),
                    patch.object(ci.tempfile, 'tempdir', ci.tempfile.tempdir),
                    patch.object(ci.sys, 'path', list(ci.sys.path)),
                    patch.object(ci.sys, 'argv', ['ci_suite', '--execute', '--python', actual]),
                    patch.object(ci.subprocess, 'run') as self_check,
                    redirect_stdout(stdout),
                    redirect_stderr(stderr),
                ):
                    self_check.return_value.returncode = 0
                    self.assertEqual(ci.main(), expected_exit)

                self_check.assert_called_once()
                self.assertIn('Selected %d tests;' % len(modules), stdout.getvalue())
                self.assertEqual(stderr.getvalue().splitlines(keepends=True)[-1], diagnostic)
                self.assertEqual('healthy fixture ran' in stdout.getvalue(),
                                 'test_ci_selection_peer' in modules)
                if 'test_ci_selection_module_error' in modules:
                    self.assertEqual(stderr.getvalue().count('RuntimeError: fixture setup failed'), 1)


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


class CICompletionReportingTests(unittest.TestCase):
    def test_deadline_keeps_only_terminal_cases_in_completion_events(self):
        """Keep a case interrupted in cleanup visible as selected but unfinished."""
        import json
        from types import SimpleNamespace

        owned = workspace(self)
        tests = owned / 'tests'
        tests.mkdir()
        module = 'test_ci_completion_deadline_fixture'
        self.addCleanup(ci.sys.modules.pop, module, None)
        (tests / (module + '.py')).write_text(
            "import unittest\n"
            "class Fixture(unittest.TestCase):\n"
            "    def test_a(self): pass\n"
            "    def test_b(self): pass\n"
            "    def test_c(self):\n"
            "        self.addCleanup(self.interrupt_at_deadline)\n"
            "        with self.subTest(completed_body=True): pass\n"
            "    def interrupt_at_deadline(self):\n"
            "        raise KeyboardInterrupt('fixture deadline')\n",
            encoding='utf-8',
        )
        windows = SimpleNamespace(name='nt', environ=ci.os.environ.copy())
        stdout = io.StringIO()
        with (
            patch.object(ci, 'ROOT', owned),
            patch.object(ci, 'os', windows),
            patch.object(ci.subprocess, 'run', return_value=SimpleNamespace(returncode=0)),
            redirect_stdout(stdout),
            redirect_stderr(io.StringIO()),
        ):
            with self.assertRaisesRegex(KeyboardInterrupt, '^fixture deadline$'):
                ci.run_selected()

        prefix = 'CI_CASE_RESULT '
        events = [json.loads(line[len(prefix):]) for line in stdout.getvalue().splitlines()
                  if line.startswith(prefix)]
        selected = [f'{module}.Fixture.test_{case}' for case in 'abc']
        self.assertEqual([event['event'] for event in events], ['selected', 'completed', 'completed'])
        self.assertEqual(events[0]['selected_case_ids'], selected)
        completed = [event['case_id'] for event in events[1:]]
        self.assertEqual(completed, selected[:2])
        self.assertEqual([case for case in selected if case not in completed], selected[2:])


    def test_repeated_completion_keeps_case_ids_and_counts_unique(self):
        """Record each completed case only once even if its stop callback repeats."""
        import json
        from types import SimpleNamespace

        class Fixture(unittest.TestCase):
            def test_first(self):
                self.fail("fixture body must not run")

            def test_second(self):
                self.fail("fixture body must not run")

        first, second = Fixture("test_first"), Fixture("test_second")
        result = ci.CISelectionResult(io.StringIO(), descriptions=False, verbosity=0)
        stdout = io.StringIO()
        with patch.object(ci, "os", SimpleNamespace(name="nt")), redirect_stdout(stdout):
            for case in (first, second):
                result.startTest(case)
                result.addSuccess(case)
                result.stopTest(case)
            result.stopTest(Fixture("test_first"))

        prefix = "CI_CASE_RESULT "
        events = [json.loads(line[len(prefix):]) for line in stdout.getvalue().splitlines()
                  if line.startswith(prefix)]
        expected = [first.id(), second.id()]
        self.assertEqual(
            (result.testsRun, result.completed_case_ids, events),
            (len(expected), expected,
             [{"event": "completed", "case_id": case_id} for case_id in expected]),
        )


if __name__ == '__main__':
    unittest.main()
