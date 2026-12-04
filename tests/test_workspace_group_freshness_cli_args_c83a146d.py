"""Check freshness CLI arguments and exit codes without opening an index."""

from contextlib import redirect_stderr, redirect_stdout
import importlib.util
import io
import json
from pathlib import Path
import stat
from types import SimpleNamespace
import unittest
from unittest.mock import ANY, call, patch


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / 'scripts' / 'project_index_freshness_a62e9d47.py'
SPEC = importlib.util.spec_from_file_location('freshness_cli_args', SCRIPT)
FRESHNESS = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(FRESHNESS)


class FreshnessCliArgumentTest(unittest.TestCase):
    def invoke_parser(self, argv):
        with (
            patch.object(FRESHNESS, 'check_freshness',
                         side_effect=AssertionError('unexpected freshness comparison')) as check,
            redirect_stdout(io.StringIO()) as stdout,
            patch.object(stdout, 'flush') as flush,
            redirect_stderr(io.StringIO()) as stderr,
            self.assertRaises(SystemExit) as exit_info,
        ):
            FRESHNESS.main(argv)
        check.assert_not_called()
        flush.assert_not_called()
        self.assertFalse(stdout.closed)
        return exit_info.exception.code, stdout.getvalue(), stderr.getvalue()

    def test_standalone_detects_incomplete_output_without_retry_or_close(self):
        """Check result and help delivery with controlled borrowed streams."""
        class BorrowedOutput(io.StringIO):
            def __init__(self, mode):
                super().__init__()
                self.mode = mode
                self.writes = []
                self.flushes = 0

            def write(self, text):
                self.writes.append(text)
                if self.mode == 'write_failure':
                    raise OSError('controlled write failure')
                if self.mode == 'zero':
                    return 0
                if self.mode == 'short':
                    text = text[:-1]
                return super().write(text)

            def flush(self):
                self.flushes += 1
                if self.mode == 'flush_failure':
                    raise ValueError('controlled flush failure')

        diagnostic = '{"status": "ERROR", "error": "output_unavailable"}\n'
        report = {'status': 'STALE'}
        result_args = ['--root', '.', '--path', 'sample.txt', '--require-current']
        for argv in (['--help'], result_args):
            for mode in ('zero', 'short', 'write_failure', 'flush_failure'):
                with self.subTest(help=argv == ['--help'], mode=mode):
                    stdout, stderr = BorrowedOutput(mode), io.StringIO()
                    with (
                        patch.object(FRESHNESS, '__name__', '__main__'),
                        patch.object(FRESHNESS, 'check_freshness', return_value=report) as check,
                        redirect_stdout(stdout), redirect_stderr(stderr),
                        patch.object(stderr, 'write', wraps=stderr.write) as write_error,
                    ):
                        if argv == ['--help']:
                            with self.assertRaises(SystemExit) as exit_info:
                                FRESHNESS.main(argv)
                            self.assertEqual(exit_info.exception.code, 1)
                            check.assert_not_called()
                        else:
                            self.assertEqual(FRESHNESS.main(argv), 1)
                            check.assert_called_once_with('.', 'sample.txt')
                    self.assertEqual(len(stdout.writes), 1)
                    offered = stdout.writes[0]
                    self.assertTrue(offered.endswith('\n'))
                    stored = {'short': offered[:-1], 'flush_failure': offered}.get(mode, '')
                    self.assertEqual(stdout.getvalue(), stored)
                    self.assertEqual(stdout.flushes, int(mode == 'flush_failure'))
                    self.assertFalse(stdout.closed)
                    write_error.assert_called_once_with(diagnostic)
                    self.assertEqual(stderr.getvalue(), diagnostic)


    def test_standalone_checks_borrowed_stderr_help_fallback(self):
        _, help_text, _ = self.invoke_parser(['--help'])
        cases = (
            ('complete', None, None, None, 0, 1),
            ('zero', 0, None, None, 1, 0),
            ('short', 5, None, None, 1, 0),
            ('write_failure', 0, OSError('controlled write error'), None, 1, 0),
            ('flush_failure', None, None, ValueError('controlled flush error'), 1, 1),
        )
        for label, limit, write_error, flush_error, code, flushes in cases:
            with self.subTest(label=label), io.StringIO() as errors:
                store = errors.write

                def write_prefix(text):
                    if write_error is not None:
                        raise write_error
                    return store(text[:limit])

                with (
                    patch.object(FRESHNESS, '__name__', '__main__'),
                    redirect_stdout(None), redirect_stderr(errors),
                    patch.object(errors, 'write', side_effect=write_prefix) as write,
                    patch.object(errors, 'flush', side_effect=flush_error) as flush,
                    patch.object(FRESHNESS, 'check_freshness', side_effect=AssertionError) as compare,
                    self.assertRaises(SystemExit) as caught,
                ):
                    FRESHNESS.main(['--help'])
                self.assertEqual(caught.exception.code, code)
                self.assertEqual(errors.getvalue(), help_text[:limit])
                self.assertFalse(errors.closed)
                write.assert_called_once_with(help_text)
                self.assertEqual(flush.call_count, flushes)
                compare.assert_not_called()

    def test_help_preserves_imported_and_explicit_file_delivery(self):
        _, help_text, _ = self.invoke_parser(['--help'])
        with (
            patch.object(FRESHNESS, 'check_freshness', side_effect=AssertionError) as compare,
            redirect_stdout(None), redirect_stderr(io.StringIO()) as errors,
            patch.object(errors, 'flush') as flush_error,
            self.assertRaises(SystemExit) as caught,
        ):
            FRESHNESS.main(['--help'])
        self.assertEqual(caught.exception.code, 0)
        self.assertEqual(errors.getvalue(), help_text)
        flush_error.assert_not_called()
        compare.assert_not_called()
        self.assertFalse(errors.closed)

        parser = FRESHNESS._FreshnessArgumentParser(prog='freshness')
        with (
            patch.object(FRESHNESS, '__name__', '__main__'),
            redirect_stdout(None), redirect_stderr(io.StringIO()) as errors,
            io.StringIO() as output,
            patch.object(output, 'flush') as flush_output,
        ):
            parser.print_help(file=output)
            self.assertEqual(output.getvalue(), parser.format_help())
            self.assertEqual(errors.getvalue(), '')
            flush_output.assert_not_called()
            self.assertFalse(output.closed)

    def test_standalone_malformed_arguments_keep_exit_two_with_closed_borrowed_stderr(self):
        argv_cases = (
            [],
            ['--root', 'absent-root', '--path', 'inert-source.txt', '--unexpected=sample'],
        )
        for name, error in (('__main__', SystemExit), (FRESHNESS.__name__, ValueError)):
            for argv in argv_cases:
                with self.subTest(module_name=name, argv=argv):
                    errors = io.StringIO()
                    errors.close()
                    with (
                        patch.object(FRESHNESS, '__name__', name),
                        redirect_stdout(io.StringIO()) as stdout, redirect_stderr(errors),
                        patch.object(errors, 'write', wraps=errors.write) as write,
                        patch.object(errors, 'close', wraps=errors.close) as close,
                        patch.object(FRESHNESS.argparse.ArgumentParser, 'error', autospec=True,
                                     side_effect=FRESHNESS.argparse.ArgumentParser.error) as native_error,
                        patch.object(FRESHNESS, 'check_freshness', side_effect=AssertionError) as compare,
                        self.assertRaises(error) as caught,
                    ):
                        FRESHNESS.main(argv)
                    if error is SystemExit:
                        self.assertEqual(caught.exception.code, 2)
                        write.assert_not_called()
                        native_error.assert_not_called()
                    else:
                        native_error.assert_called_once_with(ANY, 'invalid arguments. Use --help for usage.')
                    self.assertEqual(stdout.getvalue(), '')
                    self.assertTrue(errors.closed)
                    close.assert_not_called()
                    compare.assert_not_called()

    def test_standalone_distinguishes_secondary_diagnostic_value_errors(self):
        """Preserve the primary exit only if the diagnostic stream closed."""
        _, help_text, _ = self.invoke_parser(['--help'])
        diagnostic = '{"status": "ERROR", "error": "output_unavailable"}\n'
        for closes in (True, False):
            unrelated = ValueError('controlled diagnostic failure')
            with self.subTest(closes=closes), io.StringIO() as output, io.StringIO() as errors:
                close_errors = errors.close

                def fail_diagnostic(_message):
                    if closes:
                        close_errors()
                    raise unrelated

                with (
                    patch.object(FRESHNESS, '__name__', '__main__'),
                    patch.object(FRESHNESS, 'check_freshness', side_effect=AssertionError) as compare,
                    patch.object(output, 'write', return_value=0) as primary,
                    patch.object(output, 'flush') as primary_flush,
                    patch.object(output, 'close') as primary_close,
                    patch.object(errors, 'write', side_effect=fail_diagnostic) as secondary,
                    patch.object(errors, 'flush') as secondary_flush,
                    patch.object(errors, 'close') as secondary_close,
                    redirect_stdout(output), redirect_stderr(errors),
                    self.assertRaises(SystemExit if closes else ValueError) as caught,
                ):
                    FRESHNESS.main(['--help'])
                if closes:
                    self.assertEqual(caught.exception.code, 1)
                else:
                    self.assertIs(caught.exception, unrelated)
                primary.assert_called_once_with(help_text)
                secondary.assert_called_once_with(diagnostic)
                self.assertFalse(output.closed)
                self.assertEqual(output.getvalue(), '')
                self.assertEqual(errors.closed, closes)
                if not closes:
                    self.assertEqual(errors.getvalue(), '')
                for unused in (compare, primary_flush, primary_close, secondary_flush, secondary_close):
                    unused.assert_not_called()

    def test_unknown_arguments_are_not_echoed(self):
        unknown = '--fictional-option'
        value = 'synthetic-argument-value'
        code, stdout, stderr = self.invoke_parser([
            '--root', '.', '--path', '_partials/README.md', unknown, value,
        ])
        self.assertEqual(code, 2)
        self.assertEqual(stdout, '')
        self.assertTrue(stderr.rstrip().endswith('invalid arguments. Use --help for usage.'))
        self.assertFalse(unknown in stderr or value in stderr)

    def test_help_is_printed_to_stdout(self):
        code, stdout, stderr = self.invoke_parser(['--help'])
        self.assertEqual(code, 0)
        self.assertEqual(stderr, '')
        self.assertIn('--root', stdout)
        self.assertIn('--path', stdout)
        self.assertIn('--require-current', stdout)

    def test_repeated_root_is_rejected_before_comparison(self):
        base = ['--root', '.', '--path', '_partials/README.md',
                '--path', '_boosterAI/_partials/README.md']
        for extra in (['--root', '.'], ['--root', 'other-root'], ['--root=other-root']):
            with self.subTest(extra=extra):
                code, stdout, stderr = self.invoke_parser(base + extra)
                self.assertEqual(code, 2)
                self.assertEqual(stdout, '')
                self.assertTrue(stderr.rstrip().endswith('invalid arguments. Use --help for usage.'))
                self.assertNotIn('other-root', stderr)


    def test_empty_root_is_rejected_before_comparison(self):
        for root in (['--root='], ['--root', '']):
            with self.subTest(root=root):
                code, stdout, stderr = self.invoke_parser(root + ['--path', '_partials/README.md'])
                self.assertEqual(code, 2)
                self.assertEqual(stdout, '')
                self.assertTrue(stderr.rstrip().endswith('invalid arguments. Use --help for usage.'))

    def test_whitespace_only_root_is_rejected_before_comparison(self):
        path_arg = ['--path', '_partials/README.md']
        _, _, usage = self.invoke_parser(['--root='] + path_arg)
        for root in (['--root= '], ['--root', '\t'], ['--root= \t '], ['--root', '\u2003']):
            with self.subTest(root=root):
                self.assertEqual(self.invoke_parser(root + path_arg), (2, '', usage))

    def test_require_current_rejects_an_explicit_value_before_comparison(self):
        value = 'synthetic-argument-value'
        code, stdout, stderr = self.invoke_parser([
            '--root', '.', '--path', '_partials/README.md', f'--require-current={value}',
        ])
        self.assertEqual(code, 2)
        self.assertEqual(stdout, '')
        self.assertTrue(stderr.rstrip().endswith('invalid arguments. Use --help for usage.'))
        self.assertNotIn(value, stderr)

    def compare(self, paths, strict, *, root='.', report=None, error=None):
        argv = ['--root', root]
        for path in paths:
            argv.extend(['--path', path])
        if strict:
            argv.append('--require-current')
        with (
            patch.object(FRESHNESS, 'check_freshness', return_value=report, side_effect=error) as check,
            redirect_stdout(io.StringIO()) as stdout,
            patch.object(stdout, 'flush') as flush,
            redirect_stderr(io.StringIO()) as stderr,
        ):
            code = FRESHNESS.main(argv)
        check.assert_called_once_with(root, *paths)
        flush.assert_not_called()
        self.assertFalse(stdout.closed)
        self.assertEqual(stderr.getvalue(), '')
        return code, stdout.getvalue()

    def test_nonblank_root_is_forwarded_verbatim(self):
        root = ' synthetic-root \t'
        path = '_partials/README.md'
        report = {'status': 'CURRENT', 'scope': 'selected_index_entry', 'path': path}
        self.assertEqual(self.compare([path], False, root=root, report=report),
                         (0, json.dumps(report) + '\n'))

    def test_require_current_single_entry_keeps_the_report(self):
        path = '_partials/README.md'
        for status, strict_exit in (('CURRENT', 0), ('STALE', 3)):
            report = {'status': status, 'scope': 'selected_index_entry', 'path': path}
            for strict, expected in ((False, 0), (True, strict_exit)):
                with self.subTest(status=status, strict=strict):
                    self.assertEqual(self.compare([path], strict, report=report),
                                     (expected, json.dumps(report) + '\n'))

    def test_require_current_uses_aggregate_status_and_keeps_ordered_entries(self):
        current_path = '_partials/README.md'
        other_path = '_boosterAI/_partials/README.md'
        for status, strict_exit in (('CURRENT', 0), ('STALE', 3)):
            report = {'status': status, 'scope': 'selected_index_entries', 'entries': [
                {'status': status, 'scope': 'selected_index_entry', 'path': other_path},
                {'status': 'CURRENT', 'scope': 'selected_index_entry', 'path': current_path},
            ]}
            for strict, expected in ((False, 0), (True, strict_exit)):
                with self.subTest(status=status, strict=strict):
                    self.assertEqual(self.compare([current_path, other_path], strict, report=report),
                                     (expected, json.dumps(report) + '\n'))

    def test_source_change_after_digest_aborts_the_batch(self):
        base = Path('synthetic-root')
        first = '_boosterAI/records/alpha.txt'
        second = '_boosterAI/records/beta.txt'
        fingerprint = {'size': 16, 'sha256': '0' * 64}
        entries = [{'path': path, **fingerprint} for path in (first, second)]
        state = ({'entries': entries}, b'index snapshot', None)
        first_identity = (1, 2, 16, 5)
        second_identity = (1, 3, 16, 5)
        original = SimpleNamespace(st_dev=1, st_ino=2, st_size=16, st_mtime_ns=5,
                                   st_mode=stat.S_IFREG, st_nlink=1)
        for field in ('st_ino', 'st_mtime_ns'):
            with (
                self.subTest(field=field),
                patch.object(FRESHNESS, 'repository_root', return_value=base),
                patch.object(FRESHNESS, 'project_index_state', return_value=state) as read_index,
                patch.object(FRESHNESS, 'project_index_read_file', side_effect=[
                    (fingerprint, None, first_identity), (fingerprint, None, second_identity),
                ]) as read_source,
                patch.object(FRESHNESS, 'safe') as selected_path,
                redirect_stdout(io.StringIO()) as stdout,
                redirect_stderr(io.StringIO()) as stderr,
            ):
                changed = SimpleNamespace(**vars(original))
                setattr(changed, field, getattr(original, field) + 100)
                selected_path.return_value.lstat.return_value = changed
                code = FRESHNESS.main(['--root', '.', '--path', second, '--path', first,
                                       '--require-current'])
                self.assertEqual(code, 1)
                self.assertEqual(json.loads(stdout.getvalue()), {
                    'status': 'ERROR', 'error': 'index_or_source_unavailable',
                })
                self.assertEqual(stderr.getvalue(), '')
                self.assertEqual(read_index.call_args_list, [call(base), call(base)])
                self.assertEqual(read_source.call_args_list, [call(base, first), call(base, second)])
                selected_path.assert_called_once_with(base, first)

    def test_late_index_identity_change_aborts_after_source_recheck(self):
        base = Path('synthetic-root')
        path = '_boosterAI/observed-result.txt'
        fingerprint = {'size': 16, 'sha256': '0' * 64}
        source_identity = (1, 2, 16, 5)
        original_index = (1, 3, 64, 7)
        state = ({'entries': [{'path': path, **fingerprint}]}, b'index snapshot', original_index)
        source = SimpleNamespace(st_dev=1, st_ino=2, st_size=16, st_mtime_ns=5,
                                 st_mode=stat.S_IFREG, st_nlink=1)
        replaced = SimpleNamespace(st_dev=1, st_ino=4, st_size=64, st_mtime_ns=7,
                                   st_mode=stat.S_IFREG, st_nlink=1)
        for late_index in (replaced, FileNotFoundError()):
            with (
                self.subTest(late_index=late_index),
                patch.object(FRESHNESS, 'repository_root', return_value=base),
                patch.object(FRESHNESS, 'project_index_state', return_value=state) as read_index,
                patch.object(FRESHNESS, 'project_index_read_file',
                             return_value=(fingerprint, None, source_identity)),
                patch.object(FRESHNESS, 'safe') as observed_path,
                redirect_stdout(io.StringIO()) as stdout,
                redirect_stderr(io.StringIO()) as stderr,
            ):
                observed_path.return_value.lstat.side_effect = [source, late_index]
                code = FRESHNESS.main(['--root', '.', '--path', path, '--require-current'])
                self.assertEqual(code, 1)
                self.assertEqual(json.loads(stdout.getvalue()), {'status': 'ERROR', 'error': 'index_changed'})
                self.assertEqual(stderr.getvalue(), '')
                self.assertEqual(read_index.call_args_list, [call(base), call(base)])
                self.assertEqual(observed_path.call_args_list, [
                    call(base, path), call(base, FRESHNESS.PROJECT_INDEX_PATH),
                ])

    def test_interrupted_comparison_reports_no_result(self):
        root = 'synthetic-root'
        path = '_boosterAI/experience/observation.txt'
        diagnostic = json.dumps({'status': 'ERROR', 'error': 'comparison_interrupted'}) + '\n'
        closed = io.StringIO()
        closed.close()
        with io.StringIO() as available:
            for mode, stream in (('absent', None), ('closed', closed), ('available', available)):
                with (
                    self.subTest(stderr=mode),
                    patch.object(FRESHNESS, 'check_freshness',
                                 side_effect=KeyboardInterrupt('synthetic-interruption')) as compare,
                    redirect_stdout(io.StringIO()) as stdout,
                    redirect_stderr(stream),
                ):
                    code = FRESHNESS.main(['--root', root, '--path', path, '--require-current'])
                compare.assert_called_once_with(root, path)
                self.assertEqual(code, 130)
                self.assertEqual(stdout.getvalue(), '')
            self.assertFalse(available.closed)
            self.assertEqual(available.getvalue(), diagnostic)
        self.assertTrue(closed.closed)

    def test_require_current_preserves_incomplete_comparison_errors(self):
        marker = 'synthetic-source-detail'
        for error, code in ((FRESHNESS.FreshnessError('path_not_indexed'), 'path_not_indexed'),
                            (PermissionError(marker), 'access_denied'),
                            (OSError(marker), 'index_or_source_unavailable')):
            expected = json.dumps({'status': 'ERROR', 'error': code}) + '\n'
            for strict in (False, True):
                with self.subTest(code=code, strict=strict):
                    self.assertEqual(self.compare(['_partials/README.md'], strict, error=error),
                                     (1, expected))


if __name__ == '__main__':
    unittest.main()
