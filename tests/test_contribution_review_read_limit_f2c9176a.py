"""Fixture-free tests of contribution review read bounds and JSON decoding."""

from contextlib import nullcontext, redirect_stderr, redirect_stdout
from io import BytesIO, StringIO
import json
from pathlib import Path, PureWindowsPath
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, Mock, call, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import contribution_preflight_5c294f8d as preflight

LIMIT = 65536
VIRTUAL_ROOT = Path('virtual-root')
INVALID = {
    'status': 'NOT_READY',
    'error': 'invalid_or_unavailable_input',
    'pr_status': 'NOT_RUN',
    'pr_created': False,
}
DENIED = {**INVALID, 'error': 'access_denied'}


class ContributionReviewReadLimitTest(unittest.TestCase):
    def review_path(self, size, stream=None):
        """Build file and descriptor metadata for a memory-only review."""
        path = Mock(spec_set=Path)
        path.stat.return_value = SimpleNamespace(st_size=size)
        if stream is not None:
            stream.fileno.return_value = 17
            path.open.return_value = nullcontext(stream)
        return path

    def run_review(self, path, *, opened_sizes=None):
        output = StringIO()
        errors = StringIO()
        with (
            patch.object(preflight, 'project_root', return_value=VIRTUAL_ROOT),
            patch.object(preflight, 'ordinary_file', return_value=path),
            patch.object(preflight.os, 'fstat', return_value=path.stat.return_value,
                         side_effect=None if opened_sizes is None else
                         [SimpleNamespace(st_size=size) for size in opened_sizes]),
            redirect_stdout(output),
            redirect_stderr(errors),
        ):
            status = preflight.main(['--root', '.', '--review', 'private-review.json'])
        self.assertEqual(errors.getvalue(), '')
        return status, json.JSONDecoder().decode(output.getvalue())

    def test_exact_byte_limit_accepts_utf8_with_bom(self):
        prefix = '{"note":"Caf\u00e9"}'.encode('utf-8-sig')
        payload = prefix + b' ' * (LIMIT - len(prefix))
        with BytesIO(payload) as buffer:
            stream = Mock(wraps=buffer)
            path = self.review_path(LIMIT, stream)

            status, result = self.run_review(path)

            path.open.assert_called_once_with('rb', buffering=0)
            self.assertEqual(stream.read.call_args_list, [call(LIMIT + 1), call(1)])
            self.assertEqual(buffer.tell(), LIMIT)
        self.assertEqual(status, 0)
        self.assertEqual(result['status'], 'NOT_READY')
        self.assertEqual(result['missing'], list(preflight.REQUIRED))
        self.assertIs(result['consent_verified'], False)
        self.assertIs(result['network_accessed'], False)
        self.assertIs(result['source_executed'], False)
        self.assertEqual(result['pr_status'], 'NOT_RUN')
        self.assertIs(result['pr_created'], False)

    def test_first_excess_after_stat_stops_before_decode_or_parse(self):
        class DecodeTripwire(bytearray):
            def decode(self, *args, **kwargs):
                raise AssertionError('review accumulator was decoded')

        payload = b'{}' + b' ' * (LIMIT + 30)
        with BytesIO(payload) as buffer:
            stream = Mock(wraps=buffer)
            path = self.review_path(LIMIT, stream)
            with (
                patch.object(preflight, 'bytearray', DecodeTripwire, create=True),
                patch.object(preflight.json, 'loads') as parse,
                patch.object(preflight, 'evaluate') as evaluate,
            ):
                self.assertEqual(self.run_review(path), (1, INVALID))
                with BytesIO(b'{}') as control:
                    control_path = self.review_path(2, Mock(wraps=control))
                    with self.assertRaisesRegex(AssertionError, '^review accumulator was decoded$'):
                        self.run_review(control_path)
            parse.assert_not_called()
            evaluate.assert_not_called()
            path.open.assert_called_once_with('rb', buffering=0)
            stream.read.assert_called_once_with(LIMIT + 1)
            self.assertEqual(buffer.tell(), LIMIT + 1)

    def test_short_positive_reads_fill_the_opening_size(self):
        stream = Mock()
        stream.read.side_effect = (b'{', b'}', b'')
        path = self.review_path(2, stream)

        status, result = self.run_review(path)

        self.assertEqual(status, 0)
        self.assertEqual(result['missing'], list(preflight.REQUIRED))
        self.assertEqual(stream.read.call_args_list, [call(3), call(2), call(1)])

    def test_review_size_mismatch_stops_before_parse_or_evaluation(self):
        cases = (
            ('opened-size-changed', (3,), (b'{}',), []),
            ('opened-over-limit', (LIMIT + 1,), (b'{}',), []),
            ('short-eof', (2, 2), (b'{', b''), [call(3), call(2)]),
            ('first-extra-byte', (2, 40), (b'{} ',), [call(3)]),
            ('closing-size-changed', (2, 3), (b'{}', b''), [call(3), call(1)]),
        )
        for name, sizes, chunks, reads in cases:
            with self.subTest(name=name):
                stream = Mock()
                stream.read.side_effect = chunks
                path = self.review_path(2, stream)
                with (
                    patch.object(preflight.json, 'loads', side_effect=AssertionError('unexpected JSON parse')) as parse,
                    patch.object(preflight, 'evaluate', side_effect=AssertionError('unexpected evaluation')) as evaluate,
                ):
                    self.assertEqual(self.run_review(path, opened_sizes=sizes), (1, INVALID))
                self.assertEqual(stream.read.call_args_list, reads)
                parse.assert_not_called()
                evaluate.assert_not_called()

    def test_early_stat_guard_does_not_open_large_file(self):
        path = self.review_path(LIMIT + 1)
        self.assertEqual(self.run_review(path), (1, INVALID))
        path.open.assert_not_called()

    def test_permission_errors_preserve_path_free_result(self):
        for failure in ('open', 'read'):
            with self.subTest(failure=failure):
                denied = PermissionError('private-review.json')
                stream = Mock()
                path = self.review_path(4, stream)
                if failure == 'open':
                    path.open.side_effect = denied
                else:
                    stream.read.side_effect = denied
                self.assertEqual(self.run_review(path), (1, DENIED))
                path.open.assert_called_once_with('rb', buffering=0)
                if failure == 'read':
                    stream.read.assert_called_once_with(5)
                else:
                    stream.read.assert_not_called()

    def test_rejects_duplicate_fields_and_non_utf8_without_input_echo(self):
        cases = (
            ('duplicate', b'{"details":{"note":1,"n\\u006fte":2}}'),
            ('utf16', '{}'.encode('utf-16')),
        )
        for name, payload in cases:
            with self.subTest(name=name), BytesIO(payload) as buffer:
                path = self.review_path(len(payload), Mock(wraps=buffer))
                self.assertEqual(self.run_review(path), (1, INVALID))
                path.open.assert_called_once_with('rb', buffering=0)

    def test_rejects_non_json_numbers_before_review_evaluation(self):
        for token in (b'NaN', b'Infinity', b'-Infinity'):
            payload = b'{"notes":[{"measurement":' + token + b'}]}'
            with self.subTest(token=token), BytesIO(payload) as buffer:
                path = self.review_path(len(payload), Mock(wraps=buffer))
                with patch.object(preflight, 'evaluate') as evaluate:
                    self.assertEqual(self.run_review(path), (1, INVALID))
                evaluate.assert_not_called()

    def test_accepts_quoted_literals_and_standard_numbers(self):
        payload = b'{"notes":["NaN","Infinity","-Infinity",-12.5,4e2]}'
        with BytesIO(payload) as buffer:
            path = self.review_path(len(payload), Mock(wraps=buffer))
            status, result = self.run_review(path)
        self.assertEqual(status, 0)
        self.assertEqual(result['missing'], list(preflight.REQUIRED))
        self.assertEqual(result['invalid'], [])
        self.assertEqual(result['pr_status'], 'NOT_RUN')

    def test_windows_device_names_stop_before_path_join_or_access(self):
        """Refuse reserved Windows names with only lexical path handling."""
        spellings = (
            'CON', 'prn.json', 'NuL.txt', 'AUX', 'CONIN$.json', 'CONOUT$',
            r'folder\COM1.json', 'folder/LPT9.data', 'COM\u00b9.json',
            'LPT\u00b2.archive', 'COM\u00b3 .txt', 'folder/NUL ./sample.json',
        )
        for spelling in spellings:
            root = MagicMock(spec=Path)
            root.__truediv__.side_effect = AssertionError('unexpected project path join')
            with (
                self.subTest(spelling=spelling),
                patch.object(preflight, 'Path', PureWindowsPath),
                patch.object(preflight, 'project_root', return_value=root),
                patch.object(Path, 'lstat', side_effect=AssertionError) as metadata,
                patch.object(Path, 'stat', side_effect=AssertionError) as stat,
                patch.object(Path, 'resolve', side_effect=AssertionError) as resolve,
                patch.object(Path, 'open', side_effect=AssertionError) as open_path,
                patch.object(preflight, '_read_review_bytes', side_effect=AssertionError) as read,
                patch.object(preflight, 'evaluate', side_effect=AssertionError) as evaluate,
                redirect_stdout(StringIO()) as stdout,
                redirect_stderr(StringIO()) as stderr,
            ):
                with self.assertRaisesRegex(ValueError, '^invalid_path$'):
                    preflight.ordinary_file(root, spelling)
                self.assertEqual(preflight.main(['--root', '.', '--review', spelling]), 1)
                self.assertEqual(json.loads(stdout.getvalue()), INVALID)
                self.assertEqual(stderr.getvalue(), '')
                root.__truediv__.assert_not_called()
                for guard in (metadata, stat, resolve, open_path, read, evaluate):
                    guard.assert_not_called()

    def test_windows_drive_less_rooted_review_stops_before_path_join(self):
        """Refuse drive-less rooted review names without touching a target."""
        for spelling in (r'\neutral\review.json', '/neutral/review.json'):
            root = MagicMock(spec=Path)
            root.__truediv__.side_effect = AssertionError('unexpected project path join')
            with (
                self.subTest(spelling=spelling),
                patch.object(preflight, 'Path', PureWindowsPath),
                patch.object(preflight, 'project_root', return_value=root),
                patch.object(Path, 'lstat', side_effect=AssertionError) as metadata,
                patch.object(Path, 'stat', side_effect=AssertionError) as stat,
                patch.object(Path, 'resolve', side_effect=AssertionError) as resolve,
                patch.object(Path, 'open', side_effect=AssertionError) as open_path,
                patch.object(preflight, '_read_review_bytes', side_effect=AssertionError) as read,
                patch.object(preflight, 'evaluate', side_effect=AssertionError) as evaluate,
                redirect_stdout(StringIO()) as stdout,
                redirect_stderr(StringIO()) as stderr,
            ):
                with self.assertRaisesRegex(ValueError, '^invalid_path$'):
                    preflight.ordinary_file(root, spelling)
                self.assertEqual(preflight.main(['--root', '.', '--review', spelling]), 1)
                self.assertEqual(json.loads(stdout.getvalue()), INVALID)
                self.assertEqual(stderr.getvalue(), '')
                root.__truediv__.assert_not_called()
                for guard in (metadata, stat, resolve, open_path, read, evaluate):
                    guard.assert_not_called()

    def test_repeated_path_selectors_stop_before_resolving_paths(self):
        """Keep ambiguous roots and review paths out of the preflight reader."""
        for flag in ('--root', '--review'):
            output, errors = StringIO(), StringIO()
            with (
                self.subTest(flag=flag),
                patch.object(preflight, 'project_root') as root,
                redirect_stdout(output),
                redirect_stderr(errors),
                self.assertRaises(SystemExit) as exit_status,
            ):
                preflight.main([flag, 'first-selector', flag + '=second-selector'])
            root.assert_not_called()
            self.assertEqual(exit_status.exception.code, 2)
            self.assertEqual(output.getvalue(), '')
            self.assertEqual(errors.getvalue(), 'invalid arguments; no contribution was evaluated\n')


if __name__ == '__main__':
    unittest.main()
