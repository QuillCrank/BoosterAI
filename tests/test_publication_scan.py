"""Exercise the redacted, read-only publication scanner in real Python processes."""

from contextlib import ExitStack, redirect_stderr, redirect_stdout
import importlib.util
from io import BytesIO, StringIO
import json
import os
from pathlib import Path
import subprocess
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from repo_temp import workspace


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / 'scripts/publication_scan_91c4e6b2.py'
spec = importlib.util.spec_from_file_location('publication_scan', SCRIPT)
scanner = importlib.util.module_from_spec(spec)
spec.loader.exec_module(scanner)


class PublicationManifestChunkTests(unittest.TestCase):
    def test_exact_cap_and_first_excess_use_bounded_requests(self):
        """Keep each request bounded, including the one-byte final probe."""
        chunk_size = 64 * 1024
        limit = 4 * 1024 * 1024
        payload = b' ' * limit
        for excess in (b'', b' '):
            with (
                self.subTest(excess=bool(excess)),
                BytesIO(payload + excess) as stream,
                patch.object(stream, 'read', wraps=stream.read) as read,
            ):
                if excess:
                    with self.assertRaises(scanner.ScanError) as stopped:
                        scanner._read_manifest_bytes(stream)
                    self.assertEqual(stopped.exception.code, 'invalid_manifest')
                else:
                    self.assertEqual(scanner._read_manifest_bytes(stream), payload)
                requests = [item.args[0] for item in read.call_args_list]
                self.assertEqual(requests, [chunk_size] * 64 + [1])
                self.assertEqual(stream.tell(), limit + len(excess))


class PublicationScanTests(unittest.TestCase):
    def setUp(self):
        """Create a uniquely owned repository-local fixture and a synthetic old SHA."""
        self.directory = workspace(self)
        self.commit = 'a' * 40
        self.term = 'Private' + 'LanternExample'
        self.file = self.directory / 'sample.txt'
        self.file.write_text('general reusable text\n', encoding='utf-8')
        self.manifest = {'files': [self.file.name], 'private_terms': [self.term],
                         'old_commits': [self.commit]}

    def cli(self, manifest, *extra):
        """Invoke the real isolated CLI while sending private inputs only on stdin."""
        return subprocess.run([sys.executable, '-I', '-S', '-B', str(SCRIPT),
                               '--root', str(self.directory), *extra],
                              input=json.dumps(manifest), text=True, capture_output=True,
                              cwd=ROOT)

    def test_fragmented_manifest_is_complete_only_at_eof(self):
        """Validate all input chunks before inspecting any listed file."""
        body = json.dumps(self.manifest).encode()
        cases = (
            ((body[:7], body[7:], b''), 0, 'NO_MATCH_REVIEW_REQUIRED'),
            ((body, b'additional text', b''), 2, 'ERROR'),
        )
        for chunks, status, result in cases:
            with (
                self.subTest(status=status),
                patch.object(sys, 'stdin') as stdin,
                patch.object(scanner, 'scan_manifest', wraps=scanner.scan_manifest) as scan,
                redirect_stdout(StringIO()) as stdout,
                redirect_stderr(StringIO()) as stderr,
            ):
                stdin.buffer.read.side_effect = chunks
                self.assertEqual(scanner.main(['--root', str(self.directory)]), status)
                report = json.loads(stdout.getvalue())
                self.assertEqual(report['status'], result)
                self.assertEqual(stderr.getvalue(), '')
                self.assertEqual(stdin.buffer.read.call_count, len(chunks))
                if status == 0:
                    scan.assert_called_once_with(self.directory, self.manifest)
                else:
                    self.assertEqual(report['error'], 'invalid_manifest')
                    scan.assert_not_called()

    def test_partial_reads_include_the_last_byte_of_the_budget(self):
        """Reject the first excess byte while accepting EOF at the exact limit."""
        body = json.dumps(self.manifest).encode()
        limit = len(body) + 1
        for final, status in ((b'', 0), (b' ', 2)):
            with (
                self.subTest(status=status),
                patch.object(scanner, 'MAX_INPUT_BYTES', limit),
                patch.object(sys, 'stdin') as stdin,
                redirect_stdout(StringIO()) as stdout,
            ):
                stdin.buffer.read.side_effect = [body, b' ', final]
                self.assertEqual(scanner.main(['--root', str(self.directory)]), status)
                self.assertEqual([item.args[0] for item in stdin.buffer.read.call_args_list],
                                 [limit + 1, 2, 1])
                if status:
                    self.assertEqual(json.loads(stdout.getvalue())['error'], 'invalid_manifest')

    def test_unavailable_manifest_input_has_fixed_error(self):
        """Treat a missing binary stream or a non-byte read as an input error."""
        with (
            patch.object(sys, 'stdin', StringIO()),
            redirect_stdout(StringIO()) as stdout,
            redirect_stderr(StringIO()) as stderr,
        ):
            self.assertEqual(scanner.main(['--root', str(self.directory)]), 2)
            self.assertEqual(json.loads(stdout.getvalue())['error'], 'read_failed')
            self.assertEqual(stderr.getvalue(), '')
        with (
            patch.object(sys, 'stdin') as stdin,
            redirect_stdout(StringIO()) as stdout,
        ):
            stdin.buffer.read.return_value = None
            self.assertEqual(scanner.main(['--root', str(self.directory)]), 2)
            self.assertEqual(json.loads(stdout.getvalue())['error'], 'read_failed')

    def test_deep_json_returns_redacted_manifest_error(self):
        payload = '[' * 30000 + '0' + ']' * 30000
        self.assertLess(len(payload.encode('utf-8')), scanner.MAX_INPUT_BYTES)
        before = self.file.read_bytes()
        result = subprocess.run(
            [sys.executable, '-I', '-S', '-B', str(SCRIPT), '--root', str(self.directory)],
            input=payload, text=True, capture_output=True, cwd=ROOT)
        self.assertEqual(result.returncode, 2)
        self.assertEqual(result.stderr, '')
        self.assertEqual(json.loads(result.stdout), {
            'status': 'ERROR', 'error': 'invalid_manifest', 'privacy_proven': False})
        self.assertNotIn(str(self.directory), result.stdout)
        self.assertEqual(self.file.read_bytes(), before)

    def test_unavailable_caller_stdout_has_fixed_diagnostic(self):
        arguments = ['--root', str(self.directory)]
        clean = json.dumps(self.manifest).encode()
        finding = json.dumps(dict(self.manifest, private_terms=['general'])).encode()
        cases = ((arguments, clean), (arguments, finding), (arguments, b'{'), (['--help'], b''))
        modes = ('closed', 'missing', 'write-failure', 'flush-failure', 'short-write')
        for argv, raw in cases:
            for mode in modes:
                with (self.subTest(help=argv == ['--help'], mode=mode),
                      StringIO() as output, StringIO() as diagnostic, ExitStack() as stack):
                    if mode == 'closed':
                        output.close()
                    if mode in ('write-failure', 'flush-failure'):
                        operation = 'write' if mode == 'write-failure' else 'flush'
                        stack.enter_context(patch.object(output, operation, side_effect=OSError('fixture failure')))
                    if mode == 'short-write':
                        stack.enter_context(patch.object(output, 'write', return_value=0))
                    stdout = None if mode == 'missing' else output
                    stdin = stack.enter_context(patch.object(sys, 'stdin'))
                    stdin.buffer.read.side_effect = [raw, b'']
                    stack.enter_context(patch.object(sys, 'stdout', stdout))
                    stack.enter_context(patch.object(sys, 'stderr', diagnostic))
                    if argv == ['--help']:
                        with self.assertRaises(SystemExit) as raised:
                            scanner.main(argv)
                        stdin.buffer.read.assert_not_called()
                        if mode == 'missing':
                            self.assertEqual(raised.exception.code, 0)
                            self.assertIn('--root ROOT', diagnostic.getvalue())
                            continue
                        self.assertEqual(raised.exception.code, 2)
                    else:
                        self.assertEqual(scanner.main(argv), 2)
                    self.assertEqual(diagnostic.getvalue(), 'could not write publication scan output\n')
                    self.assertEqual(output.closed, mode == 'closed')

    def test_real_cli_clean_requires_manual_privacy_review(self):
        before = self.file.read_bytes()
        result = self.cli(self.manifest)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        outcome = json.loads(result.stdout)
        self.assertEqual(outcome['status'], 'NO_MATCH_REVIEW_REQUIRED')
        self.assertEqual(outcome['files_checked'], 1)
        self.assertEqual(outcome['private_terms_supplied'], 1)
        self.assertEqual(outcome['old_commits_supplied'], 1)
        self.assertFalse(outcome['privacy_proven'])
        self.assertEqual(self.file.read_bytes(), before)
        for private in (self.term, self.commit, self.file.name, str(self.directory)):
            self.assertNotIn(private, result.stdout + result.stderr)

    def test_detects_terms_commit_prefixes_credentials_and_personal_paths(self):
        token = 'gh' + 'p_' + 'R' * 40
        personal_path = 'C:' + '\\' + 'Users' + '\\' + 'FixtureOwner' + '\\' + 'data'
        contents = '\n'.join((self.term.swapcase(), self.commit[:9], token, personal_path))
        self.file.write_text(contents, encoding='utf-8')
        result = self.cli(self.manifest)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        data = json.loads(result.stdout)
        self.assertEqual(data['status'], 'FINDINGS')
        self.assertEqual({x['category'] for x in data['findings']},
                         {'private_term', 'old_commit', 'credential', 'personal_path'})
        self.assertTrue(all(x['file_index'] == 0 for x in data['findings']))
        for private in (self.term, self.commit, self.commit[:9], token, personal_path, self.file.name):
            self.assertNotIn(private, result.stdout + result.stderr)

    def test_casefold_equivalent_terms_share_comparisons_in_supplied_order(self):
        """Observe membership in folded search text after path validation."""
        comparisons = []

        class ObservedText(str):
            def __add__(self, suffix):
                return ObservedText(super().__add__(suffix))

            def casefold(self):
                return ObservedFolded(super().casefold())

        class ObservedFolded(str):
            def __contains__(self, term):
                comparisons.append(term)
                return super().__contains__(term)

        match = {'file_index': 0, 'category': 'private_term'}
        cases = (
            (['Stra\u00dfe', 'ALPHA', 'STRASSE', 'alpha', 'ZETA'],
             ['strasse', 'alpha', 'zeta'], []),
            (['Stra\u00dfe', 'STRASSE', 'SAMPLE.TXT\nGENERAL', 'sample.txt\nGeneral', 'unused'],
             ['strasse', 'sample.txt\ngeneral'], [match]),
            ([], [], []),
        )
        for terms, expected_comparisons, findings in cases:
            with self.subTest(term_count=len(terms), findings=bool(findings)):
                comparisons.clear()
                manifest = dict(self.manifest, files=[ObservedText(self.file.name)], private_terms=terms)
                result = scanner.scan_manifest(self.directory, manifest)
                self.assertEqual(result['private_terms_supplied'], len(terms))
                self.assertEqual(result['findings'], findings)
                self.assertEqual(comparisons, expected_comparisons)

    def test_filename_is_checked_and_never_echoed(self):
        private_name = self.term + '.txt'
        (self.directory / private_name).write_text('generic text', encoding='utf-8')
        result = self.cli(dict(self.manifest, files=[private_name]))
        self.assertEqual(result.returncode, 1)
        self.assertEqual(json.loads(result.stdout)['findings'],
                         [{'file_index': 0, 'category': 'private_term'}])
        self.assertNotIn(private_name, result.stdout + result.stderr)

    def test_sha256_containing_old_commit_prefix_is_not_misclassified(self):
        self.file.write_text('sha256: ' + self.commit + 'b' * 24, encoding='utf-8')
        result = self.cli(self.manifest)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(json.loads(result.stdout)['status'], 'NO_MATCH_REVIEW_REQUIRED')

    def test_old_commits_only_match_real_seven_or_more_hex_prefixes(self):
        for value, should_match in ((self.commit[:6], False), (self.commit[:7], True),
                                    (self.commit[:39], True), (self.commit, True),
                                    (self.commit[:7] + 'b', False)):
            with self.subTest(length=len(value), match=should_match):
                self.file.write_text('value ' + value + '\n', encoding='utf-8')
                result = self.cli(self.manifest)
                data = json.loads(result.stdout)
                self.assertEqual(any(x['category'] == 'old_commit' for x in data['findings']), should_match)

    def test_invalid_manifests_and_commit_ids_fail_closed(self):
        cases = ({}, {'files': [], 'private_terms': [], 'old_commits': []},
                 dict(self.manifest, old_commits=['a' * 39]),
                 dict(self.manifest, private_terms=['  ']),
                 dict(self.manifest, files=[self.file.name, self.file.name]),
                 dict(self.manifest, unexpected=True))
        for manifest in cases:
            with self.subTest(manifest_type=type(manifest).__name__):
                result = self.cli(manifest)
                self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                self.assertEqual(json.loads(result.stdout)['status'], 'ERROR')
                self.assertNotIn(self.file.name, result.stdout + result.stderr)

    def test_missing_and_unsafe_files_fail_closed_without_echoing_paths(self):
        for name, code in (('../outside-fixture.txt', 'unsafe_path'),
                           ('_boosterAI/private-fixture.txt', 'unsafe_path'),
                           ('nested/.git/config', 'unsafe_path'),
                           ('missing-fixture.txt', 'file_missing'),
                           (str(self.file), 'unsafe_path')):
            with self.subTest(code=code):
                result = self.cli(dict(self.manifest, files=[name]))
                self.assertEqual(result.returncode, 2)
                self.assertEqual(json.loads(result.stdout)['error'], code)
                self.assertNotIn(name, result.stdout + result.stderr)

    def test_non_utf8_and_hardlinks_fail_closed(self):
        self.file.write_bytes(b'\xff\xfe\xff')
        result = self.cli(self.manifest)
        self.assertEqual(json.loads(result.stdout)['error'], 'unsupported_encoding')
        self.file.write_text('generic', encoding='utf-8')
        alias = self.directory / 'hardlink.txt'
        alias.hardlink_to(self.file)
        result = self.cli(self.manifest)
        self.assertEqual(json.loads(result.stdout)['error'], 'unsafe_path')
        self.assertEqual(alias.read_text(encoding='utf-8'), 'generic')

    def test_incomplete_file_read_never_reports_no_match(self):
        """Reject a short read even when the ordinary file metadata stays the same."""
        original = self.file.read_bytes()
        with self.file.open('rb') as stream:
            read = stream.read
            with (patch.object(Path, 'open', return_value=stream),
                  patch.object(stream, 'read', side_effect=lambda _size: read(1)),
                  self.assertRaises(scanner.ScanError) as caught):
                scanner.scan_manifest(self.directory, self.manifest)
        self.assertEqual((caught.exception.code, caught.exception.index), ('file_changed', 0))
        self.assertEqual(self.file.read_bytes(), original)

    def test_growing_file_reads_only_the_opening_size_plus_one(self):
        """Bound the physical read while preserving both growth diagnostics."""
        opening = b'general reusable text\n'
        limit = len(opening) + 8
        for growth, reason in ((1, 'file_changed'), (9, 'file_too_large')):
            with self.subTest(reason=reason):
                self.file.write_bytes(opening)
                with self.file.open('rb', buffering=0) as stream:
                    read, open_file = stream.read, self.file.open

                    def grow_then_read(size):
                        with open_file('ab', buffering=0) as writer:
                            writer.write(b'x' * growth)
                        return read(size)

                    with (patch.object(scanner, 'MAX_FILE_BYTES', limit),
                          patch.object(Path, 'open', return_value=stream) as open_read,
                          patch.object(stream, 'read', side_effect=grow_then_read) as read_data,
                          self.assertRaises(scanner.ScanError) as caught):
                        scanner.scan_manifest(self.directory, self.manifest)
                    open_read.assert_called_once_with('rb', buffering=0)
                    read_data.assert_called_once_with(len(opening) + 1)
                self.assertEqual((caught.exception.code, caught.exception.index), (reason, 0))

    def test_access_denial_has_distinct_redacted_error(self):
        info = self.file.lstat()
        with patch.object(Path, 'open', side_effect=PermissionError('private-fixture-path')):
            with self.assertRaises(scanner.ScanError) as caught:
                scanner.read_checked(self.file, info, 0)
        self.assertEqual(caught.exception.code, 'access_denied')
        self.assertEqual(caught.exception.index, 0)
        self.assertNotIn('private-fixture-path', str(caught.exception))

    @unittest.skipUnless(sys.platform == 'win32', 'Windows junction test')
    def test_junction_inside_manifest_is_rejected_without_touching_target(self):
        target = self.directory / 'target'
        target.mkdir()
        marker = target / 'keep.txt'
        marker.write_text('preserve', encoding='utf-8')
        junction = self.directory / 'linked'
        made = subprocess.run(['cmd', '/c', 'mklink', '/J', str(junction), str(target)],
                              capture_output=True, text=True)
        self.assertEqual(made.returncode, 0, made.stdout + made.stderr)
        self.addCleanup(junction.rmdir)
        result = self.cli(dict(self.manifest, files=['linked/keep.txt']))
        self.assertEqual(json.loads(result.stdout)['error'], 'unsafe_path')
        self.assertEqual(marker.read_text(encoding='utf-8'), 'preserve')

    @unittest.skipUnless(sys.platform == 'win32', 'Windows junction test')
    def test_imported_scanner_rejects_junction_root_before_reading(self):
        target = self.directory / 'target-root'
        target.mkdir()
        marker = target / 'keep.txt'
        marker.write_text('preserve', encoding='utf-8')
        junction = self.directory / 'linked-root'
        made = subprocess.run(['cmd', '/c', 'mklink', '/J', str(junction), str(target)],
                              capture_output=True, text=True)
        self.assertEqual(made.returncode, 0, made.stdout + made.stderr)
        self.addCleanup(junction.rmdir)
        manifest = dict(self.manifest, files=['keep.txt'])
        with patch.object(scanner, 'read_checked', side_effect=AssertionError('unexpected read')) as read:
            with self.assertRaises(scanner.ScanError) as caught:
                scanner.scan_manifest(junction, manifest)
        self.assertEqual(caught.exception.code, 'unsafe_root')
        read.assert_not_called()
        self.assertEqual(marker.read_text(encoding='utf-8'), 'preserve')


class PublicationScanOpenedMetadataTests(unittest.TestCase):
    def test_opened_metadata_refuses_before_any_content_read(self):
        """Keep the indexed diagnostic and avoid reading mismatched opened metadata."""
        original = SimpleNamespace(st_mode=scanner.stat.S_IFREG, st_nlink=1,
                                   st_dev=1, st_ino=2, st_size=3, st_mtime_ns=17)
        manifest = json.dumps({'files': ['sample.txt'], 'private_terms': [],
                               'old_commits': []}).encode()
        cases = (
            ({'st_size': 2}, 'file_changed'),
            ({'st_size': 4}, 'file_changed'),
            ({'st_mtime_ns': 18}, 'file_changed'),
            ({'st_size': 5, 'st_mtime_ns': 18}, 'file_too_large'),
            ({'st_ino': 9, 'st_size': 5}, 'file_changed'),
        )
        for changes, reason in cases:
            with self.subTest(changes=changes):
                opened = SimpleNamespace(**(vars(original) | changes))
                path = MagicMock(spec=Path)
                stream = path.open.return_value.__enter__.return_value
                stream.fileno.return_value = 101
                stream.read.side_effect = AssertionError('unexpected content read')
                with (
                    patch.object(scanner, 'MAX_FILE_BYTES', 4),
                    patch.object(scanner, 'validated_root', return_value=ROOT),
                    patch.object(scanner, 'contained_file', return_value=(path, original)),
                    patch.object(scanner.os, 'fstat', return_value=opened) as fstat,
                    patch.object(sys, 'stdin') as stdin,
                    redirect_stdout(StringIO()) as stdout,
                    redirect_stderr(StringIO()) as stderr,
                ):
                    stdin.buffer.read.side_effect = [manifest, b'']
                    self.assertEqual(scanner.main(['--root', str(ROOT)]), 2)
                    self.assertEqual(stdout.getvalue(), json.dumps({
                        'error': reason, 'file_index': 0, 'privacy_proven': False,
                        'status': 'ERROR',
                    }, sort_keys=True) + '\n')
                    self.assertEqual(stderr.getvalue(), '')
                path.open.assert_called_once_with('rb', buffering=0)
                fstat.assert_called_once_with(101)
                stream.read.assert_not_called()
                path.lstat.assert_not_called()


class PublicationScanRootArgumentTests(unittest.TestCase):
    def assert_root_rejected_before_access(self, argv):
        with (
            patch.object(scanner, 'validated_root',
                         side_effect=AssertionError('unexpected root validation')) as validate,
            patch.object(sys, 'stdin') as stdin,
            redirect_stdout(StringIO()) as stdout,
            redirect_stderr(StringIO()) as stderr,
            self.assertRaises(SystemExit) as caught,
        ):
            stdin.buffer.read.side_effect = AssertionError('unexpected manifest read')
            scanner.main(argv)
        self.assertEqual(caught.exception.code, 2)
        validate.assert_not_called()
        stdin.buffer.read.assert_not_called()
        self.assertEqual(stdout.getvalue(), '')
        self.assertEqual(stderr.getvalue(), 'invalid arguments\n')

    def test_blank_root_is_rejected_before_access(self):
        for root in ('', ' \t ', '\u2003'):
            for argv in (['--root', root], ['--root=' + root]):
                with self.subTest(argv=argv):
                    self.assert_root_rejected_before_access(argv)

    def test_root_must_be_supplied_exactly_once(self):
        for argv in ([], ['--root', '.', '--root=private-second-root']):
            with self.subTest(argv=argv):
                self.assert_root_rejected_before_access(argv)

    def test_invalid_arguments_keep_exit_two_when_borrowed_stderr_cannot_flush(self):
        for module_name in (scanner.__name__, '__main__'):
            with (
                self.subTest(module_name=module_name),
                patch.object(scanner, '__name__', module_name),
                patch.object(scanner, 'validated_root', side_effect=AssertionError) as validate,
                patch.object(scanner, '_read_manifest_bytes', side_effect=AssertionError) as read,
                patch.object(scanner, 'scan_manifest', side_effect=AssertionError) as scan,
                redirect_stdout(StringIO()) as stdout,
                redirect_stderr(StringIO()) as stderr,
                patch.object(stderr, 'write', wraps=stderr.write) as write,
                patch.object(stderr, 'flush', side_effect=OSError('synthetic stderr flush failure')) as flush,
                self.assertRaises(SystemExit) as stopped,
            ):
                scanner.main(['--unexpected=sample'])
            self.assertEqual(stopped.exception.code, 2)
            self.assertEqual(stdout.getvalue(), '')
            self.assertEqual(stderr.getvalue(), 'invalid arguments\n')
            self.assertFalse(stderr.closed)
            write.assert_called_once_with('invalid arguments\n')
            flush.assert_called_once_with()
            validate.assert_not_called()
            read.assert_not_called()
            scan.assert_not_called()

    def test_nonblank_root_keeps_its_original_spelling(self):
        root = ' project folder'
        manifest = {'files': ['LICENSE'], 'private_terms': [], 'old_commits': []}
        report = {'findings': []}
        with (
            patch.object(scanner, 'validated_root', return_value=ROOT) as validate,
            patch.object(scanner, 'scan_manifest', return_value=report) as scan,
            patch.object(sys, 'stdin') as stdin,
            redirect_stdout(StringIO()) as stdout,
            redirect_stderr(StringIO()) as stderr,
        ):
            body = json.dumps(manifest).encode('utf-8')
            stdin.buffer.read.side_effect = [body, b'']
            self.assertEqual(scanner.main(['--root', root]), 0)
        validate.assert_called_once_with(root)
        self.assertEqual([item.args[0] for item in stdin.buffer.read.call_args_list],
                         [64 * 1024] * 2)
        scan.assert_called_once_with(ROOT, manifest)
        self.assertEqual(json.loads(stdout.getvalue()), report)
        self.assertEqual(stderr.getvalue(), '')


if __name__ == '__main__':
    unittest.main(verbosity=2)
