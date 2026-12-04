from contextlib import redirect_stderr, redirect_stdout
import importlib.util
from io import StringIO
import json
import os
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch

from repo_temp import workspace


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / 'scripts/find_directory.py'
spec = importlib.util.spec_from_file_location('find_directory', SCRIPT)
finder = importlib.util.module_from_spec(spec)
spec.loader.exec_module(finder)


class DirectoryFinderArgumentTests(unittest.TestCase):
    def test_interrupted_argument_selection_reports_incomplete_search(self):
        args = ['--name', 'SampleFolder', '--root', 'references']
        for phase in ('__init__', 'parse_known_args'):
            with (
                self.subTest(phase=phase),
                patch.object(finder.argparse.ArgumentParser, phase, side_effect=KeyboardInterrupt),
                patch.object(finder, 'find_named_directories', side_effect=AssertionError) as search,
                patch.object(finder, 'windows_local_drives', side_effect=AssertionError) as drives,
                redirect_stdout(StringIO()) as stdout,
                redirect_stderr(StringIO()) as stderr,
            ):
                self.assertEqual(finder.main(args), 130)
            self.assertEqual(stdout.getvalue(), '')
            self.assertEqual(json.loads(stderr.getvalue()),
                             {'error': 'search interrupted; results are incomplete'})
            search.assert_not_called()
            drives.assert_not_called()

    def test_attached_help_values_are_redacted_before_search(self):
        marker = 'SampleHelpValue'
        selected = ['--name', 'SampleFolder', '--root', 'absent-root']
        invalid_help = ': error: invalid help option. Use -h or --help.\n'
        unexpected = ': error: unrecognized arguments. Use --help for usage.\n'
        cases = (
            (['-h' + marker], 2, invalid_help),
            (['-h=' + marker], 2, invalid_help),
            (['-hh' + marker, '--help'], 2, invalid_help),
            (['--help='], 2, invalid_help),
            (['--hel=' + marker], 2, invalid_help),
            ([*selected, '--', '-h' + marker], 2, unexpected),
            (['--name', '-h' + marker], 2, 'argument --name: expected one argument\n'),
            (['-hh', '--help=' + marker], 0, ''),
            (['--hel', '-h' + marker], 0, ''),
        )
        for argv, code, diagnostic in cases:
            with (
                self.subTest(argv=argv),
                patch.object(finder, 'find_named_directories', side_effect=AssertionError) as search,
                patch.object(finder, 'windows_local_drives', side_effect=AssertionError) as drives,
                redirect_stdout(StringIO()) as stdout,
                redirect_stderr(StringIO()) as stderr,
            ):
                with self.assertRaises(SystemExit) as stopped:
                    finder.main(iter(argv))
                self.assertEqual(stopped.exception.code, code)
                search.assert_not_called()
                drives.assert_not_called()
                if code == 0:
                    self.assertIn('--root PATH', stdout.getvalue())
                    self.assertEqual(stderr.getvalue(), '')
                else:
                    self.assertEqual(stdout.getvalue(), '')
                    self.assertTrue(stderr.getvalue().endswith(diagnostic), stderr.getvalue())
                    self.assertNotIn(marker, stderr.getvalue())

    def test_unknown_arguments_are_redacted_before_search(self):
        """Reject extra arguments without printing them or inspecting roots."""
        value = 'SyntheticUnusedValue'
        selected = ['--name', 'SampleFolder', '--root', 'owned-root']
        option = '--synthetic-option'
        cases = (
            [*selected, option + '=' + value],
            [option, value, *selected],
            [*selected, value],
            [*selected, '--', value],
            [*selected, '--=' + value],
            [*selected, '--name', 'OtherFolder', option + '=' + value],
        )
        for args in cases:
            with (
                self.subTest(args=args),
                patch.object(finder, 'find_named_directories', side_effect=AssertionError) as search,
                patch.object(finder, 'windows_local_drives', side_effect=AssertionError) as drives,
                redirect_stdout(StringIO()) as stdout,
                redirect_stderr(StringIO()) as stderr,
            ):
                with self.assertRaises(SystemExit) as status:
                    finder.main(args)
            self.assertEqual(status.exception.code, 2)
            self.assertEqual(stdout.getvalue(), '')
            output = stderr.getvalue()
            self.assertTrue(output.splitlines()[-1].endswith(
                ': error: unrecognized arguments. Use --help for usage.'))
            self.assertNotIn(value, output)
            self.assertNotIn(option, output)
            search.assert_not_called()
            drives.assert_not_called()


    def test_abbreviated_scope_options_stop_before_drive_or_search(self):
        cases = (
            ['--nam', 'SampleFolder', '--root', 'synthetic-root'],
            ['--name', 'SampleFolder', '--roo=synthetic-root'],
            ['--name', 'SampleFolder', '--all-local'],
        )
        for arguments in cases:
            with (
                self.subTest(arguments=arguments),
                patch.object(finder, 'windows_local_drives', side_effect=AssertionError) as drives,
                patch.object(finder, 'find_named_directories', side_effect=AssertionError) as search,
                redirect_stdout(StringIO()) as stdout,
                redirect_stderr(StringIO()) as stderr,
                self.assertRaises(SystemExit) as stopped,
            ):
                finder.main(arguments)
            self.assertEqual(stopped.exception.code, 2)
            self.assertEqual(stdout.getvalue(), '')
            self.assertNotIn('synthetic-root', stderr.getvalue())
            drives.assert_not_called()
            search.assert_not_called()

    def test_full_all_local_option_dispatches_only_to_the_selected_handlers(self):
        roots = ['synthetic-drive']
        result = {'complete': True, 'matches': []}
        with (
            patch.object(finder, 'windows_local_drives', return_value=roots) as drives,
            patch.object(finder, 'find_named_directories', return_value=result) as search,
            redirect_stdout(StringIO()) as stdout,
            redirect_stderr(StringIO()) as stderr,
        ):
            self.assertEqual(finder.main(['--name=--help=literal', '--all-local-drives']), 1)
        drives.assert_called_once_with()
        search.assert_called_once_with(roots, '--help=literal')
        self.assertEqual(json.loads(stdout.getvalue()), {
            'name': '--help=literal', 'roots': roots, **result,
        })
        self.assertEqual(stderr.getvalue(), '')


class DirectoryFinderNameValidationTests(unittest.TestCase):
    def test_invalid_names_never_enumerate_drives(self):
        """Invalid literal names fail before the broad-scope OS lookup."""
        cases = ('', '.', '..', 'nested/folder', 'nested\\folder', '\0')
        for name in cases:
            with self.subTest(name=name):
                out, err = StringIO(), StringIO()
                with (
                    patch.object(finder, 'windows_local_drives', side_effect=AssertionError('drive enumeration called')) as drives,
                    patch.object(finder, 'find_named_directories',
                                 side_effect=AssertionError('traversal called')) as search,
                    redirect_stdout(out),
                    redirect_stderr(err),
                ):
                    self.assertEqual(finder.main(['--name', name, '--all-local-drives']), 2)
                drives.assert_not_called()
                search.assert_not_called()
                self.assertEqual(out.getvalue(), '')
                self.assertEqual(json.loads(err.getvalue()),
                                 {'error': 'name must be a single nonempty directory name'})


class DirectoryFinderRootValidationTests(unittest.TestCase):
    def test_empty_root_iterable_stops_before_inspection_or_scan(self):
        class EmptyIterable:
            def __iter__(self):
                return iter(())

            def __bool__(self):
                raise TypeError('root iterable has no truth value')

        for roots in (None, [], (), iter(()), (root for root in ()), EmptyIterable()):
            with (
                self.subTest(roots=roots),
                patch.object(finder.os.path, 'abspath', side_effect=AssertionError) as normalize,
                patch.object(finder.Path, 'lstat', side_effect=AssertionError) as inspect,
                patch.object(finder.os, 'scandir', side_effect=AssertionError) as scan,
            ):
                with self.assertRaisesRegex(ValueError, '^at least one search root is required$'):
                    finder.find_named_directories(roots, 'References')
                normalize.assert_not_called()
                inspect.assert_not_called()
                scan.assert_not_called()



class DirectoryFinderTests(unittest.TestCase):
    def setUp(self):
        self.root = workspace(self)

    def cli(self, *args):
        values=list(map(str,args))
        if '--name' not in values:values.extend(['--name','SampleFolder'])
        return subprocess.run([sys.executable, '-I', '-S', '-B', str(SCRIPT), *values],
                              cwd=ROOT, capture_output=True, text=True)

    def test_cli_finds_exact_names_case_insensitively_and_ignores_files(self):
        first = self.root / 'one/SampleFolder'
        second = self.root / 'two/sAmPlEfOlDeR'
        first.mkdir(parents=True)
        second.mkdir(parents=True)
        (self.root / 'SampleFolder').write_text('file, not folder', encoding='utf-8')
        (self.root / 'SampleFolder-old').mkdir()
        result = self.cli('--root', self.root, '--root', first)
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        data = json.loads(result.stdout)
        self.assertTrue(data['complete'])
        self.assertEqual({Path(p) for p in data['matches']}, {first, second})
        self.assertEqual(data['error_count'], 0)

    def test_no_match_and_missing_root_are_distinct(self):
        absent = self.cli('--root', self.root, '--name', 'SampleFolder')
        self.assertEqual(absent.returncode, 1, absent.stderr)
        self.assertTrue(json.loads(absent.stdout)['complete'])
        self.assertEqual(json.loads(absent.stdout)['matches'], [])
        missing = self.cli('--root', self.root / 'missing')
        self.assertEqual(missing.returncode, 2, missing.stderr)
        data = json.loads(missing.stdout)
        self.assertFalse(data['complete'])
        self.assertEqual(data['error_count'], 1)

    def test_invalid_name_cli_retains_fixed_diagnostic(self):
        """The real CLI refuses a nonliteral name without accessing a missing root."""
        result = self.cli('--root', self.root / 'absent', '--name', 'nested/folder')
        self.assertEqual((result.returncode, result.stdout), (2, ''))
        self.assertEqual(json.loads(result.stderr),
                         {'error': 'name must be a single nonempty directory name'})

    def test_invalid_directory_name_is_rejected(self):
        result = self.cli('--root', self.root, '--name', '../SampleFolder')
        self.assertEqual(result.returncode, 2)
        self.assertIn('single nonempty directory name', json.loads(result.stderr)['error'])

    def test_name_must_be_explicit(self):
        result = subprocess.run([sys.executable, '-I', '-S', '-B', str(SCRIPT), '--root', str(self.root)],
                                cwd=ROOT, capture_output=True, text=True)
        self.assertEqual(result.returncode, 2)
        self.assertIn('--name', result.stderr)

    def test_inaccessible_child_is_reported_as_incomplete(self):
        blocked = self.root / 'inaccessible'
        blocked.mkdir()
        original = finder.os.scandir

        def selective(path):
            if Path(path) == blocked:
                raise PermissionError('fixture permission failure')
            return original(path)

        with patch.object(finder.os, 'scandir', side_effect=selective):
            result = finder.find_named_directories([self.root], 'SampleFolder')
        self.assertFalse(result['complete'])
        self.assertEqual(result['error_count'], 1)
        self.assertEqual(Path(result['errors'][0]['path']), blocked)

    def test_junction_is_not_traversed_and_is_reported(self):
        search = self.root / 'search'
        target = self.root / 'target/SampleFolder'
        search.mkdir()
        target.mkdir(parents=True)
        link = search / 'junction'
        if os.name == 'nt':
            command = subprocess.run(['cmd', '/c', 'mklink', '/J', str(link), str(target.parent)],
                                     capture_output=True, text=True)
            self.assertEqual(command.returncode, 0, command.stdout + command.stderr)
            self.addCleanup(link.rmdir)
        else:
            link.symlink_to(target.parent, target_is_directory=True)
            self.addCleanup(link.unlink)
        result = self.cli('--root', search)
        self.assertEqual(result.returncode, 2, result.stderr + result.stdout)
        data = json.loads(result.stdout)
        self.assertEqual(data['matches'], [])
        self.assertEqual(data['skipped_links'], 1)
        self.assertFalse(data['complete'])
        rejected = self.cli('--root', link)
        self.assertEqual(rejected.returncode, 2)
        self.assertEqual(json.loads(rejected.stdout)['error_count'], 1)

    @unittest.skipUnless(os.name == 'nt', 'Windows drive enumeration only')
    def test_real_windows_drive_enumeration_without_scanning(self):
        drives = finder.windows_local_drives()
        self.assertTrue(drives)
        self.assertIn(ROOT.anchor.upper(), [d.upper() for d in drives])


class DirectoryFinderOutputContractTests(unittest.TestCase):
    def test_embedded_results_leave_buffering_to_caller(self):
        """Keep the legacy two writes and leave flushing to the caller."""
        for inherited in (False, True):
            destination = StringIO()
            original = destination if inherited else sys.__stdout__
            with (
                self.subTest(inherited=inherited),
                patch.object(sys, '__stdout__', original),
                patch.object(destination, 'write', wraps=destination.write) as writes,
                patch.object(destination, 'flush', side_effect=AssertionError) as flush,
                patch.object(finder, 'find_named_directories', return_value={'complete': True, 'matches': []}),
                redirect_stdout(destination),
                redirect_stderr(StringIO()) as stderr,
            ):
                self.assertEqual(finder.main(['--name', 'SampleFolder', '--root', 'references']), 1)
                self.assertFalse(destination.closed)
                self.assertEqual(stderr.getvalue(), '')
                self.assertEqual([call.args[0] for call in writes.call_args_list],
                                 [destination.getvalue().rstrip('\n'), '\n'])
                self.assertTrue(json.loads(destination.getvalue())['complete'])
                flush.assert_not_called()

    def test_embedded_help_leaves_buffering_to_caller(self):
        """Leave help buffering and stream ownership with the importing caller."""
        destination = StringIO()
        with (
            patch.object(sys, '__stdout__', destination),
            patch.object(destination, 'flush', side_effect=AssertionError) as flush,
            patch.object(finder, 'find_named_directories', side_effect=AssertionError) as search,
            redirect_stdout(destination),
            redirect_stderr(StringIO()) as stderr,
            self.assertRaises(SystemExit) as status,
        ):
            finder.main(['--help'])
        self.assertEqual(status.exception.code, 0)
        self.assertFalse(destination.closed)
        self.assertTrue(destination.getvalue().startswith('usage:'))
        self.assertEqual(stderr.getvalue(), '')
        flush.assert_not_called()
        search.assert_not_called()

    def test_standalone_help_without_stdout_uses_stderr(self):
        """Preserve argparse's default help fallback when stdout is absent."""
        destination = StringIO()
        with (
            patch.object(finder, '__name__', '__main__'),
            patch.object(sys, 'stdout', None),
            patch.object(finder, 'find_named_directories', side_effect=AssertionError) as search,
            redirect_stderr(destination),
            self.assertRaises(SystemExit) as status,
        ):
            finder.main(['--help'])
        self.assertEqual(status.exception.code, 0)
        self.assertTrue(destination.getvalue().startswith('usage:'))
        self.assertFalse(destination.closed)
        search.assert_not_called()

    def test_standalone_partial_output_reports_once_without_retry(self):
        """Simulate short and zero writes on borrowed help and result streams."""
        for kind, args in (
            ('help', ['--help']),
            ('results', ['--name', 'SampleFolder', '--root', 'references']),
        ):
            for limit in (3, 0):
                destination = StringIO()
                write_prefix = destination.write

                with (
                    self.subTest(kind=kind, limit=limit),
                    patch.object(finder, '__name__', '__main__'),
                    patch.object(finder, 'find_named_directories', return_value={'complete': True, 'matches': []}),
                    patch.object(destination, 'write', side_effect=lambda text: write_prefix(text[:limit])) as write,
                    patch.object(destination, 'flush', side_effect=AssertionError) as flush,
                    redirect_stdout(destination),
                    redirect_stderr(StringIO()) as stderr,
                ):
                    if kind == 'help':
                        with self.assertRaises(SystemExit) as status:
                            finder.main(args)
                        self.assertEqual(status.exception.code, 2)
                    else:
                        self.assertEqual(finder.main(args), 2)
                    self.assertFalse(destination.closed)
                    self.assertEqual(stderr.getvalue(), '{"error": "unable to write search '+kind+'"}\n')
                    write.assert_called_once()
                    self.assertGreater(len(write.call_args.args[0]), limit)
                    self.assertEqual(destination.getvalue(), write.call_args.args[0][:limit])
                    flush.assert_not_called()


if __name__ == '__main__':
    unittest.main(verbosity=2)
