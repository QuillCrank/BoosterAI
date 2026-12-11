from contextlib import redirect_stderr, redirect_stdout
import copy
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import runpy
import shutil
import stat
import subprocess
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import call, patch
from repo_temp import workspace

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('booster', ROOT / 'scripts/booster.py')
b = importlib.util.module_from_spec(spec)
spec.loader.exec_module(b)


class RuntimeCheckLiteralOptionTests(unittest.TestCase):
    def test_attached_double_dash_uses_normal_runtime_diagnostics(self):
        command = [sys.executable, '-I', '-S', '-B', str(ROOT / 'scripts/booster.py'),
                   'runtime-check']
        error = {'error': 'version must be a stable numeric major.minor or major.minor.patch'}
        cases = (
            ('--language=python', '--requested-version=--'),
            ('--language=dotnet', '--observed-version=--'),
            ('--language=python', '--requested-version=--', '--requested-version=--'),
        )
        for arguments in cases:
            with self.subTest(arguments=arguments):
                result = subprocess.run([*command, *arguments], cwd=ROOT,
                                        capture_output=True, check=False)
                self.assertEqual(result.returncode, 1)
                self.assertEqual(result.stderr, b'')
                self.assertEqual(json.loads(result.stdout), error)
        result = subprocess.run([*command, '--language=--', '--help'], cwd=ROOT,
                                capture_output=True, check=False)
        self.assertEqual(result.returncode, 2)
        self.assertEqual(result.stdout, b'')
        self.assertTrue(any(message in result.stderr
                            for message in (b'invalid choice', b'invalid arguments')))


class RuntimeCheckPackageIdentityTests(unittest.TestCase):
    def test_reports_matching_package_identity_without_writes(self):
        owned = workspace(self)
        source = ROOT / 'scripts/booster.py'
        entry = owned / 'plugin/runtime/scripts/booster.py'
        entry.parent.mkdir(parents=True)
        entry.write_bytes(source.read_bytes())
        descriptor = owned / 'plugin/.codex-plugin/plugin.json'
        descriptor.parent.mkdir()
        descriptor.write_text('{"name": "booster-ai", "version": "0.2.999"}', encoding='utf-8')
        manifest = entry.parents[1] / 'manifest.json'
        source_commit = '1' * 40
        entry_digest = hashlib.sha256(entry.read_bytes()).hexdigest()
        expected_valid = sys.version_info[:2] >= (3, 12)

        def snapshot():
            return {p.relative_to(owned): (p.read_bytes(), p.stat().st_ino, p.stat().st_mtime_ns)
                    for p in owned.rglob('*') if p.is_file()}

        def check(script):
            before = snapshot()
            result = subprocess.run(
                [sys.executable, '-I', '-S', '-B', str(script), 'runtime-check', '--language', 'python'],
                cwd=owned, capture_output=True, timeout=20, check=False,
            )
            self.assertEqual(result.returncode, 0 if expected_valid else 1)
            self.assertEqual(result.stderr, b'')
            self.assertEqual(snapshot(), before)
            report = json.loads(result.stdout)
            self.assertIs(report['valid'], expected_valid)
            return report

        source_report = check(source)
        self.assertNotIn('package', source_report)
        self.assertEqual(check(entry), source_report)
        metadata = {'format': 'boosterai-plugin-runtime-v1', 'source_commit': source_commit,
                    'files': {'scripts/booster.py': entry_digest}}
        raw = (json.dumps(metadata, indent=2) + '\r\n').encode('utf-8')
        manifest.write_bytes(raw)
        self.assertEqual(check(entry), {
            **source_report,
            'package': {'version': '0.2.999', 'manifest_sha256': hashlib.sha256(raw).hexdigest(),
                        'source_commit': source_commit},
        })
        for document in (manifest, descriptor):
            original = document.read_bytes()
            for encoding in ('utf-16', 'utf-8-sig'):
                with self.subTest(document=document.name, encoding=encoding):
                    document.write_bytes(original.decode('utf-8').encode(encoding))
                    self.assertEqual(check(entry), source_report)
            document.write_bytes(original)
        metadata['files']['scripts/booster.py'] = '0' * 64
        manifest.write_text(json.dumps(metadata), encoding='utf-8')
        self.assertEqual(check(entry), source_report)
        manifest.write_bytes(b'{')
        self.assertEqual(check(entry), source_report)


def plan():
    return {'revision':'r1','goal':'visible value','next':'a','nodes':[{'id':'a','owner':'one','depends_on':[], 'status':'planned','acceptance':'value is visible','target':'real-terminal','revision':'r1'}]}

class GcPlanArgumentDiagnosticsTests(unittest.TestCase):
    selectors = ('--root=unused-root', '--manifest=manifest.json', '--owner=sample-owner')

    def parse(self, *arguments):
        """Capture parser exits and fail if the collector is called."""
        with (
            patch.object(sys, 'argv', ['booster.py', *arguments]),
            patch.object(b, 'collect', side_effect=AssertionError) as collect,
            redirect_stdout(io.StringIO()) as output,
            redirect_stderr(io.StringIO()) as errors,
            self.assertRaises(SystemExit) as stopped,
        ):
            b.main()
        collect.assert_not_called()
        return stopped.exception.code, output.getvalue(), errors.getvalue()

    def test_attached_help_and_extra_arguments_do_not_echo_values(self):
        marker = 'synthetic-gc-argument'
        help_error = 'help options do not take a value'
        extra_error = 'unrecognized arguments. Use --help for usage.'
        for prefix in ((), ('--unused-root-option',)):
            for option in ('--help=', '--hel=', '-h=', '-h', '-hh'):
                with self.subTest(prefix=prefix, option=option):
                    result = self.parse(*prefix, 'gc-plan', option + marker)
                    self.assert_refusal(result, help_error, marker)
        for options in (('--unknown=' + marker,), (marker,), ('--', marker)):
            with self.subTest(options=options):
                self.assert_refusal(self.parse('gc-plan', *self.selectors, *options),
                                    extra_error, marker)
        self.assert_refusal(self.parse('--unknown=' + marker, 'gc-plan', *self.selectors),
                            extra_error, marker)

    def test_empty_long_option_masks_attached_values_before_ambiguity(self):
        marker = 'synthetic-empty-option-value'
        expected = self.parse('gc-plan', '--=')
        self.assert_refusal(expected,
                            'ambiguous option: --= could match --help, --root, --manifest, --owner',
                            marker)
        for prefix, suffix in (((), ()), (('--unused-root-option',), ()), ((), ('--help',))):
            with self.subTest(prefix=prefix, suffix=suffix):
                self.assertEqual(self.parse(*prefix, 'gc-plan', '--=' + marker, *suffix), expected)
        earlier_help = self.parse('gc-plan', '--help', '--=')
        self.assertEqual(self.parse('gc-plan', '--help', '--=' + marker), earlier_help)

    def test_repeated_and_blank_selectors_are_rejected_before_dispatch(self):
        for position, option in ((1, '--manifest'), (2, '--owner')):
            for duplicate in (self.selectors[position], option + '=other-value'):
                with self.subTest(duplicate=duplicate):
                    self.assert_refusal(self.parse('gc-plan', *self.selectors, duplicate),
                                        f'{option} may be supplied only once', 'other-value')
            for blank in ('', '  \t '):
                arguments = list(self.selectors)
                arguments[position] = option + '=' + blank
                with self.subTest(option=option, blank=blank):
                    self.assert_refusal(self.parse('gc-plan', *arguments),
                                        f'{option} requires a nonempty value', 'sample-owner')

    def assert_refusal(self, result, message, marker):
        """Require one fixed selected error with no input echoed."""
        code, output, errors = result
        diagnostic = f'booster.py gc-plan: error: {message}'
        self.assertEqual((code, output), (2, ''))
        self.assertEqual(errors.splitlines()[-1:], [diagnostic])
        self.assertEqual(errors.count(diagnostic), 1)
        self.assertNotIn(marker, errors)

    def test_earlier_help_and_delimiter_keep_parser_ordering(self):
        expected = self.parse('gc-plan', '--help')
        self.assertEqual((expected[0], expected[2]), (0, ''))
        self.assertIn('--manifest', expected[1])
        for arguments in (('-hh',), ('--hel',), ('-hhh', '-hignored'), ('--help', '--help=ignored')):
            with self.subTest(arguments=arguments):
                self.assertEqual(self.parse('gc-plan', *arguments), expected)
        self.assertEqual(self.parse('gc-plan', '--', '-hignored'), self.parse('gc-plan'))

    def test_valid_selectors_reach_only_the_mock_dry_dispatch(self):
        report = {'eligible': [], 'skipped': [], 'moved': []}
        cases = (
            (self.selectors, ('unused-root', 'manifest.json', 'sample-owner')),
            (('--root=-h-root', '--manifest=-h.json', '--owner=--help'),
             ('-h-root', '-h.json', '--help')),
            (('--roo=unused-root', '--man=manifest.json', '--ow=sample-owner'),
             ('unused-root', 'manifest.json', 'sample-owner')),
            (('--root=--=root', '--manifest=--=manifest.json', '--owner=--=owner'),
             ('--=root', '--=manifest.json', '--=owner')),
        )
        for arguments, values in cases:
            with (
                self.subTest(arguments=arguments),
                patch.object(sys, 'argv', ['booster.py', 'gc-plan', *arguments]),
                patch.object(b, 'collect', return_value=report) as collect,
                redirect_stdout(io.StringIO()) as output,
                redirect_stderr(io.StringIO()) as errors,
            ):
                self.assertEqual(b.main(), 0)
            collect.assert_called_once_with(*values, False)
            self.assertEqual(output.getvalue(), json.dumps(report, indent=2) + '\n')
            self.assertEqual(errors.getvalue(), '')


class RuntimeCheckJsonDeliveryTests(unittest.TestCase):
    def test_borrowed_runtime_output_is_checked_on_both_json_paths(self):
        argv = ['booster.py', 'runtime-check', '--language', 'python']
        report = {'valid': True, 'runtime_changed': False}
        error = {'error': 'synthetic runtime validation error'}
        cases = (
            ('report', report, None, json.dumps(report, indent=2) + '\n', 0),
            ('error', None, ValueError(error['error']), json.dumps(error) + '\n', 1),
        )
        outcomes = (
            ('complete', None, None),
            ('zero', 0, None),
            ('short', 5, None),
            ('write_error', 0, OSError('synthetic output write failure')),
        )
        diagnostic = 'runtime-check output unavailable\n'
        for route, value, runtime_error, wire, status in cases:
            for mode, limit, write_error in outcomes:
                with self.subTest(route=route, mode=mode), io.StringIO() as output, io.StringIO() as errors:
                    store = output.write

                    def write_prefix(text):
                        if write_error is not None:
                            raise write_error
                        return store(text[:limit])

                    with (
                        patch.object(sys, 'argv', argv),
                        patch.object(b, 'runtime_check', return_value=value, side_effect=runtime_error) as check,
                        redirect_stdout(output), redirect_stderr(errors),
                        patch.object(output, 'write', side_effect=write_prefix) as write,
                        patch.object(output, 'flush') as flush,
                        patch.object(errors, 'write', wraps=errors.write) as write_error_message,
                    ):
                        result = b.main()
                    check.assert_called_once_with('python', None, None)
                    self.assertEqual(result, status if mode == 'complete' else 1)
                    self.assertEqual(output.getvalue(), wire[:limit])
                    self.assertEqual(errors.getvalue(), '' if mode == 'complete' else diagnostic)
                    write.assert_called_once_with(wire)
                    flush.assert_not_called()
                    self.assertFalse(output.closed)
                    self.assertFalse(errors.closed)
                    if mode == 'complete':
                        write_error_message.assert_not_called()
                    else:
                        write_error_message.assert_called_once_with(diagnostic)

    def test_direct_runtime_entry_flushes_only_owned_stdout(self):
        script = ROOT / 'scripts/booster.py'
        code = compile(script.read_bytes(), str(script), 'exec')
        getframe = sys._getframe

        def direct_frame(depth=0):
            frame = getframe(depth + 1)
            return SimpleNamespace(f_back=None) if frame.f_code is code else frame

        # Use a controlled report independent of the test interpreter's default minimum.
        routes = ((['--requested-version=3.12'], 0), (['--requested-version=synthetic-invalid'], 1))
        modes = ('owned-complete', 'owned-failure', 'direct-borrowed', 'runpy-borrowed')
        diagnostic = 'runtime-check output unavailable\n'
        for operands, original_status in routes:
            for mode in modes:
                owned = mode.startswith('owned-')
                failure = mode == 'owned-failure'
                argv = [str(script), 'runtime-check', '--language', 'python',
                        '--observed-version=3.12.0', *operands]
                with (
                    self.subTest(operands=operands, mode=mode),
                    io.StringIO() as output,
                    io.StringIO() as other_stdout,
                    io.StringIO() as errors,
                    patch.object(sys, 'argv', argv),
                    patch.object(sys, '_getframe', getframe if mode == 'runpy-borrowed' else direct_frame),
                    patch.object(sys, '__stdout__', output if mode != 'direct-borrowed' else other_stdout),
                    redirect_stdout(output),
                    redirect_stderr(errors),
                    patch.object(output, 'write', wraps=output.write) as write,
                    patch.object(output, 'flush', side_effect=OSError('synthetic flush refusal') if failure else None) as flush,
                    patch.object(output, 'close', wraps=output.close) as close,
                    patch.object(errors, 'write', wraps=errors.write) as diagnose,
                ):
                    with self.assertRaises(SystemExit) as stopped:
                        if mode == 'runpy-borrowed':
                            runpy.run_path(str(script), run_name='__main__')
                        else:
                            exec(code, {'__name__': '__main__', '__file__': str(script)})
                    self.assertEqual(stopped.exception.code, 1 if failure else original_status)
                    self.assertEqual(write.call_count, 1)
                    wire = write.call_args.args[0]
                    result = json.loads(wire)
                    if original_status:
                        self.assertEqual(result, {'error': 'version must be a stable numeric major.minor or major.minor.patch'})
                    else:
                        self.assertIs(result['valid'], True)
                        self.assertIs(result['runtime_changed'], False)
                    self.assertEqual(wire, json.dumps(result, indent=None if original_status else 2) + '\n')
                    self.assertEqual(flush.call_count, int(owned))
                    self.assertEqual(close.call_count, int(failure))
                    self.assertEqual(output.closed, failure)
                    self.assertEqual(errors.getvalue(), diagnostic if failure else '')
                    if failure:
                        diagnose.assert_called_once_with(diagnostic)
                    else:
                        diagnose.assert_not_called()



class RuntimeCheckMissingOutputTests(unittest.TestCase):
    def test_missing_stdout_stops_before_runtime_check(self):
        python = ['runtime-check', '--language', 'python']
        cases = (python, [*python, '--observed-version=3.12.0', '--requested-version=3.12'])
        diagnostic = 'runtime-check output unavailable\n'
        for argv in cases:
            for mode in ('available', 'absent', 'write_error'):
                with self.subTest(argv=argv, stderr=mode), io.StringIO() as errors:
                    stderr = None if mode == 'absent' else errors
                    failure = OSError('controlled stderr failure') if mode == 'write_error' else None
                    with (
                        patch.object(sys, 'argv', ['booster.py', *argv]),
                        redirect_stdout(None), redirect_stderr(stderr),
                        patch.object(errors, 'write', wraps=errors.write, side_effect=failure) as write,
                        patch.object(b, 'runtime_check', return_value={'valid': True}) as check,
                    ):
                        status = b.main()
                    check.assert_not_called()
                    self.assertEqual(status, 1)
                    self.assertEqual(errors.getvalue(), diagnostic if mode == 'available' else '')
                    self.assertFalse(errors.closed)
                    if mode == 'absent':
                        write.assert_not_called()
                    else:
                        write.assert_called_once_with(diagnostic)


class CliProgramNameTests(unittest.TestCase):
    def test_cli_required_diagnostics_use_stable_program_name_when_embedded(self):
        cases = (
            ([], 'booster.py', 'command'),
            (['validate'], 'booster.py validate', 'plan'),
            (['runtime-check'], 'booster.py runtime-check', '--language'),
            (['schema-status'], 'booster.py schema-status', '--root'),
        )
        for operands, label, required in cases:
            with (
                self.subTest(operands=operands),
                patch.object(sys, 'argv', ['neutral-wrapper.py', *operands]),
                patch.object(sys, 'orig_argv', ['python', '-m', 'neutral_driver']),
                redirect_stdout(io.StringIO()) as stdout,
                redirect_stderr(io.StringIO()) as stderr,
                self.assertRaises(SystemExit) as error,
            ):
                b.main()
            self.assertEqual(error.exception.code, 2)
            self.assertEqual(stdout.getvalue(), '')
            diagnostic = stderr.getvalue()
            self.assertTrue(diagnostic.startswith(f'usage: {label} '))
            self.assertEqual(diagnostic.splitlines()[-1],
                             f'{label}: error: the following arguments are required: {required}')
            self.assertNotIn('neutral-wrapper', diagnostic)
            self.assertNotIn('neutral_driver', diagnostic)


class GuidanceTests(unittest.TestCase):
    def test_administrator_assessment_is_bounded_and_not_automatic(self):
        # Text-contract regression, not execution with administrator privileges.
        text=(ROOT/'SKILL.md').read_text(encoding='utf-8')
        section=text.split('### Requirement 24: assess administrator privileges',1)[1].split('At the start of a local coding task',1)[0]
        for phrase in ('specific code', 'expected benefit and risks', 'least privilege necessary',
                       'does not authorize elevation', 'required approval',
                       'Never use administrator privileges to bypass', 'denied action',
                       'continue independent authorized work'):
            self.assertIn(phrase,section)

    def test_blocking_ambiguity_guidance_is_record_first_and_bounded(self):
        # Text-contract regression only, not proof of a future agent's behavior.
        for relative in ('SKILL.md','references/operating-algorithm.md'):
            with self.subTest(file=relative):
                text=(ROOT/relative).read_text(encoding='utf-8')
                section=text.split('## Requirement 40:',1)[1].split('\n## ',1)[0]
                self.assertLess(section.index('first inspect'),section.index('ask short, concrete questions'))
                self.assertIn('Do not invent the intended product behavior',section)
                self.assertIn('Do not block development for routine technical decisions',section)
                self.assertIn('continue independent work that is already clear',section)


class PlanTests(unittest.TestCase):
    def test_nonobject(self):
        with self.assertRaises(ValueError): b.validate([])
    def test_nested_malformed_evidence(self):
        for malformed in (None, [], 'invalid', 42):
            p=plan();p['next']=None;p['nodes'][0].update(status='verified',evidence=malformed)
            with self.subTest(evidence=malformed), self.assertRaisesRegex(ValueError,'evidence must be object'):
                b.validate(p)
    def test_malformed_nodes(self):
        for malformed in (None, [], 'invalid', 42):
            p=plan();p['nodes']=[malformed]
            with self.subTest(node=malformed), self.assertRaisesRegex(ValueError,'node must be object'):
                b.validate(p)
    def test_ready(self): self.assertTrue(b.validate(plan())['valid'])
    def test_verified(self):
        p=plan(); p['next']=None; p['nodes'][0].update(status='verified', evidence={'kind':'real','result':'pass','revision':'r1','target':'real-terminal','reference':'run.log','observed_at':'2020-01-01T00:00:00Z'})
        self.assertTrue(b.validate(p)['valid'])
        for field,value in [('kind','mock'),('revision','old'),('target','different')]:
            bad=copy.deepcopy(p); bad['nodes'][0]['evidence'][field]=value
            with self.assertRaises(ValueError): b.validate(bad)
    def test_verified_evidence_timestamp_rejects_control_characters(self):
        example = plan()
        first = example['nodes'][0]
        example['nodes'].append(dict(first, id='b', depends_on=['a']))
        example['next'] = 'b'
        evidence = {
            'kind': 'real', 'result': 'pass', 'revision': 'r1',
            'target': 'real-terminal', 'reference': 'run.log',
        }
        first.update(status='verified', evidence=evidence)

        valid = {'valid': True, 'ready': ['b'], 'evidence_authenticated': False}
        for observed_at in ('2020-01-01T00:00:00Z', '2020-01-01 03:00:00+03:00'):
            with self.subTest(observed_at=observed_at):
                evidence['observed_at'] = observed_at
                self.assertEqual(b.validate(example), valid)

        invalid = (
            ('2020-01-01\x1f00:00:00+00:00', 'evidence observed_at contains control characters'),
            ('2020-01-01\x8500:00:00+00:00', 'evidence observed_at contains control characters'),
            (None, 'timestamp must be string'),
            ('9999-01-01T00:00:00Z', 'future evidence'),
        )
        for observed_at, diagnostic in invalid:
            with self.subTest(observed_at=observed_at):
                evidence['observed_at'] = observed_at
                with self.assertRaisesRegex(ValueError, '^' + diagnostic + '$'):
                    b.validate(example)

        del evidence['observed_at']
        with self.assertRaises(KeyError) as missing:
            b.validate(example)
        self.assertEqual(missing.exception.args, ('observed_at',))

    def test_blank_dependency_id_has_a_specific_diagnostic(self):
        """Distinguish blank dependency entries and preserve traversal order."""
        cases = (
            ([""], "dependency id must be nonempty"),
            ([" \t"], "dependency id must be nonempty"),
            (["missing", ""], "unknown dependency missing"),
            (["", "missing"], "dependency id must be nonempty"),
        )
        for dependencies, expected in cases:
            with self.subTest(dependencies=dependencies):
                example = plan()
                example["nodes"][0]["depends_on"] = dependencies
                with self.assertRaisesRegex(ValueError, "^" + expected + "$"):
                    b.validate(example)

    def test_cycle_and_unknown(self):
        for dependency in ['a','missing']:
            p=plan();p['nodes'][0]['depends_on']=[dependency]
            with self.assertRaises(ValueError):b.validate(p)
    def test_dependency_gate(self):
        p=plan(); second=copy.deepcopy(p['nodes'][0]);second.update(id='b',depends_on=['a'],status='active');p['nodes'].append(second);p['next']='b'
        with self.assertRaises(ValueError):b.validate(p)
    def test_blocked(self):
        p=plan();p['nodes'][0]['status']='blocked';p['next']=None
        self.assertTrue(b.validate(p)['valid'])
    def test_status(self):
        p=plan();p['nodes'][0]['status']='report_ready'
        with self.assertRaises(ValueError):b.validate(p)

    def test_selected_validate_help_value_refuses_before_plan_read(self):
        marker = 'sample'
        options = (f'-h{marker}', f'-hh{marker}', f'-h={marker}',
                   f'--help={marker}', f'--he={marker}', '--help=')
        for prefix in ([], ['--unknown-root-option']):
            for option in options:
                argv = ['booster.py', *prefix, 'validate', 'plan.json', option]
                with (
                    self.subTest(prefix=prefix, option=option),
                    patch.object(sys, 'argv', argv),
                    patch.object(b, '_read_plan_text') as read_plan,
                    redirect_stdout(io.StringIO()) as stdout,
                    redirect_stderr(io.StringIO()) as stderr,
                ):
                    with self.assertRaises(SystemExit) as error:
                        b.main()
                    self.assertEqual(error.exception.code, 2)
                    read_plan.assert_not_called()
                    self.assertEqual(stdout.getvalue(), '')
                    self.assertTrue(stderr.getvalue().endswith(
                        'validate: error: help option does not accept a value\n'))
                    self.assertNotIn(marker, stderr.getvalue())

    def test_selected_validate_extra_operands_refuse_before_plan_read(self):
        marker = 'sample'
        options = ([marker], [f'--unexpected={marker}'], ['--unexpected', marker])
        cases = [(prefix, extra) for prefix in ([], ['--unknown-root-option'])
                 for extra in options]
        cases.append(([f'--unknown={marker}'], []))
        for prefix, extra in cases:
            argv = ['booster.py', *prefix, 'validate', 'plan.json', *extra]
            with (
                self.subTest(prefix=prefix, extra=extra),
                patch.object(sys, 'argv', argv),
                patch.object(b, '_read_plan_text') as read_plan,
                redirect_stdout(io.StringIO()) as stdout,
                redirect_stderr(io.StringIO()) as stderr,
            ):
                with self.assertRaises(SystemExit) as error:
                    b.main()
                self.assertEqual(error.exception.code, 2)
                read_plan.assert_not_called()
                self.assertEqual(stdout.getvalue(), '')
                self.assertTrue(stderr.getvalue().endswith(
                    'validate: error: unrecognized arguments. Use --help for usage.\n'))
                self.assertNotIn(marker, stderr.getvalue())

    def test_validate_cli_rejects_nonstandard_json_number_literals(self):
        plan_path = ROOT / 'virtual-plan.json'
        plan_prefix = json.dumps(plan())[:-1] + ', "metadata": '

        def validate_metadata(metadata):
            with (patch.object(sys, 'argv', ['booster.py', 'validate', str(plan_path)]),
                  patch.object(b, '_read_plan_text', return_value=plan_prefix + metadata + '}') as read,
                  redirect_stdout(io.StringIO()) as stdout):
                status = b.main()
            read.assert_called_once_with(plan_path)
            return status, json.loads(stdout.getvalue())

        for literal in ('NaN', 'Infinity', '-Infinity'):
            for metadata in (literal, '{"values": [' + literal + ']}'):
                with self.subTest(metadata=metadata):
                    self.assertEqual(validate_metadata(metadata), (1, {'error': 'non-finite JSON number'}))

        finite = '{"values": [17, -2.25, 1e-12, "NaN", "Infinity", "-Infinity"]}'
        self.assertEqual(validate_metadata(finite), (0, {'valid': True, 'ready': ['a'], 'evidence_authenticated': False}))
        duplicate = r'{"value": 1, "v\u0061lue": 2}'
        self.assertEqual(validate_metadata(duplicate), (1, {'error': 'duplicate JSON object key'}))

    def test_validate_cli_reports_integer_digit_limit(self):
        get_limit = getattr(sys, 'get_int_max_str_digits', None)
        if get_limit is None or not get_limit():
            self.skipTest('Python integer conversion limit is unavailable or disabled')

        digits = '9' * get_limit()
        overflow = digits + '9'
        valid = {'valid': True, 'ready': ['a'], 'evidence_authenticated': False}
        error = {'error': 'JSON integer exceeds the supported digit limit'}
        cases = (
            (digits, 0, valid),
            ('-' + digits, 0, valid),
            (json.dumps(overflow), 0, valid),
            (json.dumps("-" + overflow), 0, valid),
            (overflow, 1, error),
            ('{"values": [-' + overflow + ']}', 1, error),
        )
        plan_path = ROOT / 'virtual-plan.json'
        plan_prefix = json.dumps(plan())[:-1] + ', "metadata": '
        for index, (token, expected_exit, expected_output) in enumerate(cases):
            with (self.subTest(case=index),
                  patch.object(sys, 'argv', ['booster.py', 'validate', str(plan_path)]),
                  patch.object(b, '_read_plan_text', return_value=plan_prefix + token + '}') as read,
                  redirect_stdout(io.StringIO()) as stdout,
                  redirect_stderr(io.StringIO()) as stderr):
                status = b.main()
                read.assert_called_once_with(plan_path)
                self.assertEqual((status, json.loads(stdout.getvalue())), (expected_exit, expected_output))
                self.assertEqual(stderr.getvalue(), '')

    def test_validate_cli_reports_unreadable_plan(self):
        plan_path = ROOT / 'virtual-plan.json'
        for read_error in (FileNotFoundError('private missing path'), PermissionError('private directory detail')):
            with (self.subTest(error=type(read_error).__name__),
                  patch.object(sys, 'argv', ['booster.py', 'validate', str(plan_path)]),
                  patch.object(Path, 'open', autospec=True, side_effect=read_error) as open_plan,
                  patch.object(b.json, 'loads') as decode,
                  patch.object(b, 'validate') as validate,
                  redirect_stdout(io.StringIO()) as stdout,
                  redirect_stderr(io.StringIO()) as stderr):
                status = b.main()

            open_plan.assert_called_once_with(plan_path, 'rb')
            decode.assert_not_called()
            validate.assert_not_called()
            self.assertEqual(status, 1)
            self.assertEqual(json.loads(stdout.getvalue()), {'error': 'plan file unreadable'})
            self.assertEqual(stderr.getvalue(), '')

    def test_validate_cli_reports_json_nesting_error(self):
        plan_path = ROOT / 'virtual-plan.json'
        plan_json = json.dumps(plan())
        with (patch.object(sys, 'argv', ['booster.py', 'validate', str(plan_path)]),
              patch.object(b, '_read_plan_text', return_value=plan_json) as read,
              patch.object(b.json, 'loads', side_effect=RecursionError('decoder detail')) as decode,
              redirect_stdout(io.StringIO()) as stdout,
              redirect_stderr(io.StringIO()) as stderr):
            status = b.main()

        read.assert_called_once_with(plan_path)
        decode.assert_called_once()
        self.assertEqual(decode.call_args.args[0], plan_json)
        self.assertEqual(status, 1)
        self.assertEqual(json.loads(stdout.getvalue()), {'error': 'plan JSON nesting is too deep'})
        self.assertEqual(stderr.getvalue(), '')

    def test_incomplete_plan_read_stops_before_json_parsing(self):
        """Reject an early EOF even when descriptor metadata stays the same."""
        plan_path = ROOT / 'virtual-plan.json'
        document = json.dumps(plan()).encode('utf-8')
        metadata = SimpleNamespace(st_mode=stat.S_IFREG, st_size=len(document) + 1, st_mtime_ns=1)

        class PlanStream(io.BytesIO):
            @property
            def raw(self):
                return self

            def fileno(self):
                return 17

        stream = PlanStream(document)
        with (patch.object(sys, 'argv', ['booster.py', 'validate', str(plan_path)]),
              patch.object(Path, 'open', autospec=True, return_value=stream) as open_plan,
              patch.object(stream, 'read', wraps=stream.read) as read,
              patch.object(b.os, 'fstat', return_value=metadata),
              patch.object(b.json, 'loads') as decode,
              redirect_stdout(io.StringIO()) as stdout,
              redirect_stderr(io.StringIO()) as stderr):
            status = b.main()
        open_plan.assert_called_once_with(plan_path, 'rb')
        self.assertEqual([c.args for c in read.call_args_list], [(len(document) + 2,), (2,)])
        decode.assert_not_called()
        self.assertEqual((status, json.loads(stdout.getvalue()), stderr.getvalue()),
                         (1, {'error': 'plan file changed while reading'}, ''))


    def test_growing_plan_does_not_read_past_opening_size_plus_one(self):
        """The actual file descriptor never advances past the single growth byte."""
        path = workspace(self) / 'growing-plan.json'
        document = json.dumps(plan()).encode('utf-8')
        addition = b' ' * (512 * 1024)
        path.write_bytes(document)
        fstat = os.fstat
        offsets = []

        def observe(descriptor):
            info = fstat(descriptor)
            offsets.append(os.lseek(descriptor, 0, os.SEEK_CUR))
            if len(offsets) == 1:
                with path.open('ab') as growing:
                    growing.write(addition)
            return info

        with patch.object(b.os, 'fstat', side_effect=observe):
            with self.assertRaisesRegex(ValueError, '^plan file changed while reading$'):
                b._read_plan_text(path)
        self.assertEqual(offsets, [0, len(document) + 1])
        self.assertEqual(path.read_bytes(), document + addition)


class SelfCheckDuplicateRoutingTests(unittest.TestCase):
    """Exercise the actual source checker without a workspace fixture."""

    def _check_with_text(self, document, text):
        read_document = b._read_complete_text
        overlaid = []

        def overlay(path, encoding, changed_message):
            raw, decoded, opened = read_document(path, encoding, changed_message)
            if path == document:
                overlaid.append(path)
                # Route tests deliberately supply the parser with specific line endings.
                return text.encode(encoding), text, opened
            return raw, decoded, opened

        argv = ['booster.py', 'self-check', '--root', str(ROOT)]
        with (patch.object(sys, 'argv', argv),
              patch.object(b, '_read_complete_text', overlay),
              redirect_stdout(io.StringIO()) as stdout):
            status = b.main()

        self.assertEqual(overlaid, [document])
        report = json.loads(stdout.getvalue())
        if status == 0:
            canonical = ROOT / 'SKILL.md'
            raw = text.encode('utf-8') if document == canonical else canonical.read_bytes()
            expected_hash = hashlib.sha256(raw).hexdigest()
            self.assertEqual(report.pop('canonical_source_sha256'), expected_hash)
            self.assertEqual(report.pop('registration_target_sha256'), expected_hash)
        return status, report

    def test_self_check_hashes_the_bounded_canonical_observation(self):
        canonical = ROOT / 'SKILL.md'
        registration = ROOT / '.agents/skills/booster-ai/SKILL.md'
        expected_hash = hashlib.sha256(canonical.read_bytes()).hexdigest()
        with (patch.object(b, 'digest', side_effect=AssertionError('unexpected second read')),
              patch.object(b, '_read_complete_text', wraps=b._read_complete_text) as read):
            report = b.self_check(ROOT)
        self.assertEqual([entry.args[0] for entry in read.call_args_list], [canonical, registration])
        self.assertEqual(report['canonical_source_sha256'], expected_hash)
        self.assertEqual(report['registration_target_sha256'], expected_hash)

    def _check_bundled_links(self, *targets):
        links = '\n'.join(f'[Workflow]({target})' for target in targets)
        return self._check_bundled_body(links)

    def _check_bundled_body(self, body):
        document = ROOT / 'SKILL.md'
        _, frontmatter, _ = document.read_text(encoding='utf-8').split('---\n', 2)
        return self._check_with_text(document, f'---\n{frontmatter}---\n\n{body}\n')

    def _check_registration_body(self, body):
        document = ROOT / '.agents/skills/booster-ai/SKILL.md'
        _, frontmatter, _ = document.read_text(encoding='utf-8').split('---\n', 2)
        return self._check_with_text(document, f'---\n{frontmatter}---\n\n{body}\n')

    def test_distinct_bundled_reference_targets_succeed(self):
        targets = ['references/operating-algorithm.md', 'references/project-workspace.md']
        status, report = self._check_bundled_links(*targets)
        self.assertEqual(status, 0)
        self.assertTrue(report['valid'])
        self.assertEqual(report['references_checked'], targets)

    def test_duplicate_bundled_reference_targets_fail(self):
        first = 'references/operating-algorithm.md'
        for repeated in (first, 'references/./operating-algorithm.md'):
            with self.subTest(repeated=repeated):
                status, report = self._check_bundled_links(first, repeated)
                self.assertEqual(status, 1)
                self.assertEqual(report, {'error': 'duplicate bundled resource: ' + repeated})

    def test_harmless_registration_link_succeeds(self):
        document = ROOT / '.agents/skills/booster-ai/SKILL.md'
        text = document.read_text(encoding='utf-8')
        status, report = self._check_with_text(document, text + '\n[README](../../../README.md)\n')
        self.assertEqual(status, 0)
        self.assertTrue(report['valid'])
        self.assertEqual(report['codex_repo_registration'], 'present_valid')

    def test_duplicate_canonical_registration_targets_fail(self):
        document = ROOT / '.agents/skills/booster-ai/SKILL.md'
        text = document.read_text(encoding='utf-8')
        for repeated in ('../../../SKILL.md', '../../.././SKILL.md'):
            with self.subTest(repeated=repeated):
                status, report = self._check_with_text(document, text + f'\n[Repeat]({repeated})\n')
                self.assertEqual(status, 1)
                self.assertEqual(report, {'error': 'Codex registration repeats its canonical skill link'})

    def test_inline_routes_require_complete_visible_labels(self):
        routes = (
            (
                self._check_bundled_body,
                'references/operating-algorithm.md',
                'no bundled references',
            ),
            (
                self._check_registration_body,
                '../../../SKILL.md',
                'Codex registration is missing its canonical skill link',
            ),
        )
        valid_labels = ('Guide', 'Read [the guide]', r'Read \[the guide\]', 'Read `]` here', '')
        for check, target, missing_error in routes:
            visible_link = f'[Visible]({target})'
            expected = check(visible_link)
            self.assertEqual(expected[0], 0)
            suffix = f']({target})'
            incomplete = (
                suffix,
                f'Text <!-- [Hidden -->{suffix}',
                f'`[Hidden`{suffix}',
                rf'\[Escaped{suffix}',
                rf'[Escaped close\{suffix}',
            )
            for malformed in incomplete:
                with self.subTest(target=target, malformed=malformed, visible_link=False):
                    self.assertEqual(check(malformed), (1, {'error': missing_error}))
                with self.subTest(target=target, malformed=malformed, visible_link=True):
                    self.assertEqual(check(f'{malformed} {visible_link}'), expected)
            for label in valid_labels:
                with self.subTest(target=target, label=label):
                    self.assertEqual(check(f'[{label}]({target})'), expected)

    def test_uri_autolinks_do_not_supply_or_duplicate_routes(self):
        target = 'references/operating-algorithm.md'
        visible = f'[Workflow]({target})'
        hidden = f'<https://example.test/[Workflow]({target})>'
        self.assertEqual(self._check_bundled_body(hidden), (1, {'error': 'no bundled references'}))
        status, report = self._check_bundled_body(f'{hidden} {visible}')
        self.assertEqual((status, report['references_checked']), (0, [target]))

        canonical = '[Canonical](../../../SKILL.md)'
        hidden_canonical = f'<custom+scheme:example/{canonical}>'
        self.assertEqual(self._check_registration_body(hidden_canonical),
                         (1, {'error': 'Codex registration is missing its canonical skill link'}))
        status, report = self._check_registration_body(f'{hidden_canonical} {canonical}')
        self.assertEqual((status, report['codex_repo_registration']), (0, 'present_valid'))

        path = 'references/example<xx:marker>.md'
        self.assertEqual(b.plain_link_targets(f'[Workflow]({path})', r'\]\((references/[^)]+)\)'),
                         [path])

    def test_uri_autolink_boundaries_leave_non_uri_text_visible(self):
        path = 'references/operating-algorithm.md'
        link = f'[Workflow]({path})'
        target = r'\]\((references/[^)]+)\)'
        for body in (f'<https://example.test/{link}', f'<https://example.test/ {link}>',
                     f'<x:example/{link}>', f'<{"x" * 33}:example/{link}>',
                     rf'\<https://example.test/{link}>'):
            with self.subTest(body=body):
                self.assertEqual(b.plain_link_targets(body, target), [path])
        code_span = chr(96) + 'literal' + chr(96)
        for body in (f'<{"x" * 32}:example/{link}>',
                     f'<https://example.test/{code_span}/{link}>',
                     rf'\\<https://example.test/{link}>'):
            with self.subTest(body=body):
                self.assertEqual(b.plain_link_targets(body, target), [])
        self.assertEqual(b.plain_link_targets(f'[Outer <xx:example/[marker]>]({path})', target),
                         [path])

    def test_uri_like_bare_destination_resumes_at_its_actual_end(self):
        prefix = '[Extra](other<xx:marker.md)'
        canonical = '[Canonical](../../../SKILL.md)'
        self.assertEqual(self._check_registration_body(prefix + canonical + '>')[0], 0)
        code_span = chr(96) + canonical + chr(96)
        self.assertEqual(self._check_registration_body(prefix + code_span + '> ' + canonical)[0], 0)
        backtick = chr(96)
        for prefix in ('[Extra](other<xx:marker>' + backtick + 'z)',
                       '[Extra](other<xx:marker' + backtick + 'z)'):
            with self.subTest(prefix=prefix):
                body = prefix + canonical + backtick + ('>' if 'marker>' not in prefix else '') + ' ' + canonical
                self.assertEqual(self._check_registration_body(body)[0], 0)


    def test_uri_like_destination_does_not_override_inline_code(self):
        target = 'references/operating-algorithm.md'
        code = chr(96) * 2 + 'literal' + chr(96) * 2
        visible = f'[Workflow]({target})'
        ignored = f'[Ignored](references/example<xx:{code}>.md)'
        status, report = self._check_bundled_body(f'{visible} {ignored}')
        self.assertEqual((status, report['references_checked']), (0, [target]))


    def test_single_line_top_level_reference_titles_do_not_supply_or_duplicate_routes(self):
        routes = (
            (self._check_bundled_body, 'references/operating-algorithm.md',
             'no bundled references', 'duplicate bundled resource: references/operating-algorithm.md'),
            (self._check_registration_body, '../../../SKILL.md',
             'Codex registration is missing its canonical skill link',
             'Codex registration repeats its canonical skill link'),
        )
        for check, target, missing, duplicate in routes:
            link = f'[Guide]({target})'
            definition = f'[note]: inert.txt "{link}"'
            valid = check(link)
            self.assertEqual(valid[0], 0)
            ignored = (1, {'error': missing})
            repeated = (1, {'error': duplicate})
            boundary_label = r'\!' * 499 + 'x'
            excess_label = r'\!' * 500
            cases = (
                ('label at limit', f'[{boundary_label}]: inert.txt "{link}"', ignored),
                ('label over limit', f'[{excess_label}]: inert.txt "{link}"', valid),
                ('title only', definition, ignored),
                ('visible plus title', f'{definition}\n\n{link}', valid),
                ('consecutive definitions', f'[first]: inert.txt\n{definition}', ignored),
                ('after heading', f'## Intro\n{definition}', ignored),
                ('after blank', f'Intro.\n\n   {definition}', ignored),
                ('balanced destination', f"[note]: dir(a) '{link}'", ignored),
                ('escaped angle destination', rf'[note]: <dir\>name> "{link}"', ignored),
                ('escaped title quote', rf'[note]: inert.txt "escaped \" {link}"', ignored),
                ('malformed title', definition[:-1], valid),
                ('malformed destination', f'[note]: dir(a "{link}"', valid),
                ('blank label', f'[   ]: inert.txt "{link}"', valid),
                ('paragraph continuation', f'Intro.\n{definition}', valid),
                ('genuine duplicate', f'{link}\n\n{link}', repeated),
            )
            for case, body, expected in cases:
                for newline in ('\n', '\r\n'):
                    with self.subTest(target=target, case=case, newline=newline):
                        self.assertEqual(check(body.replace('\n', newline)), expected)

    def test_malformed_destinations_do_not_hide_or_add_routes(self):
        routes = (
            (self._check_bundled_body, 'references/operating-algorithm.md'),
            (self._check_registration_body, '../../../SKILL.md'),
        )
        for check, target in routes:
            link = f'[Route]({target})'
            expected = check(link)
            self.assertEqual(expected[0], 0)
            cases = (
                ('inner link after an incomplete destination', f'[Broken](x({link}'),
                ('unbalanced parenthesis', f'{link} [Broken]({target}(x)'),
                ('unquoted text', f'{link} [Broken]({target} unquoted)'),
            )
            for case, body in cases:
                with self.subTest(target=target, case=case):
                    self.assertEqual(check(body), expected)

    def test_commented_bundled_reference_cannot_supply_required_route(self):
        target = 'references/operating-algorithm.md'
        link = f'[Workflow]({target})'
        bodies = (
            f'<!-- {link} -->',
            f'<!--\n{link}\n-->',
            f'[Workflow]<!-- boundary -->({target})',
            '[Workflow](references/operating-<!-- boundary -->algorithm.md)',
        )
        for body in bodies:
            with self.subTest(body=body):
                status, report = self._check_bundled_body(body)
                self.assertEqual(status, 1)
                self.assertEqual(report, {'error': 'no bundled references'})

    def test_commented_bundled_links_do_not_change_valid_report(self):
        target = 'references/operating-algorithm.md'
        expected = self._check_bundled_links(target)
        self.assertEqual(expected[0], 0)
        self.assertEqual(expected[1]['references_checked'], [target])
        body = (
            f'[Workflow]({target})\n'
            '<!--\n'
            f'[Duplicate]({target})\n'
            '[Missing](references/nonexistent-commented-workflow.md)\n'
            '-->'
        )
        self.assertEqual(self._check_bundled_body(body), expected)

    def test_commented_registration_link_cannot_supply_canonical_route(self):
        target = '../../../SKILL.md'
        link = f'[Canonical]({target})'
        bodies = (
            f'<!-- {link} -->',
            f'<!--\n{link}\n-->',
            f'<!--\n{link}',
            f'[Canonical]<!-- boundary -->({target})',
        )
        for body in bodies:
            with self.subTest(body=body):
                status, report = self._check_registration_body(body)
                self.assertEqual(status, 1)
                self.assertEqual(
                    report, {'error': 'Codex registration is missing its canonical skill link'},
                )

    def test_commented_registration_duplicate_does_not_change_valid_report(self):
        document = ROOT / '.agents/skills/booster-ai/SKILL.md'
        text = document.read_text(encoding='utf-8')
        expected = self._check_with_text(document, text)
        self.assertEqual(expected[0], 0)
        self.assertEqual(expected[1]['codex_repo_registration'], 'present_valid')
        text += '\n<!-- [Duplicate](../../.././SKILL.md) -->\n'
        self.assertEqual(self._check_with_text(document, text), expected)

    def test_literal_examples_preserve_visible_routes(self):
        examples = (
            ('escaped opener', r'\<!-- '),
            ('inline code', '`<!--` '),
            ('backtick fence', '```markdown\n<!--\n```\n\n'),
            ('tilde fence', '~~~markdown\n<!--\n~~~\n\n'),
            ('tilde fence with backtick info', '~~~markdown `example`\n<!--\n~~~\n\n'),
        )
        routes = (
            ('bundled', self._check_bundled_body, '[Workflow](references/operating-algorithm.md)'),
            ('registration', self._check_registration_body, '[Canonical](../../../SKILL.md)'),
        )
        for route, check, link in routes:
            expected = check(link)
            self.assertEqual(expected[0], 0)
            for example, prefix in examples:
                with self.subTest(route=route, example=example):
                    self.assertEqual(check(prefix + link), expected)
            with self.subTest(route=route, example='escaped first backtick'):
                body = rf'\``{link}` {link}'
                self.assertEqual(check(body), expected)

    def test_line_start_triple_backtick_spans_do_not_mask_visible_routes(self):
        cases = (
            (
                'bundled',
                self._check_bundled_body,
                '```<!-- [Draft](references/operating-algorithm.md)```\n',
                '[Guide](references/records-and-continuity.md)',
            ),
            (
                'registration',
                self._check_registration_body,
                '```[Draft](../../../SKILL.md)``` ',
                '[Canonical](../../../SKILL.md)',
            ),
        )
        for route, check, prefix, link in cases:
            with self.subTest(route=route):
                expected = check(link)
                self.assertEqual(expected[0], 0)
                self.assertEqual(check(prefix + link), expected)

    def test_code_examples_cannot_supply_canonical_registration_route(self):
        link = '[Canonical](../../../SKILL.md)'
        examples = (
            ('inline code', f'`{link}`'),
            ('backtick fence', f'```markdown\n{link}\n```'),
            ('tilde fence', f'~~~markdown\n{link}\n~~~'),
        )
        for example, body in examples:
            with self.subTest(example=example):
                status, report = self._check_registration_body(body)
                self.assertEqual(status, 1)
                self.assertEqual(
                    report, {'error': 'Codex registration is missing its canonical skill link'},
                )

    def test_multiline_code_spans_cannot_supply_or_duplicate_routes(self):
        routes = (
            (self._check_bundled_body, 'references/operating-algorithm.md', 'no bundled references'),
            (
                self._check_registration_body,
                '../../../SKILL.md',
                'Codex registration is missing its canonical skill link',
            ),
        )
        for check, target, missing_error in routes:
            visible = f'[Guide]({target})'
            hidden = f'[Example]({target})'
            expected = check(visible)
            self.assertEqual(expected[0], 0)
            spans = (
                ('LF and one backtick', f'Example `literal\n{hidden}\ntext`.'),
                ('CRLF and two backticks', f'Example ``literal `\r\n{hidden}\r\ntext ``` here``.'),
                ('escaped first backtick', f'Example \\``literal\n{hidden}\ntext`.'),
                ('heading-like text', f'Example `literal\n#tag {hidden}\ntext`.'),
                ('ordered continuation', f'Example `literal\n2. {hidden}\ntext`.'),
            )
            for case, span in spans:
                with self.subTest(target=target, case=case, visible_link=False):
                    self.assertEqual(check(span), (1, {'error': missing_error}))
                with self.subTest(target=target, case=case, visible_link=True):
                    self.assertEqual(check(f'{span}\n{visible}'), expected)

    def test_multiline_code_spans_require_matching_runs_in_one_paragraph(self):
        routes = (
            (self._check_bundled_body, 'references/operating-algorithm.md'),
            (self._check_registration_body, '../../../SKILL.md'),
        )
        for check, target in routes:
            link = f'[Guide]({target})'
            expected = check(link)
            self.assertEqual(expected[0], 0)
            cases = (
                ('larger closer', f'Example `literal\n{link}\ntext``.'),
                ('smaller closer', f'Example ``literal\r\n{link}\r\ntext`.'),
                ('escaped opener', f'Example \\`literal\n{link}\ntext`.'),
                ('blank line', f'Example `literal\r\n \t\r\n{link}\r\ntext`.'),
                ('fence', f'Example `literal\n~~~text\n{link}\n~~~\n{link}\ntext`.'),
                ('block comment', f'Example `literal\n<!--\n{link}\n-->\n{link}\ntext`.'),
                ('ATX heading', f'Example `literal\n# {link}\ntext`.'),
                ('after an ATX heading', f'## Example `literal\n{link}\ntext`.'),
                ('inline code within a heading', f'## Example `{link}`\n{link}'),
                ('block quote', f'Example `literal\n> {link}\ntext`.'),
                ('bullet list', f'Example `literal\n- {link}\ntext`.'),
                ('ordered list', f'Example `literal\n1. {link}\ntext`.'),
                ('thematic rule', f'Example `literal\n***\n{link}\ntext`.'),
                ('setext underline', f'Example `literal\n===\n{link}\ntext`.'),
            )
            for case, body in cases:
                with self.subTest(target=target, case=case):
                    self.assertEqual(check(body), expected)

    def test_multiline_code_span_inside_a_link_label(self):
        routes = (
            (self._check_bundled_body, 'references/operating-algorithm.md'),
            (self._check_registration_body, '../../../SKILL.md'),
        )
        for check, target in routes:
            with self.subTest(target=target):
                expected = check(f'[Guide]({target})')
                self.assertEqual(expected[0], 0)
                body = f'[Read `literal\n] inside code` here]({target})'
                self.assertEqual(check(body), expected)

    def test_inline_route_labels_stay_within_atx_heading_boundaries(self):
        routes = (
            (self._check_bundled_body, 'references/operating-algorithm.md', 'no bundled references'),
            (
                self._check_registration_body,
                '../../../SKILL.md',
                'Codex registration is missing its canonical skill link',
            ),
        )
        for check, target, missing_error in routes:
            visible = f'[Guide]({target})'
            expected = check(visible)
            self.assertEqual(expected[0], 0)
            suffix = f'continues]({target})'
            crossed_labels = (
                ('paragraph to heading', ('[Paragraph', f'# {suffix}')),
                ('heading to paragraph', ('## [Heading', suffix)),
                ('adjacent headings', ('## [First heading', f'### {suffix}')),
                ('indented heading with tab', ('[Paragraph', f'   ######\t{suffix}')),
                ('empty heading', ('[Paragraph', '######', suffix)),
                ('inline comment crosses heading', ('[Paragraph <!-- note', f'# heading --> {suffix}')),
            )
            valid_labels = (
                ('heading', (f'# {visible}',)),
                ('heading with tab', (f'##\t{visible}',)),
                ('indented heading', (f'   ###### {visible} ###',)),
                ('paragraph soft break', ('[Paragraph', suffix)),
                ('heading-like paragraph text', ('[Paragraph', f'#tag {suffix}')),
                ('inline comment in paragraph', ('[Paragraph <!-- note', f'ends here --> {suffix}')),
                ('block comment across heading', ('<!-- note', f'# {visible}', '-->', visible)),
                ('unclosed inline comment before heading', (f'Intro <!-- {visible}', '# Heading')),
            )
            for newline in ('\n', '\r\n'):
                for case, lines in crossed_labels:
                    with self.subTest(target=target, newline=newline, case=case, visible_link=False):
                        self.assertEqual(check(newline.join(lines)), (1, {'error': missing_error}))
                    with self.subTest(target=target, newline=newline, case=case, visible_link=True):
                        self.assertEqual(check(newline.join((*lines, visible))), expected)
                for case, lines in valid_labels:
                    with self.subTest(target=target, newline=newline, case=case):
                        self.assertEqual(check(newline.join(lines)), expected)

    def test_inline_route_labels_stay_within_thematic_and_setext_boundaries(self):
        bundled_target = 'references/operating-algorithm.md'
        routes = (
            (
                self._check_bundled_body,
                bundled_target,
                'no bundled references',
                f'duplicate bundled resource: {bundled_target}',
            ),
            (
                self._check_registration_body,
                '../../../SKILL.md',
                'Codex registration is missing its canonical skill link',
                'Codex registration repeats its canonical skill link',
            ),
        )
        for check, target, missing_error, duplicate_error in routes:
            visible = f'[Guide]({target})'
            expected = check(visible)
            self.assertEqual(expected[0], 0)
            suffix = f'continues]({target})'
            invalid_routes = (
                ('asterisk rule', ('[Paragraph', '***', suffix)),
                ('indented underscore rule', ('[Paragraph', '   _ _ _\t', suffix)),
                ('spaced dash rule', ('[Paragraph', '- - -', suffix)),
                ('dash underline', ('[Heading', 'more heading text', '---', suffix)),
                ('short dash underline', ('[Heading', '--', suffix)),
                ('equals underline', ('[Heading', 'more heading text', '===', suffix)),
                ('inline comment crosses rule', ('[Paragraph <!-- note', '***', f'--> {suffix}')),
                ('inline comment crosses underline', ('[Heading <!-- note', '===', f'--> {suffix}')),
                ('block comment contains rule', ('<!-- note', '***', visible, '-->')),
                ('fence contains rule', ('```markdown', '- - -', visible, '```')),
            )
            dash_heading = ('Heading [Guide', suffix, '---')
            valid_routes = (
                ('multiline dash heading', dash_heading),
                ('multiline equals heading', ('Heading [Guide', suffix, '===')),
                ('paragraph soft break', ('[Paragraph', suffix)),
                ('inline markers', ('[Paragraph *** _ _ _ - - -', suffix)),
                ('mixed marker line', ('[Paragraph', '*_-*_-', suffix)),
                ('marker prefix with text', ('[Paragraph', '*** text', suffix)),
            )
            for newline in ('\n', '\r\n'):
                for case, lines in invalid_routes:
                    with self.subTest(target=target, newline=newline, case=case, visible_link=False):
                        self.assertEqual(check(newline.join(lines)), (1, {'error': missing_error}))
                    with self.subTest(target=target, newline=newline, case=case, visible_link=True):
                        self.assertEqual(check(newline.join((*lines, visible))), expected)
                for case, lines in valid_routes:
                    with self.subTest(target=target, newline=newline, case=case):
                        self.assertEqual(check(newline.join(lines)), expected)
                with self.subTest(target=target, newline=newline, case='genuine duplicate'):
                    self.assertEqual(
                        check(newline.join((*dash_heading, visible))), (1, {'error': duplicate_error}),
                    )

    def test_indented_top_level_code_cannot_supply_or_duplicate_routes(self):
        bundled_target = 'references/operating-algorithm.md'
        routes = (
            (
                ROOT / 'SKILL.md',
                bundled_target,
                'no bundled references',
                f'duplicate bundled resource: {bundled_target}',
            ),
            (
                ROOT / '.agents/skills/booster-ai/SKILL.md',
                '../../../SKILL.md',
                'Codex registration is missing its canonical skill link',
                'Codex registration repeats its canonical skill link',
            ),
        )
        for document, target, missing_error, duplicate_error in routes:
            frontmatter = document.read_text(encoding='utf-8').split('---\n', 2)[1]
            header = f'---\n{frontmatter}---\n'
            link = f'[Guide]({target})'
            expected = self._check_with_text(document, header + link)
            self.assertEqual(expected[0], 0)
            hidden_routes = (
                ('leading spaces', (f'    {link}',)),
                ('leading tab', (f'\t{link}',)),
                ('leading mixed indentation', (f'  \t{link}',)),
                ('after a blank line', ('Introduction.', ' \t', f'    {link}')),
                ('indented chunks', (f'    {link}', '', f'\t{link}', ' \t', f' \t{link}')),
                ('literal comment opener', ('    <!--', f'    {link}')),
                ('literal opening bracket', ('    [Example', f'caption]({target})')),
                ('after a definite list dedent', (
                    '- List item.',
                    '',
                    'Top-level paragraph.',
                    '',
                    f'    {link}',
                )),
                ('after a top-level heading', ('- List item.', '# Outside', '', f'    {link}')),
                ('after a top-level fence', (
                    '- List item.', '```', 'Example.', '```', '', f'    {link}',
                )),
                ('after a top-level block comment', (
                    '- List item.', '<!-- Example -->', '', f'    {link}',
                )),
                ('after a top-level thematic break', ('- List item.', '***', '', f'    {link}')),
                ('unclosed inline comment before a list dedent', (
                    '- List item <!-- open', ' \t', 'Top-level paragraph.', '', f'    {link}',
                )),
                ('unclosed inline comment before a top-level fence', (
                    '- List item <!-- open', '```markdown', link, '```', '', f'    {link}',
                )),
                ('unclosed inline comment before a top-level block comment', (
                    '- List item <!-- open', '<!--', link, '-->', '', f'    {link}',
                )),
                ('closed multiline inline comment', (
                    '- List item <!-- open', f'  {link}', '  -->',
                )),
                ('block comment across blank lines and block starters', (
                    '<!--', '', '# Heading', '```', link, '```', '', f'    {link}', '-->',
                )),
                ('block comment', ('<!--', '', f'    {link}', '-->')),
                ('fenced example', ('```markdown', '', '    <!--', f'    {link}', '```')),
            )
            visible_routes = (
                ('hanging spaces', ('Paragraph text.', f'    {link}')),
                ('hanging tab', ('Paragraph text.', f'\t{link}')),
                ('label in a hanging continuation', ('[Guide', f'    caption]({target})')),
                ('bullet continuation', ('- List item.', '', f'    {link}')),
                ('numbered continuation', ('1. List item.', '', f'    {link}')),
                ('after a list item heading', ('- List item.', '  # Inside', '', f'    {link}')),
                ('after a list item fence', (
                    '- List item.', '  ```', '  Example.', '  ```', '', f'    {link}',
                )),
                ('after a list item block comment', (
                    '- List item.', '  <!-- Example -->', '', f'    {link}',
                )),
                ('after a list item thematic break', ('- List item.', '  ***', '', f'    {link}')),
                ('after a possible equals underline', ('- List item.', '=', '', f'    {link}')),
                ('after a possible dash underline', ('- List item.', '--', '', f'    {link}')),
                ('three spaces after a blank line', ('Introduction.', '', f'   {link}')),
            )
            for newline in ('\n', '\r\n'):
                for case, lines in hidden_routes:
                    with self.subTest(target=target, newline=newline, case=case, visible_link=False):
                        self.assertEqual(
                            self._check_with_text(document, header + newline.join(lines)),
                            (1, {'error': missing_error}),
                        )
                    with self.subTest(target=target, newline=newline, case=case, visible_link=True):
                        self.assertEqual(
                            self._check_with_text(document, header + newline.join((*lines, link))),
                            expected,
                        )
                for case, lines in visible_routes:
                    with self.subTest(target=target, newline=newline, case=case):
                        self.assertEqual(
                            self._check_with_text(document, header + newline.join(lines)),
                            expected,
                        )
                with self.subTest(target=target, newline=newline, case='genuine duplicate'):
                    self.assertEqual(
                        self._check_with_text(document, header + newline.join((link, '', link))),
                        (1, {'error': duplicate_error}),
                    )


    def test_indented_code_after_completed_top_level_blocks_is_opaque(self):
        """A completed block permits adjacent code without ending a live paragraph."""
        bundled_target = 'references/operating-algorithm.md'
        routes = (
            (ROOT / 'SKILL.md', bundled_target, 'no bundled references',
             f'duplicate bundled resource: {bundled_target}'),
            (ROOT / '.agents/skills/booster-ai/SKILL.md', '../../../SKILL.md',
             'Codex registration is missing its canonical skill link',
             'Codex registration repeats its canonical skill link'),
        )
        completed_blocks = (
            ('ATX heading', ('# Heading',)),
            ('indented ATX heading', ('   ## Heading',)),
            ('thematic break', ('* * *',)),
            ('dash thematic break', ('---',)),
            ('asterisk break with one leading space', (' * * *',)),
            ('underscore break with two leading spaces', ('  _ _ _',)),
            ('dash break with three leading spaces', ('   - - -',)),
            ('backtick fence', ('``` example', 'Example', '````')),
            ('tilde fence', ('~~~', 'Example.', '~~~')),
            ('single-line block comment', ('<!-- Example -->',)),
            ('multiline block comment', ('<!--', 'Example', '--> \t')),
            ('heading ends list', ('- List item.', '# Outside')),
            ('comment ends list', ('- List item.', '<!-- Outside -->')),
        )
        for document, target, missing_error, duplicate_error in routes:
            frontmatter = document.read_text(encoding='utf-8').split('---\n', 2)[1]
            header = f'---\n{frontmatter}---\n'
            link = f'[Guide]({target})'
            expected = self._check_with_text(document, header + link)
            self.assertEqual(expected[0], 0)
            visible_prefixes = (
                ('paragraph continuation', ('Paragraph.',)),
                ('paragraph after a heading', ('# Heading', 'Paragraph.')),
                ('paragraph after a fence', ('~~~', 'Example.', '~~~', 'Paragraph.')),
                ('inline comment in paragraph', ('Paragraph <!-- inline -->',)),
                ('heading inside a list', ('- List item.', '  # Inside')),
                ('fence inside a list', ('- List item.', '  ~~~', '  Example.', '  ~~~')),
                ('comment inside a list', ('- List item.', '  <!-- Example -->')),
                ('thematic break inside a list', ('- List item.', '  ***')),
                ('possible equals underline', ('==',)),
                ('possible dash underline', ('--',)),
            )
            for newline in ('\n', '\r\n'):
                for case, lines in completed_blocks:
                    for indent in ('    ', '\t', '  \t'):
                        body = (*lines, indent + link)
                        with self.subTest(target=target, newline=newline, case=case, indent=indent,
                                          visible_link=False):
                            self.assertEqual(
                                self._check_with_text(document, header + newline.join(body)),
                                (1, {'error': missing_error}),
                            )
                        with self.subTest(target=target, newline=newline, case=case, indent=indent,
                                          visible_link=True):
                            self.assertEqual(
                                self._check_with_text(document, header + newline.join((*body, link))),
                                expected,
                            )
                for case, lines in visible_prefixes:
                    with self.subTest(target=target, newline=newline, case=case):
                        self.assertEqual(
                            self._check_with_text(document, header + newline.join((*lines, '    ' + link))),
                            expected,
                        )
                with self.subTest(target=target, newline=newline, case='genuine duplicate'):
                    lines = ('# Heading', '    example', link, '', link)
                    self.assertEqual(
                        self._check_with_text(document, header + newline.join(lines)),
                        (1, {'error': duplicate_error}),
                    )


    def test_indented_code_after_single_line_setext_headings_is_opaque(self):
        """Only a supported Setext heading starts adjacent indented code."""
        bundled_target = 'references/operating-algorithm.md'
        routes = (
            (ROOT / 'SKILL.md', bundled_target, 'no bundled references',
             f'duplicate bundled resource: {bundled_target}'),
            (ROOT / '.agents/skills/booster-ai/SKILL.md', '../../../SKILL.md',
             'Codex registration is missing its canonical skill link',
             'Codex registration repeats its canonical skill link'),
        )
        headings = (
            ('equals at start', (), 'Title', '==='),
            ('short dash at start', (), 'Title', '-'),
            ('indented title and underline', (), '   Title', '   -- \t'),
            ('after a blank line', ('Introduction.', ' \t'), '  Title', ' == \t'),
            ('after a definite list dedent', ('- Item.', ''), 'Title', '--'),
        )
        paragraph_prefixes = (
            ('lone equals', ('===',)),
            ('lone short dash', ('--',)),
            ('separator after a blank line', ('Introduction.', '', '===')),
            ('separator after an ATX heading', ('# Title', '--')),
            ('separator after a fence', ('```', 'Title', '```', '===')),
            ('separator after a comment', ('<!-- Note -->', '--')),
            ('separator after a multiline comment', ('<!--', '', 'Title -->', '===')),
            ('list heading', ('- Item.', '  Title', '  --')),
            ('list heading after a blank line', ('- Item.', '', '  Title', '  ===')),
            ('ordinary paragraph', ('Title',)),
            ('underline with trailing text', ('Title', '== text')),
            ('underline with mixed markers', ('Title', '=-=')),
        )
        for document, target, missing_error, duplicate_error in routes:
            frontmatter = document.read_text(encoding='utf-8').split('---\n', 2)[1]
            header = f'---\n{frontmatter}---\n'
            link = f'[Guide]({target})'
            visible = self._check_with_text(document, header + link)
            self.assertEqual(visible[0], 0)
            missing = (1, {'error': missing_error})
            duplicate = (1, {'error': duplicate_error})

            for newline in ('\n', '\r\n'):
                for case, prefix, title, underline in headings:
                    for indent in ('    ', '\t', '  \t'):
                        code = indent + link
                        cases = (
                            ('code only', (*prefix, title, underline, code), missing),
                            ('visible after code', (*prefix, title, underline, code, link), visible),
                            ('visible in title', (*prefix, f'{title} `{link}` {link}', underline, code), visible),
                            ('genuine duplicate', (*prefix, f'{title} {link}', underline, code, link), duplicate),
                        )
                        for location, lines, expected in cases:
                            with self.subTest(target=target, newline=newline, case=case, indent=indent,
                                              location=location):
                                self.assertEqual(
                                    self._check_with_text(document, header + newline.join(lines)),
                                    expected,
                                )

                for case, prefix in paragraph_prefixes:
                    with self.subTest(target=target, newline=newline, case=case):
                        lines = (*prefix, '    ' + link)
                        self.assertEqual(
                            self._check_with_text(document, header + newline.join(lines)),
                            visible,
                        )


    def test_indented_code_after_setext_headings_adjacent_to_completed_blocks_is_opaque(self):
        """A completed top-level block permits an adjacent single-line Setext heading."""
        bundled_target = 'references/operating-algorithm.md'
        routes = (
            (ROOT / 'SKILL.md', bundled_target, 'no bundled references',
             f'duplicate bundled resource: {bundled_target}'),
            (ROOT / '.agents/skills/booster-ai/SKILL.md', '../../../SKILL.md',
             'Codex registration is missing its canonical skill link',
             'Codex registration repeats its canonical skill link'),
        )
        completed_blocks = (
            ('ATX heading', ('# Previous',), 'Title', '=', '    '),
            ('thematic break', ('  * * *',), '   Title', '   -- \t', '\t'),
            ('backtick fence', ('``` text', 'Example', '```` \t'), ' Title', '==', '  \t'),
            ('tilde fence', ('~~~', 'Example', '~~~~'), 'Title', ' --', '    '),
            ('single-line comment', ('<!-- Previous --> \t',), '  Title', '===', '\t'),
            ('multiline comment', ('<!--', 'Example', '--> \t'), 'Title', '-', '  \t'),
            ('prior Setext heading', ('Previous', '==='), '   Title', '  --', '    '),
            ('stacked Setext headings', ('# Previous', 'First', '=', 'Second', '--'),
             'Third', '===', '\t'),
            ('definite list exit', ('- Item.', '# Previous'), 'Title', '--', '  \t'),
        )
        visible_prefixes = (
            ('lone equals after heading', ('# Previous', '===')),
            ('lone dash after fence', ('~~~', 'Example', '~~~', '--')),
            ('lone equals after comment', ('<!-- Previous -->', '==')),
            ('ordinary paragraph', ('# Previous', 'Paragraph.')),
            ('invalid underline', ('# Previous', 'Title', '- -')),
            ('comment closing line is not a title', ('<!--', '', 'Previous -->', '===')),
            ('possible list heading', ('- Item.', '  # Previous', '  Title', '  --')),
            ('possible list after fence', ('- Item.', '  ~~~', '  Example', '  ~~~',
                                          '  Title', '  ===')),
        )
        for document, target, missing_error, duplicate_error in routes:
            frontmatter = document.read_text(encoding='utf-8').split('---\n', 2)[1]
            header = f'---\n{frontmatter}---\n'
            link = f'[Guide]({target})'
            visible = self._check_with_text(document, header + link)
            self.assertEqual(visible[0], 0)
            missing = (1, {'error': missing_error})
            duplicate = (1, {'error': duplicate_error})

            for newline in ('\n', '\r\n'):
                for case, prefix, title, underline, indent in completed_blocks:
                    code = indent + link
                    cases = (
                        ('code only', (*prefix, title, underline, code), missing),
                        ('visible afterward', (*prefix, title, underline, code, link), visible),
                        ('visible in title', (*prefix, f'{title} `{link}` {link}', underline, code),
                         visible),
                        ('genuine duplicate', (*prefix, f'{title} {link}', underline, code, link),
                         duplicate),
                    )
                    for location, lines, expected in cases:
                        with self.subTest(target=target, newline=newline, case=case, location=location):
                            self.assertEqual(
                                self._check_with_text(document, header + newline.join(lines)),
                                expected,
                            )

                for case, prefix in visible_prefixes:
                    with self.subTest(target=target, newline=newline, case=case):
                        lines = (*prefix, '    ' + link)
                        self.assertEqual(
                            self._check_with_text(document, header + newline.join(lines)),
                            visible,
                        )

                for opener in ('<!--', '``` example', '~~~'):
                    with self.subTest(target=target, newline=newline, unclosed=opener):
                        lines = (opener, 'Title ' + link, '===', '    ' + link)
                        self.assertEqual(
                            self._check_with_text(document, header + newline.join(lines)),
                            missing,
                        )

    def test_outer_list_items_bound_multiline_route_labels(self):
        """Keep complete routes within an item and reject labels spanning items."""
        routes = (
            (self._check_bundled_body, 'references/operating-algorithm.md',
             'no bundled references'),
            (self._check_registration_body, '../../../SKILL.md',
             'Codex registration is missing its canonical skill link'),
        )
        for check, target, missing_error in routes:
            link = f'[Guide]({target})'
            ending = f'continued]({target})'
            visible = check(link)
            self.assertEqual(visible[0], 0)
            missing = (1, {'error': missing_error})
            interrupted_labels = (
                ('bullet siblings', ('- [Open', f'- Another item]({target})')),
                ('ordered siblings', ('1. [Open', f'2. Another item]({target})')),
                ('bullet interrupts paragraph', ('[Open', f'- Another item]({target})')),
                ('first ordinal interrupts paragraph', ('[Open', f'1. {ending}')),
                ('list starts at two after blank', (
                    'Introduction.', '', '2. [Open', f'3. Another item]({target})',
                )),
            )
            complete_labels = (
                ('bullet item continuation', ('- [Open', f'  {ending}')),
                ('ordered item continuation', ('1. [Open', f'   {ending}')),
                ('item two continuation after blank', ('Introduction.', '', '2. [Open', f'   {ending}')),
                ('noninitial ordinals in paragraph', ('[Open', '2. ordinary text', f'3. {ending}')),
                ('lazy quote continuation', ('> [Open', ending)),
                ('backtick in previous item', ('1. Before `', f'2. {link}`')),
                ('inline HTML in previous item', ('1. Before <span title="', f'2. {link}">')),
            )
            same_item_code_span = ('1. Before `', f'   {link}`')
            for newline in ('\n', '\r\n'):
                for case, lines in interrupted_labels:
                    with self.subTest(target=target, newline=newline, case=case, visible=False):
                        self.assertEqual(check(newline.join(lines)), missing)
                    with self.subTest(target=target, newline=newline, case=case, visible=True):
                        self.assertEqual(check(newline.join((*lines, '', link))), visible)
                for case, lines in complete_labels:
                    with self.subTest(target=target, newline=newline, case=case):
                        self.assertEqual(check(newline.join(lines)), visible)
                with self.subTest(target=target, newline=newline, case='backticks in same item'):
                    self.assertEqual(check(newline.join(same_item_code_span)), missing)


class SelfCheckRootCliTests(unittest.TestCase):
    """Check root selection at the CLI boundary without a package fixture."""

    def test_omitted_and_single_roots_reach_self_check(self):
        root = ' selected package '
        cases = (([], str(ROOT)), (['--root', root], root))
        for options, expected_root in cases:
            with (
                self.subTest(options=options),
                patch.object(sys, 'argv', ['booster.py', 'self-check', *options]),
                patch.object(b, 'self_check', return_value={'valid': True}) as check,
                redirect_stdout(io.StringIO()) as stdout,
                redirect_stderr(io.StringIO()) as stderr,
            ):
                self.assertEqual(b.main(), 0)
                check.assert_called_once_with(expected_root)
                self.assertEqual(json.loads(stdout.getvalue()), {'valid': True})
                self.assertEqual(stderr.getvalue(), '')

    def test_invalid_roots_stop_before_self_check(self):
        first, second = 'first-private-root', 'second-private-root'
        cases = (
            ['--root='],
            ['--root= '],
            ['--root=\t'],
            ['--root', first, f'--root={first}'],
            ['--root', first, '--root', second],
        )
        for options in cases:
            with (
                self.subTest(options=options),
                patch.object(sys, 'argv', ['booster.py', 'self-check', *options]),
                patch.object(b, 'self_check', return_value={'valid': True}) as check,
                redirect_stdout(io.StringIO()) as stdout,
                redirect_stderr(io.StringIO()) as stderr,
            ):
                with self.assertRaises(SystemExit) as error:
                    b.main()
                self.assertEqual(error.exception.code, 2)
                check.assert_not_called()
                self.assertEqual(stdout.getvalue(), '')
                output = stderr.getvalue()
                diagnostic = output.partition('error:')[2].strip()
                self.assertEqual(diagnostic, '--root may be supplied only once with a nonempty value')
                self.assertNotIn(first, output)
                self.assertNotIn(second, output)

    def test_later_selected_self_check_redacts_arguments_before_dispatch(self):
        marker = 'sample'
        invalid = 'invalid arguments. Use --help for usage.'
        unknown = 'unrecognized arguments. Use --help for usage.'
        required = 'argument --root: expected one argument'
        options = (
            (['-h' + marker], invalid),
            (['-hh' + marker], invalid),
            (['-h=' + marker], invalid),
            (['--help=' + marker], invalid),
            (['--unexpected=' + marker], unknown),
            ([marker], unknown),
            (['--', '-h' + marker], unknown),
            (['--root', '-h' + marker], required),
        )
        cases = [(['--unused', 'self-check', *args], expected) for args, expected in options]
        cases.append((['--unused=' + marker, 'self-check', '--root=.'], unknown))
        for operands, expected in cases:
            with (
                self.subTest(operands=operands),
                patch.object(sys, 'argv', ['booster.py', *operands]),
                patch.object(b, 'self_check') as check,
                redirect_stdout(io.StringIO()) as stdout,
                redirect_stderr(io.StringIO()) as stderr,
                self.assertRaises(SystemExit) as error,
            ):
                b.main()
            check.assert_not_called()
            self.assertEqual(error.exception.code, 2)
            self.assertEqual(stdout.getvalue(), '')
            diagnostic = stderr.getvalue()
            self.assertEqual(diagnostic.splitlines()[-1], 'booster.py self-check: error: ' + expected)
            self.assertNotIn(marker, diagnostic)

    def test_abbreviated_or_unknown_options_stop_before_self_check(self):
        marker = 'synthetic-private-option'
        cases = (
            ['--roo', marker],
            [f'--roo={marker}'],
            ['--root', 'selected package', f'--unexpected={marker}'],
            [f'--help={marker}'],
            [f'-h{marker}'],
            ['--root'],
            [f'--unexpected={marker}', '--help'],
        )
        for options in cases:
            with (
                self.subTest(options=options),
                patch.object(sys, 'argv', ['booster.py', 'self-check', *options]),
                patch.object(b, 'self_check', return_value={'valid': True}) as check,
                redirect_stdout(io.StringIO()) as stdout,
                redirect_stderr(io.StringIO()) as stderr,
            ):
                with self.assertRaises(SystemExit) as error:
                    b.main()
                self.assertEqual(error.exception.code, 2)
                check.assert_not_called()
                self.assertEqual(stdout.getvalue(), '')
                output = stderr.getvalue()
                self.assertEqual(
                    output.partition('error:')[2].strip(),
                    'unrecognized arguments. Use --help for usage.',
                )
                self.assertNotIn(marker, output)


class InitializerHelpCliTests(unittest.TestCase):
    def test_exact_root_commands_reject_abbreviations_and_attached_help(self):
        marker = 'neutral-option-value'
        root = ['--root', 'selected-project']
        missing_root = 'the following arguments are required: --root'
        leftovers = 'unrecognized arguments. Use --help for usage.'
        help_value = 'help option does not accept a value'
        cases = [
            (['--r', marker], missing_root),
            ([f'--ro={marker}'], missing_root),
            (['--roo=--'], missing_root),
            ([*root, '--hel'], leftovers),
        ]
        cases.extend(
            ([*root, option + '=' + value], help_value)
            for option in ('--h', '--he', '--hel', '--help') for value in (marker, '')
        )
        for command, handler in (('schema-status', 'schema_status'), ('partials-init', 'partials_init')):
            for prefix in ([], ['--unused-root-option']):
                for flags, diagnostic in cases:
                    with (
                        self.subTest(command=command, prefix=prefix, flags=flags),
                        patch.object(sys, 'argv', ['booster.py', *prefix, command, *flags]),
                        patch.object(b, handler, side_effect=AssertionError) as dispatch,
                        redirect_stdout(io.StringIO()) as stdout,
                        redirect_stderr(io.StringIO()) as stderr,
                        self.assertRaises(SystemExit) as error,
                    ):
                        b.main()
                    dispatch.assert_not_called()
                    self.assertEqual(error.exception.code, 2)
                    self.assertEqual(stdout.getvalue(), '')
                    self.assertTrue(stderr.getvalue().endswith(f'booster.py {command}: error: {diagnostic}\n'))
                    self.assertNotIn(marker, stderr.getvalue())

    def test_selected_initializers_refuse_attached_help_before_dispatch(self):
        value = 'opaque-help-operand'
        flags = (f'--help={value}', f'--hel={value}', f'-h{value}', f'-h={value}',
                 f'-hh{value}', '--help=', '-h=')
        for command in ('partials-init', 'workspace-init'):
            for prefix in ((), ('--unexpected-root',)):
                for flag in flags:
                    argv = ['booster.py', *prefix, command, '--root', 'selected-project', flag]
                    with (
                        self.subTest(argv=argv),
                        patch.object(sys, 'argv', argv),
                        patch.object(b, 'partials_init') as initialize_partials,
                        patch.object(b, 'workspace_init') as initialize_workspace,
                        redirect_stdout(io.StringIO()) as stdout,
                        redirect_stderr(io.StringIO()) as stderr,
                    ):
                        with self.assertRaises(SystemExit) as error:
                            b.main()
                        initialize_partials.assert_not_called()
                        initialize_workspace.assert_not_called()
                        self.assertEqual(error.exception.code, 2)
                        self.assertEqual(stdout.getvalue(), '')
                        self.assertTrue(stderr.getvalue().startswith(f'usage: booster.py {command} '))
                        self.assertTrue(stderr.getvalue().endswith(
                            f'booster.py {command}: error: help option does not accept a value\n'
                        ))
                        self.assertNotIn(value, stderr.getvalue())


class WorkspaceInitRootCliTests(unittest.TestCase):
    def test_attached_workspace_help_prefixes_keep_parser_precedence(self):
        root = ['--root', 'selected-project']
        marker = 'neutral-help-value'
        for name in ('--h', '--he', '--hel', '--help'):
            for value in (marker, ''):
                option = name + '=' + value
                cases = (
                    ([*root, option], 2, 'help option does not accept a value'),
                    (['--help', option], 0, ''),
                    (['--schema', option], 2, 'argument --schema: expected one argument'),
                    ([*root, '--', option], 2, 'unrecognized arguments. Use --help for usage.'),
                )
                for flags, status, diagnostic in cases:
                    with (
                        self.subTest(flags=flags),
                        patch.object(sys, 'argv', ['booster.py', 'workspace-init', *flags]),
                        patch.object(b, 'workspace_init', side_effect=AssertionError) as initialize,
                        redirect_stdout(io.StringIO()) as stdout,
                        redirect_stderr(io.StringIO()) as stderr,
                        self.assertRaises(SystemExit) as error,
                    ):
                        b.main()
                    initialize.assert_not_called()
                    self.assertEqual(error.exception.code, status)
                    if status == 0:
                        self.assertTrue(stdout.getvalue().startswith('usage: booster.py workspace-init '))
                        self.assertEqual(stderr.getvalue(), '')
                    else:
                        self.assertEqual(stdout.getvalue(), '')
                        self.assertTrue(stderr.getvalue().endswith(
                            f'booster.py workspace-init: error: {diagnostic}\n'
                        ))
                    self.assertNotIn(marker, stdout.getvalue() + stderr.getvalue())

    def test_selected_workspace_init_requires_complete_option_names(self):
        value = 'neutral-option-value'
        root = ['--root', 'selected-project']
        leftovers = 'unrecognized arguments. Use --help for usage.'
        cases = (
            ([f'--roo={value}'], 'the following arguments are required: --root'),
            ([*root, f'--records-existin={value}'], leftovers),
            ([*root, '--create-record'], leftovers),
            ([*root, f'--schem={value}'], leftovers),
        )
        for flags, diagnostic in cases:
            with (
                self.subTest(flags=flags),
                patch.object(sys, 'argv', ['booster.py', 'workspace-init', *flags]),
                patch.object(b, 'workspace_init', side_effect=AssertionError) as initialize,
                redirect_stdout(io.StringIO()) as stdout,
                redirect_stderr(io.StringIO()) as stderr,
                self.assertRaises(SystemExit) as error,
            ):
                b.main()
            initialize.assert_not_called()
            self.assertEqual(error.exception.code, 2)
            self.assertEqual(stdout.getvalue(), '')
            self.assertTrue(stderr.getvalue().endswith(f'booster.py workspace-init: error: {diagnostic}\n'))
            self.assertNotIn(value, stderr.getvalue())

    def test_selected_workspace_init_redacts_remaining_arguments(self):
        operand = 'opaque-workspace-operand'
        root = ['--root', 'selected-project']
        cases = (
            ([], [operand]),
            ([], [f'--unexpected={operand}']),
            ([], ['--', operand]),
            ([f'--unexpected-root={operand}'], []),
            (['--unexpected-root'], [operand]),
            (['--unexpected-root'], [f'--unexpected={operand}']),
        )
        for prefix, remaining in cases:
            with (
                self.subTest(prefix=prefix, remaining=remaining),
                patch.object(sys, 'argv', ['booster.py', *prefix, 'workspace-init', *root, *remaining]),
                patch.object(b, 'workspace_init') as initialize,
                redirect_stdout(io.StringIO()) as stdout,
                redirect_stderr(io.StringIO()) as stderr,
            ):
                with self.assertRaises(SystemExit) as error:
                    b.main()
                initialize.assert_not_called()
                self.assertEqual(error.exception.code, 2)
                self.assertEqual(stdout.getvalue(), '')
                self.assertTrue(stderr.getvalue().startswith('usage: booster.py workspace-init '))
                self.assertTrue(stderr.getvalue().endswith(
                    'booster.py workspace-init: error: unrecognized arguments. Use --help for usage.\n'
                ))
                self.assertNotIn(operand, stderr.getvalue())


class SchemaStatusRootCliTests(unittest.TestCase):
    """Exercise schema-status argument selection without a workspace fixture."""

    def test_single_root_reaches_schema_status_unchanged(self):
        root = ' selected project '
        report = {'acceptance_verified': False}
        with (
            patch.object(sys, 'argv', ['booster.py', 'schema-status', '--root', root]),
            patch.object(b, 'schema_status', return_value=report) as check,
            redirect_stdout(io.StringIO()) as stdout,
            redirect_stderr(io.StringIO()) as stderr,
        ):
            self.assertEqual(b.main(), 0)

        check.assert_called_once_with(root)
        self.assertEqual(json.loads(stdout.getvalue()), report)
        self.assertEqual(stderr.getvalue(), '')

    def test_attached_help_values_stay_with_selected_schema_status(self):
        for prefix in ([], ['--unknown-root-option']):
            for option in ('--help=sample', '-h=sample', '-hsample', '--help=', '-h='):
                with (
                    self.subTest(prefix=prefix, option=option),
                    patch.object(sys, 'argv', ['booster.py', *prefix, 'schema-status', option]),
                    patch.object(b, 'schema_status') as check,
                    redirect_stdout(io.StringIO()) as stdout,
                    redirect_stderr(io.StringIO()) as stderr,
                ):
                    with self.assertRaises(SystemExit) as error:
                        b.main()
                    self.assertEqual(error.exception.code, 2)
                    check.assert_not_called()
                    self.assertEqual(stdout.getvalue(), '')
                    self.assertEqual(stderr.getvalue(),
                                     'usage: booster.py schema-status [-h] --root ROOT\n'
                                     'booster.py schema-status: error: help option does not accept a value\n')

    def test_selected_schema_status_redacts_remaining_arguments(self):
        marker = 'sample'
        selected = ['schema-status', '--root', 'selected-project']
        extras = ([marker], [f'--unexpected={marker}'], ['--unexpected', marker], ['--', marker])
        cases = [[*prefix, *selected, *args] for prefix in ([], ['--unused']) for args in extras]
        cases.append([f'--unused={marker}', *selected])
        for operands in cases:
            with (
                self.subTest(operands=operands),
                patch.object(sys, 'argv', ['booster.py', *operands]),
                patch.object(b, 'schema_status') as check,
                redirect_stdout(io.StringIO()) as stdout,
                redirect_stderr(io.StringIO()) as stderr,
                self.assertRaises(SystemExit) as error,
            ):
                b.main()
            check.assert_not_called()
            self.assertEqual(error.exception.code, 2)
            self.assertEqual(stdout.getvalue(), '')
            self.assertEqual(stderr.getvalue(),
                             'usage: booster.py schema-status [-h] --root ROOT\n'
                             'booster.py schema-status: error: '
                             'unrecognized arguments. Use --help for usage.\n')

    def test_equals_bound_double_dash_is_forwarded_as_literal_schema_root(self):
        report = {'acceptance_verified': False}
        for option in ('--root=--', '--root=--hel=literal-root'):
            with (
                self.subTest(option=option),
                patch.object(sys, 'argv', ['booster.py', 'schema-status', option]),
                patch.object(b, 'schema_status', return_value=report) as check,
                redirect_stdout(io.StringIO()) as stdout,
                redirect_stderr(io.StringIO()) as stderr,
            ):
                self.assertEqual(b.main(), 0)
            check.assert_called_once_with(option.split('=', 1)[1])
            self.assertEqual(json.loads(stdout.getvalue()), report)
            self.assertEqual(stderr.getvalue(), '')

    def test_invalid_roots_stop_before_schema_status(self):
        first, second = 'first-private-root', 'second-private-root'
        cases = (
            [],
            ['--root='],
            ['--root= '],
            ['--root', first, f'--root={first}'],
            ['--root', first, '--root', second],
            ['--root', second, '--root', first],
        )
        for options in cases:
            with (
                self.subTest(options=options),
                patch.object(sys, 'argv', ['booster.py', 'schema-status', *options]),
                patch.object(b, 'schema_status') as check,
                redirect_stdout(io.StringIO()) as stdout,
                redirect_stderr(io.StringIO()) as stderr,
            ):
                with self.assertRaises(SystemExit) as error:
                    b.main()
                self.assertEqual(error.exception.code, 2)
                check.assert_not_called()
                self.assertEqual(stdout.getvalue(), '')
                diagnostic = ('--root may be supplied only once with a nonempty value'
                              if options else 'the following arguments are required: --root')
                self.assertEqual(stderr.getvalue(),
                                 'usage: booster.py schema-status [-h] --root ROOT\n'
                                 f'booster.py schema-status: error: {diagnostic}\n')


class SchemaStatusReadCliTests(unittest.TestCase):
    def test_schema_input_read_error_identifies_the_failed_digest(self):
        root = Path('selected-project')
        provenance = '_boosterAI/algorithm.provenance.json'
        source = 'source/algorithm-origin.md'
        working = '_boosterAI/algorithm.md'
        recorded = 'a' * 64
        record = json.dumps({'source': source, 'source_sha256': recorded})
        argv = ['booster.py', 'schema-status', '--root', str(root)]
        cases = (
            ((FileNotFoundError(2, 'private source detail', str(root / source)),),
             (source,), 'schema source unreadable'),
            ((recorded, PermissionError(13, 'private working detail', str(root / working))),
             (source, working), 'schema working copy unreadable'),
        )
        for effects, paths, diagnostic in cases:
            with (
                self.subTest(diagnostic=diagnostic),
                patch.object(sys, 'argv', argv),
                patch.object(b, 'checked_root', return_value=root),
                patch.object(b, 'checked', side_effect=lambda base, name: base / name) as checked,
                patch.object(Path, 'read_text', autospec=True, return_value=record) as read_provenance,
                patch.object(b, '_schema_status_digest', side_effect=effects) as digest,
                redirect_stdout(io.StringIO()) as stdout,
                redirect_stderr(io.StringIO()) as stderr,
            ):
                self.assertEqual(b.main(), 1)
                self.assertEqual([item.args for item in checked.call_args_list],
                                 [(root, provenance), (root, source), (root, working)])
                read_provenance.assert_called_once_with(root / provenance, encoding='utf-8')
                self.assertEqual([item.args for item in digest.call_args_list],
                                 [(root / path, label) for path, label in zip(paths, ('source', 'working copy'))])
                self.assertEqual(stdout.getvalue(), json.dumps({'error': diagnostic}) + '\n')
                self.assertEqual(stderr.getvalue(), '')

    def test_unsupported_json_numbers_stop_before_selecting_schema_files(self):
        root = Path('selected-project')
        relative = '_boosterAI/algorithm.provenance.json'
        provenance = root / relative
        prefix = json.dumps({'source': 'source.md', 'source_sha256': 'a' * 64})[:-1]
        non_finite = 'non-finite JSON number'
        cases = [
            (token, token, non_finite)
            for token in ('NaN', 'Infinity', '-Infinity', '1e309', '-1e309')
        ]
        get_limit = getattr(sys, 'get_int_max_str_digits', None)
        if get_limit and get_limit():
            digits = '9' * (get_limit() + 1)
            diagnostic = 'JSON integer exceeds the supported digit limit'
            cases.extend((
                ('oversized integer', digits, diagnostic),
                ('oversized negative integer', '-' + digits, diagnostic),
            ))
        for case, token, diagnostic in cases:
            with (
                self.subTest(case=case),
                patch.object(sys, 'argv', ['booster.py', 'schema-status', '--root', str(root)]),
                patch.object(b, 'checked_root', return_value=root),
                patch.object(b, 'checked', return_value=provenance) as checked,
                patch.object(Path, 'read_text', autospec=True,
                             return_value=prefix + ',"annotation":{"value":' + token + '}}') as read_text,
                patch.object(b, '_schema_status_digest') as digest,
                redirect_stdout(io.StringIO()) as stdout,
                redirect_stderr(io.StringIO()) as stderr,
            ):
                self.assertEqual(b.main(), 1)
            checked.assert_called_once_with(root, relative)
            read_text.assert_called_once_with(provenance, encoding='utf-8')
            digest.assert_not_called()
            self.assertEqual(json.loads(stdout.getvalue()), {'error': diagnostic})
            self.assertEqual(stderr.getvalue(), '')

    def test_incomplete_schema_reads_are_rejected(self):
        root = workspace(self)
        source = root / 'fixture-schema.md'
        owned = root / '_boosterAI'
        owned.mkdir()
        working = owned / 'algorithm.md'
        content = b'0123456789'
        source.write_bytes(content)
        working.write_bytes(content)
        (owned / 'algorithm.provenance.json').write_text(json.dumps({
            'source': source.name,
            'source_sha256': hashlib.sha256(content[:-1]).hexdigest(),
        }), encoding='utf-8')
        read_bytes = Path.read_bytes
        for label, target in (('source', source), ('working copy', working)):
            def short_read(path):
                value = read_bytes(path)
                return value[:-1] if path == target else value

            with (
                self.subTest(label=label),
                patch.object(sys, 'argv', ['booster.py', 'schema-status', '--root', str(root)]),
                patch.object(Path, 'read_bytes', short_read),
                redirect_stdout(io.StringIO()) as stdout,
                redirect_stderr(io.StringIO()) as stderr,
            ):
                self.assertEqual(b.main(), 1)
                self.assertEqual(json.loads(stdout.getvalue()), {
                    'error': f'schema {label} read length mismatch',
                })
                self.assertEqual(stderr.getvalue(), '')


class CollectorTests(unittest.TestCase):
    def setUp(self):
        self.root=workspace(self)
        (self.root/'.booster-tmp').mkdir();self.file=self.root/'.booster-tmp/out.txt';self.file.write_text('owned scratch')
        self.item={'path':'.booster-tmp/out.txt','owner':'test','inactive':True,'retain':False,'expires_at':'2020-01-01T00:00:00Z','sha256':hashlib.sha256(self.file.read_bytes()).hexdigest()}
        self.save()
    def save(self):(self.root/'manifest.json').write_text(json.dumps({'owner':'test','files':[self.item]}))
    def run_gc(self,apply=False):return b.collect(str(self.root),'manifest.json','test',apply)
    def test_dry_run(self):
        self.assertEqual(len(self.run_gc()['eligible']),1);self.assertTrue(self.file.exists())
    def test_actual_move_and_recovery(self):
        result=self.run_gc(True);self.assertFalse(self.file.exists());self.assertEqual(len(result['moved']),1)
        self.assertEqual((self.root/result['moved'][0]['destination']).read_text(),'owned scratch')
        self.assertTrue((self.root/result['recovery']).is_file())
        mapping=json.loads((self.root/result['recovery']).read_text())
        original=b.checked(self.root,mapping[0]['source']); saved=b.checked(self.root,mapping[0]['destination'])
        self.assertFalse(original.exists());self.assertEqual(b.digest(saved),mapping[0]['sha256'])
        saved.rename(original)
        self.assertEqual(original.read_text(),'owned scratch')
    def test_retained_active_unexpired_changed(self):
        original=self.item.copy()
        for field,value in [('retain',True),('inactive',False),('expires_at','2999-01-01T00:00:00Z'),('sha256','changed'),('owner','other'),('path','../outside')]:
            self.item=original.copy();self.item[field]=value;self.save()
            self.assertEqual(self.run_gc(True)['moved'],[]);self.assertTrue(self.file.exists())
    def test_lock(self):
        (self.root/'.booster-gc.lock').write_text('other owner')
        with self.assertRaises(FileExistsError):self.run_gc(True)
        self.assertTrue(self.file.exists());self.assertEqual((self.root/'.booster-gc.lock').read_text(),'other owner')
    def test_collector_preserves_changed_lock_content(self):
        lock=self.root/'.booster-gc.lock';original_rename=Path.rename
        def changed(path,destination):
            lock.write_bytes(b'changed by fixture writer')
            return original_rename(path,destination)
        with patch.object(Path,'rename',changed):
            with self.assertRaisesRegex(ValueError,'collector lock content changed'):self.run_gc(True)
        self.assertEqual(lock.read_bytes(),b'changed by fixture writer')
        mapping_path=next((self.root/'.booster-quarantine').glob('*/recovery.json'))
        mapping=json.loads(mapping_path.read_text(encoding='utf-8'))
        saved=self.root/mapping[0]['destination'];self.assertEqual(saved.read_text(),'owned scratch')
        saved.rename(self.file)
        with self.assertRaises(FileExistsError):self.run_gc(True)
        self.assertEqual(lock.read_bytes(),b'changed by fixture writer')
    def test_collector_preserves_replacement_lock(self):
        lock=self.root/'.booster-gc.lock';original=self.root/'original-owned-lock';original_rename=Path.rename
        def replaced(path,destination):
            os.replace(lock,original);lock.write_bytes(b'replacement fixture owner')
            return original_rename(path,destination)
        with patch.object(Path,'rename',replaced):
            with self.assertRaisesRegex(ValueError,'collector lock identity changed'):self.run_gc(True)
        self.assertEqual(lock.read_bytes(),b'replacement fixture owner');self.assertTrue(original.is_file())
    def test_collector_stops_following_moves_after_lock_change(self):
        second=self.root/'.booster-tmp/second.txt';second.write_text('second owned scratch')
        item=dict(self.item,path='.booster-tmp/second.txt',sha256=hashlib.sha256(second.read_bytes()).hexdigest())
        (self.root/'manifest.json').write_text(json.dumps({'owner':'test','files':[self.item,item]}))
        lock=self.root/'.booster-gc.lock';original_rename=Path.rename;calls=[]
        def changed(path,destination):
            result=original_rename(path,destination);calls.append(path)
            lock.write_bytes(b'changed by fixture writer')
            return result
        with patch.object(Path,'rename',changed):
            with self.assertRaisesRegex(ValueError,'collector lock content changed'):self.run_gc(True)
        self.assertEqual(len(calls),1);self.assertFalse(self.file.exists());self.assertTrue(second.is_file())
        self.assertEqual(lock.read_bytes(),b'changed by fixture writer')
        self.assertEqual(len(list((self.root/'.booster-quarantine').glob('*/recovery.json'))),1)
    def test_collector_preserves_hardlinked_lock(self):
        lock=self.root/'.booster-gc.lock';alias=self.root/'lock-alias';original_rename=Path.rename
        def linked(path,destination):
            alias.hardlink_to(lock)
            return original_rename(path,destination)
        with patch.object(Path,'rename',linked):
            with self.assertRaisesRegex(ValueError,'collector lock link/reparse forbidden'):self.run_gc(True)
        self.assertTrue(lock.is_file());self.assertEqual(lock.read_bytes(),alias.read_bytes())
    def test_collector_lock_initialization_preserves_permission_denial(self):
        with patch.object(b.os,'write',side_effect=PermissionError('fixture access denied')):
            with self.assertRaisesRegex(PermissionError,'fixture access denied'):self.run_gc(True)
        self.assertTrue((self.root/'.booster-gc.lock').is_file());self.assertTrue(self.file.is_file())
        self.assertFalse((self.root/'.booster-quarantine').exists())
    def test_gc_cli_reports_reconciliation_for_existing_lock(self):
        lock=self.root/'.booster-gc.lock';lock.write_text('retained owner')
        cli=subprocess.run([sys.executable,'-I','-S','-B',str(ROOT/'scripts/booster.py'),'gc-apply','--root',str(self.root),'--manifest','manifest.json','--owner','test'],capture_output=True,text=True)
        self.assertEqual(cli.returncode,1,cli.stdout+cli.stderr)
        result=json.loads(cli.stdout);self.assertTrue(result['reconciliation_required'])
        self.assertEqual(result['error_type'],'FileExistsError');self.assertEqual(result['effect'],'UNKNOWN');self.assertEqual(lock.read_text(),'retained owner')
        self.assertTrue(self.file.is_file())
    def test_gc_cli_reports_unknown_after_partial_move(self):
        code='''import importlib.util, sys\nfrom pathlib import Path\nspec=importlib.util.spec_from_file_location("booster_fixture",sys.argv[1]); module=importlib.util.module_from_spec(spec); spec.loader.exec_module(module)\nroot=Path(sys.argv[2]); original=Path.rename\ndef changed(path,destination):\n    result=original(path,destination); (root/".booster-gc.lock").write_bytes(b"changed by fixture writer"); return result\nPath.rename=changed\nsys.argv=[sys.argv[1],"gc-apply","--root",str(root),"--manifest","manifest.json","--owner","test"]\nraise SystemExit(module.main())\n'''
        cli=subprocess.run([sys.executable,'-I','-S','-B','-c',code,str(ROOT/'scripts/booster.py'),str(self.root)],capture_output=True,text=True)
        self.assertEqual(cli.returncode,1,cli.stdout+cli.stderr)
        result=json.loads(cli.stdout);self.assertTrue(result['reconciliation_required']);self.assertEqual(result['effect'],'UNKNOWN')
        self.assertEqual(result['error_type'],'ValueError');self.assertEqual((self.root/'.booster-gc.lock').read_bytes(),b'changed by fixture writer')
        self.assertFalse(self.file.exists());self.assertEqual(len(list((self.root/'.booster-quarantine').glob('*/recovery.json'))),1)
    def test_gc_cli_preserves_first_permission_denial_when_lock_also_changes(self):
        code='''import importlib.util, sys\nfrom pathlib import Path\nspec=importlib.util.spec_from_file_location("booster_fixture",sys.argv[1]); module=importlib.util.module_from_spec(spec); spec.loader.exec_module(module)\nroot=Path(sys.argv[2])\ndef denied(path,destination):\n    (root/".booster-gc.lock").write_bytes(b"changed by fixture writer"); raise PermissionError("fixture access denied")\nPath.rename=denied\nsys.argv=[sys.argv[1],"gc-apply","--root",str(root),"--manifest","manifest.json","--owner","test"]\nraise SystemExit(module.main())\n'''
        cli=subprocess.run([sys.executable,'-I','-S','-B','-c',code,str(ROOT/'scripts/booster.py'),str(self.root)],capture_output=True,text=True)
        self.assertEqual(cli.returncode,1,cli.stdout+cli.stderr)
        result=json.loads(cli.stdout);self.assertTrue(result['reconciliation_required'])
        self.assertEqual(result['first_error_type'],'PermissionError');self.assertIn('fixture access denied',result['first_error'])
        self.assertTrue(self.file.exists());self.assertEqual((self.root/'.booster-gc.lock').read_bytes(),b'changed by fixture writer')
    @unittest.skipUnless(sys.platform=='win32','Windows junction test')
    def test_checked_refuses_broken_junction(self):
        target=self.root/'junction-target';target.mkdir();junction=self.root/'broken-junction'
        made=subprocess.run(['cmd','/c','mklink','/J',str(junction),str(target)],capture_output=True,text=True)
        self.assertEqual(made.returncode,0,made.stdout+made.stderr);self.addCleanup(junction.rmdir)
        target.rmdir()
        with self.assertRaisesRegex(ValueError,'links/reparse'):b.checked(self.root,'broken-junction/item')
    def test_hardlink(self):
        (self.root/'.booster-tmp/alias.txt').hardlink_to(self.file)
        self.assertEqual(self.run_gc(True)['moved'],[])
    def test_cli_nested_error_json(self):
        p=plan();p['next']=None;p['nodes'][0].update(status='verified',evidence=None)
        target=self.root/'invalid-plan.json';target.write_text(json.dumps(p))
        result=subprocess.run([sys.executable,'-B',str(ROOT/'scripts/booster.py'),'validate',str(target)],capture_output=True,text=True)
        self.assertEqual(result.returncode,1)
        self.assertEqual(json.loads(result.stdout),{'error':'evidence must be object'})
        self.assertEqual(result.stderr,'')
    def test_malformed_manifest(self):
        for value in (None, [], {'owner':'test','files':[None]}):
            (self.root/'manifest.json').write_text(json.dumps(value))
            with self.subTest(manifest=value),self.assertRaises(ValueError): self.run_gc(True)
            self.assertTrue(self.file.exists())
    def test_self_check_without_site_packages(self):
        result=subprocess.run([sys.executable,'-I','-S','-B',str(ROOT/'scripts/booster.py'),'self-check'],capture_output=True,text=True)
        self.assertEqual(result.returncode,0,result.stdout+result.stderr)
        outcome=json.loads(result.stdout)
        self.assertEqual(outcome['validator'],'bundled-stdlib')
        self.assertEqual(outcome['codex_repo_registration'],'present_valid')
        self.assertEqual(outcome['canonical_source_sha256'],hashlib.sha256((ROOT/'SKILL.md').read_bytes()).hexdigest())
        self.assertEqual(outcome['canonical_source_sha256'],outcome['registration_target_sha256'])
        self.assertEqual(outcome['python_version'],'.'.join(str(n) for n in sys.version_info[:3]))
        self.assertFalse(outcome['agent_discovery_verified'])
    def test_codex_registration_rejects_mismatches(self):
        canonical=(ROOT/'SKILL.md').read_text(encoding='utf-8').split('---\n',2)[1]
        expected={line.partition(':')[0]:line.partition(':')[2].strip() for line in canonical.splitlines()}
        entry=(ROOT/'.agents/skills/booster-ai/SKILL.md').read_text(encoding='utf-8')
        self.assertTrue(b.check_codex_entry(entry,expected))
        for changed in (entry.replace('name: booster-ai','name: different'),
                        entry.replace('../../../SKILL.md','../../../missing.md'),
                        entry.replace('description: ', 'description: changed ', 1),
                        entry.replace('name: booster-ai\n', 'name: booster-ai\nname: booster-ai\n',1)):
            with self.subTest(change=changed[:90]),self.assertRaises(ValueError):
                b.check_codex_entry(changed,expected)
    def test_self_check_reports_missing_and_broken_registration(self):
        target=self.root/'portable-copy';target.mkdir()
        for name in ('SKILL.md','README.md'):
            shutil.copy2(ROOT/name,target/name)
        for name in ('scripts','references','tests','solutions'):
            shutil.copytree(ROOT/name,target/name)
        missing=b.self_check(target)
        self.assertEqual(missing['codex_repo_registration'],'not_present')
        self.assertIsNone(missing['registration_target_sha256'])
        self.assertFalse(missing['agent_discovery_verified'])
        entry=target/'.agents/skills/booster-ai/SKILL.md';entry.parent.mkdir(parents=True)
        entry.write_text('---\nname: broken\ndescription: broken\n---\n',encoding='utf-8')
        with self.assertRaisesRegex(ValueError,'metadata differs'):
            b.self_check(target)
    def test_self_check_missing_resource(self):
        target=self.root/'skill-fixture';target.mkdir()
        (target/'SKILL.md').write_text('---\nname: booster-ai\ndescription: test\n---\n[missing](references/missing.md)\n')
        with self.assertRaisesRegex(ValueError,'missing bundled resource'):b.self_check(target)
    @unittest.skipUnless(sys.platform=='win32','Windows junction test')
    def test_self_check_rejects_junction_root(self):
        target=self.root/'actual';target.mkdir()
        marker=target/'preserve.txt';marker.write_text('preserve')
        junction=self.root/'linked'
        made=subprocess.run(['cmd','/c','mklink','/J',str(junction),str(target)],capture_output=True,text=True)
        self.assertEqual(made.returncode,0,made.stdout+made.stderr);self.addCleanup(junction.rmdir)
        cli=subprocess.run([sys.executable,'-I','-S','-B',str(ROOT/'scripts/booster.py'),'self-check','--root',str(junction)],capture_output=True,text=True)
        self.assertEqual(cli.returncode,1,cli.stdout+cli.stderr)
        self.assertIn('root link forbidden',json.loads(cli.stdout)['error'])
        with self.assertRaisesRegex(ValueError,'root link forbidden'):b.schema_status(junction)
        self.assertEqual(marker.read_text(),'preserve')
    def test_partials_init_new_standard_and_idempotence(self):
        first=b.partials_init(self.root)
        index=self.root/'_boosterAI/_partials/README.md'
        self.assertTrue(first['created'])
        self.assertFalse(first['preserved_existing'])
        self.assertEqual(first['directory'],'_boosterAI/_partials')
        self.assertEqual(first['index'],'_boosterAI/_partials/README.md')
        self.assertIsNone(first['legacy_location'])
        self.assertIsNone(first['legacy_root_location'])
        self.assertTrue(index.is_file())
        self.assertFalse((self.root/'_partials').exists())
        original=index.read_bytes();before=index.stat()
        second=b.partials_init(self.root)
        after=index.stat()
        self.assertFalse(second['created'])
        self.assertTrue(second['preserved_existing'])
        self.assertEqual(second['legacy_location'],'_boosterAI/_partials')
        self.assertIsNone(second['legacy_root_location'])
        self.assertEqual(index.read_bytes(),original)
        self.assertEqual((after.st_ino,after.st_size,after.st_mtime_ns),
                         (before.st_ino,before.st_size,before.st_mtime_ns))

    def test_partials_init_preserves_existing(self):
        standard=self.root/'_boosterAI/_partials';standard.mkdir(parents=True)
        legacy=self.root/'_partials';legacy.mkdir()
        files={standard/'README.md':b'existing standard notes\n',
               standard/'piece.py':b'existing standard code\n',
               legacy/'README.md':b'existing legacy notes\n',
               legacy/'piece.py':b'existing legacy code\n'}
        for path,content in files.items():path.write_bytes(content)
        before={path:(path.read_bytes(),path.stat().st_ino,path.stat().st_mtime_ns) for path in files}
        first=b.partials_init(self.root)
        second=b.partials_init(self.root)
        self.assertFalse(first['created']);self.assertFalse(second['created'])
        self.assertEqual(first['legacy_location'],'_boosterAI/_partials')
        self.assertEqual(first['legacy_root_location'],'_partials')
        self.assertEqual(first['index'],'_boosterAI/_partials/README.md')
        for path,original in before.items():
            self.assertEqual((path.read_bytes(),path.stat().st_ino,path.stat().st_mtime_ns),original)

    def test_partials_init_preserves_legacy_root_file(self):
        legacy=self.root/'_partials';legacy.write_bytes(b'owner file is not a directory')
        before=(legacy.read_bytes(),legacy.stat().st_ino,legacy.stat().st_mtime_ns)
        first=b.partials_init(self.root)
        self.assertTrue(first['created'])
        self.assertIsNone(first['legacy_location'])
        self.assertEqual(first['legacy_root_location'],'_partials')
        self.assertTrue((self.root/'_boosterAI/_partials/README.md').is_file())
        self.assertEqual((legacy.read_bytes(),legacy.stat().st_ino,legacy.stat().st_mtime_ns),before)
        self.assertFalse(b.partials_init(self.root)['created'])
        self.assertEqual((legacy.read_bytes(),legacy.stat().st_ino,legacy.stat().st_mtime_ns),before)

    def test_partials_init_preserves_legacy_directory_when_standard_is_missing(self):
        legacy=self.root/'_partials';legacy.mkdir()
        existing=legacy/'README.md';existing.write_bytes(b'legacy project notes')
        before=(existing.read_bytes(),existing.stat().st_ino,existing.stat().st_mtime_ns)
        report=b.partials_init(self.root)
        self.assertTrue(report['created'])
        self.assertIsNone(report['legacy_location'])
        self.assertEqual(report['legacy_root_location'],'_partials')
        self.assertTrue((self.root/'_boosterAI/_partials/README.md').is_file())
        self.assertEqual((existing.read_bytes(),existing.stat().st_ino,existing.stat().st_mtime_ns),before)
    def test_partials_consumer_uses_own_code_without_sample_dependencies(self):
        result=subprocess.run([sys.executable,'-I','-S','-B',str(ROOT/'scripts/booster.py'),'partials-init','--root',str(self.root)],capture_output=True,text=True)
        self.assertEqual(result.returncode,0,result.stdout+result.stderr)
        partials=self.root/'_boosterAI/_partials'
        legacy=self.root/'_partials';legacy.mkdir()
        samples=[]
        for directory in (partials,legacy):
            sample=directory/'normalize_ab12cd34.py'
            sample.write_text('def normalize(value):\n    """Return stripped lowercase text without side effects."""\n    return value.strip().lower()\n')
            samples.append(sample)
        before={path:(path.read_bytes(),path.stat().st_mtime_ns) for path in samples}
        # The consumer reads for guidance, then writes a separate product implementation.
        for sample in samples:
            self.assertIn('strip().lower()',sample.read_text())
        app=self.root/'app.py'
        app.write_text('import sys\ndef greet(value):\n    return "Hello " + value.strip().lower()\nprint(greet(sys.argv[1]))\n')
        for phase in ('available','unavailable'):
            if phase=='unavailable':
                # Only this test's owned fixture directories are temporarily renamed.
                partials.rename(partials.with_name('samples-unavailable'))
                legacy.rename(legacy.with_name('legacy-unavailable'))
            actual=subprocess.run([sys.executable,'-I','-S','-B',str(app),' ALICE '],capture_output=True,text=True)
            self.assertEqual(actual.returncode,0,actual.stderr)
            self.assertEqual(actual.stdout.strip(),'Hello alice')
        for sample,(content,mtime) in before.items():
            directory='samples-unavailable' if sample.parent==partials else 'legacy-unavailable'
            preserved=sample.parent.with_name(directory)/sample.name
            self.assertEqual((preserved.read_bytes(),preserved.stat().st_mtime_ns),(content,mtime))
        guidance=(partials.with_name('samples-unavailable')/'README.md').read_text()
        self.assertIn('read-only learning references',guidance)
        self.assertIn('verified clickable file links when the host supports them',guidance)
        self.assertIn("Give each file's purpose and observed test status.",guidance)
        self.assertIn('give the exact absolute path in the authorized local audience',guidance)
        self.assertIn('Check that targets exist; never invent links',guidance)
        self.assertIn('Never import, link, include, dynamically load or build against',guidance)

    def test_partials_refuses_missing_root_and_file_collision(self):
        with self.assertRaises(ValueError):b.partials_init(self.root/'absent')
        owned=self.root/'_boosterAI';owned.mkdir()
        collision=owned/'_partials';collision.write_text('do not overwrite')
        with self.assertRaisesRegex(ValueError, r'\Apartials path is not a directory\Z'):
            b.partials_init(self.root)
        self.assertEqual(collision.read_text(),'do not overwrite')
    def test_workspace_real_cli_and_preservation(self):
        source=self.root/'existing-schema.md';source.write_text('# Existing schema\nunchanged source')
        original_source = source.read_bytes()
        record=self.root/'existing-record.md';record.write_text('existing record owner')
        args=[sys.executable,'-I','-S','-B',str(ROOT/'scripts/booster.py'),'workspace-init','--root',str(self.root),'--records-existing','existing-record.md','--schema','existing-schema.md']
        result=subprocess.run(args,capture_output=True,text=True)
        self.assertEqual(result.returncode,0,result.stdout+result.stderr)
        self.assertEqual((self.root/'_boosterAI/algorithm.md').read_bytes(),source.read_bytes())
        self.assertEqual(record.read_text(),'existing record owner')
        self.assertFalse((self.root/'PROJECT_RECORDS.md').exists())
        self.assertTrue((self.root/'_boosterAI/_partials/README.md').is_file())
        self.assertFalse((self.root/'_partials').exists())
        self.assertIn('`_partials/README.md`',(self.root/'_boosterAI/README.md').read_text())
        status_args = [
            sys.executable, '-I', '-S', '-B', str(ROOT / 'scripts/booster.py'),
            'schema-status', '--root', str(self.root),
        ]

        def assert_schema_status(source_changed, working_copy_changed=False):
            expected = {
                'source': source.name,
                'source_changed': source_changed,
                'working_copy_changed': working_copy_changed,
                'acceptance_verified': False,
            }
            self.assertEqual(b.schema_status(self.root), expected)
            status = subprocess.run(status_args, capture_output=True, text=True)
            self.assertEqual(status.returncode, 0, status.stdout + status.stderr)
            self.assertEqual(status.stderr, '')
            self.assertEqual(json.loads(status.stdout), expected)

        assert_schema_status(False)
        source.write_text('updated original')
        assert_schema_status(True)
        self.assertEqual((self.root/'_boosterAI/algorithm.md').read_text(),'# Existing schema\nunchanged source')
        with self.assertRaisesRegex(ValueError,'reconcile'):b.workspace_init(self.root, schema='existing-schema.md')

        source.write_bytes(original_source)
        (self.root / '_boosterAI/algorithm.md').write_bytes(b'# Edited working copy\n')
        assert_schema_status(source_changed=False, working_copy_changed=True)
    def test_workspace_new_records_no_overwrite(self):
        result=b.workspace_init(self.root,create_records=True)
        relative=Path('_boosterAI')/'PROJECT_RECORDS.md'
        self.assertEqual(result['project_record'],str(relative))
        self.assertFalse((self.root/'PROJECT_RECORDS.md').exists())
        record=self.root/relative;record.write_text('user added history')
        algorithm=self.root/'_boosterAI/algorithm.md';algorithm.write_text('owner algorithm')
        b.workspace_init(self.root,create_records=True)
        self.assertEqual(record.read_text(),'user added history')
        self.assertEqual(algorithm.read_text(),'owner algorithm')
        with self.assertRaises(ValueError):b.workspace_init(self.root,records_existing=str(relative),create_records=True)

    def test_workspace_new_cli_scaffolds_only_nested_partials(self):
        args=[sys.executable,'-I','-S','-B',str(ROOT/'scripts/booster.py'),
              'workspace-init','--root',str(self.root),'--create-records']
        result=subprocess.run(args,capture_output=True,text=True)
        self.assertEqual(result.returncode,0,result.stdout+result.stderr)
        report=json.loads(result.stdout)
        self.assertEqual(report['directory'],'_boosterAI/_partials')
        self.assertEqual(report['index'],'_boosterAI/_partials/README.md')
        self.assertEqual(report['project_record'],str(Path('_boosterAI')/'PROJECT_RECORDS.md'))
        self.assertTrue(report['created'])
        self.assertTrue((self.root/'_boosterAI/PROJECT_RECORDS.md').is_file())
        self.assertFalse((self.root/'PROJECT_RECORDS.md').exists())
        self.assertTrue((self.root/'_boosterAI/algorithm.md').is_file())
        self.assertTrue((self.root/'_boosterAI/_partials/README.md').is_file())
        self.assertFalse((self.root/'_partials').exists())

    def test_workspace_cli_preserves_existing_overview_and_both_partials(self):
        standard=self.root/'_boosterAI/_partials';standard.mkdir(parents=True)
        legacy=self.root/'_partials';legacy.mkdir()
        files={self.root/'existing-record.md':b'existing project record',
               self.root/'_boosterAI/algorithm.md':b'existing algorithm',
               self.root/'_boosterAI/README.md':b'existing workspace overview',
               standard/'README.md':b'existing standard index',
               standard/'piece.py':b'existing standard source',
               legacy/'README.md':b'existing legacy index',
               legacy/'piece.py':b'existing legacy source'}
        for path,content in files.items():path.write_bytes(content)
        before={path:(path.read_bytes(),path.stat().st_ino,path.stat().st_mtime_ns) for path in files}
        args=[sys.executable,'-I','-S','-B',str(ROOT/'scripts/booster.py'),
              'workspace-init','--root',str(self.root),'--records-existing','existing-record.md']
        result=subprocess.run(args,capture_output=True,text=True)
        self.assertEqual(result.returncode,0,result.stdout+result.stderr)
        report=json.loads(result.stdout)
        self.assertFalse(report['created'])
        self.assertEqual(report['legacy_location'],'_boosterAI/_partials')
        self.assertEqual(report['legacy_root_location'],'_partials')
        self.assertEqual(report['index'],'_boosterAI/_partials/README.md')
        for path,original in before.items():
            self.assertEqual((path.read_bytes(),path.stat().st_ino,path.stat().st_mtime_ns),original)
    def test_cli_real_process(self):
        p=self.root/'plan.json';p.write_text(json.dumps(plan()))
        result=subprocess.run([sys.executable,'-B',str(ROOT/'scripts/booster.py'),'validate',str(p)],capture_output=True,text=True)
        self.assertEqual(result.returncode,0,result.stdout);self.assertTrue(json.loads(result.stdout)['valid'])


class PartialsInitRootCliTests(unittest.TestCase):
    def test_equals_bound_partials_root_is_forwarded_literally(self):
        report = {'initializer': 'mock-only'}
        for root in ('--', '--hel=literal-root'):
            with (
                self.subTest(root=root),
                patch.object(sys, 'argv', ['booster.py', 'partials-init', f'--root={root}']),
                patch.object(b, 'partials_init', return_value=report) as initialize,
                redirect_stdout(io.StringIO()) as stdout,
                redirect_stderr(io.StringIO()) as stderr,
            ):
                self.assertEqual(b.main(), 0)
            initialize.assert_called_once_with(root)
            self.assertEqual(json.loads(stdout.getvalue()), report)
            self.assertEqual(stderr.getvalue(), '')

    def test_selected_partials_init_redacts_remaining_arguments(self):
        operand = 'opaque-partials-operand'
        root = ['--root', 'selected-project']
        cases = (
            ([], [operand]),
            ([], [f'--unexpected={operand}']),
            ([], ['--', operand]),
            ([f'--unexpected-root={operand}'], []),
            (['--unexpected-root'], [operand]),
            (['--unexpected-root'], [f'--unexpected={operand}']),
        )
        for prefix, remaining in cases:
            with (
                self.subTest(prefix=prefix, remaining=remaining),
                patch.object(sys, 'argv', ['booster.py', *prefix, 'partials-init', *root, *remaining]),
                patch.object(b, 'partials_init') as initialize,
                redirect_stdout(io.StringIO()) as stdout,
                redirect_stderr(io.StringIO()) as stderr,
            ):
                with self.assertRaises(SystemExit) as error:
                    b.main()
                initialize.assert_not_called()
                self.assertEqual(error.exception.code, 2)
                self.assertEqual(stdout.getvalue(), '')
                self.assertTrue(stderr.getvalue().startswith('usage: booster.py partials-init '))
                self.assertTrue(stderr.getvalue().endswith(
                    'booster.py partials-init: error: unrecognized arguments. Use --help for usage.\n'
                ))
                self.assertNotIn(operand, stderr.getvalue())


class PartialsInitPathKindCliTests(unittest.TestCase):
    def test_non_directory_partials_path_stops_before_writes(self):
        root = Path('selected-project')
        partials = root / '_boosterAI/_partials'
        cases = (('partials-init', []), ('workspace-init', ['--create-records']))
        for command, options in cases:
            argv = ['booster.py', command, '--root', str(root), *options]
            with (
                self.subTest(command=command),
                patch.object(sys, 'argv', argv),
                patch.object(b, 'checked_root', return_value=root),
                patch.object(b, 'checked', side_effect=lambda base, name: base / name),
                patch.object(Path, 'lstat', side_effect=FileNotFoundError),
                patch.object(Path, 'exists', autospec=True, side_effect=lambda path: path == partials),
                patch.object(Path, 'is_dir', autospec=True, return_value=False) as is_dir,
                patch.object(Path, 'mkdir') as mkdir,
                patch.object(Path, 'open') as open_file,
                redirect_stdout(io.StringIO()) as stdout,
                redirect_stderr(io.StringIO()) as stderr,
            ):
                self.assertEqual(b.main(), 1)
                is_dir.assert_called_once_with(partials)
                mkdir.assert_not_called()
                open_file.assert_not_called()
                self.assertEqual(stdout.getvalue(), json.dumps({'error': 'partials path is not a directory'}) + '\n')
                self.assertEqual(stderr.getvalue(), '')


class InitializerWorkspaceDirectoryKindCliTests(unittest.TestCase):
    def test_existing_non_directory_workspace_stops_before_child_access_and_writes(self):
        root = Path('selected-project')
        owned = root / '_boosterAI'
        cases = (
            ('partials-init', []),
            ('workspace-init', ['--create-records']),
            ('workspace-init', ['--schema', 'source.md']),
        )
        for command, options in cases:
            argv = ['booster.py', command, '--root', str(root), *options]
            with (
                self.subTest(command=command, options=options),
                patch.object(sys, 'argv', argv),
                patch.object(b, 'checked_root', return_value=root) as checked_root,
                patch.object(b, 'checked', side_effect=lambda base, name: base / name) as checked,
                patch.object(Path, 'exists', autospec=True, side_effect=lambda path: path == owned),
                patch.object(Path, 'is_dir', autospec=True, return_value=False) as is_dir,
                patch.object(Path, 'lstat') as lstat,
                patch.object(Path, 'mkdir') as mkdir,
                patch.object(Path, 'open') as open_file,
                redirect_stdout(io.StringIO()) as stdout,
                redirect_stderr(io.StringIO()) as stderr,
            ):
                self.assertEqual(b.main(), 1)
                checked_root.assert_called_once_with(str(root))
                checked.assert_called_once_with(root, '_boosterAI')
                is_dir.assert_called_once_with(owned)
                lstat.assert_not_called()
                mkdir.assert_not_called()
                open_file.assert_not_called()
                self.assertEqual(
                    stdout.getvalue(),
                    json.dumps({'error': 'BoosterAI workspace path is not a directory'}) + '\n',
                )
                self.assertEqual(stderr.getvalue(), '')


class WorkspaceInitAlgorithmKindCliTests(unittest.TestCase):
    def test_existing_nonfile_algorithm_stops_before_scaffold_and_record_creation(self):
        root = Path('selected-project')
        algorithm = root / '_boosterAI/algorithm.md'
        argv = ['booster.py', 'workspace-init', '--root', str(root), '--create-records']
        with (
            patch.object(sys, 'argv', argv),
            patch.object(b, 'checked_root', return_value=root),
            patch.object(b, 'checked', side_effect=lambda base, name: base / name),
            patch.object(Path, 'exists', autospec=True, side_effect=lambda path: path == algorithm),
            patch.object(Path, 'is_file', autospec=True, return_value=False) as is_file,
            patch.object(b, 'partials_init', return_value={}) as partials_init,
            patch.object(Path, 'mkdir') as mkdir,
            patch.object(Path, 'open') as open_file,
            redirect_stdout(io.StringIO()) as stdout,
            redirect_stderr(io.StringIO()) as stderr,
        ):
            self.assertEqual(b.main(), 1)

        is_file.assert_called_once_with(algorithm)
        partials_init.assert_not_called()
        mkdir.assert_not_called()
        open_file.assert_not_called()
        self.assertEqual(stdout.getvalue(), json.dumps({'error': 'algorithm path is not a file'}) + '\n')
        self.assertEqual(stderr.getvalue(), '')


class WorkspaceInitOverviewKindCliTests(unittest.TestCase):
    def test_existing_nonfile_overview_stops_before_scaffold_and_record_creation(self):
        root = Path('selected-project')
        overview = root / '_boosterAI/README.md'
        argv = ['booster.py', 'workspace-init', '--root', str(root), '--create-records']
        with (
            patch.object(sys, 'argv', argv),
            patch.object(b, 'checked_root', return_value=root),
            patch.object(b, 'checked', side_effect=lambda base, name: base / name),
            patch.object(Path, 'exists', autospec=True, side_effect=lambda path: path == overview),
            patch.object(Path, 'is_file', autospec=True, return_value=False) as is_file,
            patch.object(b, 'partials_init', return_value={}) as partials_init,
            patch.object(Path, 'mkdir') as mkdir,
            patch.object(Path, 'open') as open_file,
            redirect_stdout(io.StringIO()) as stdout,
            redirect_stderr(io.StringIO()) as stderr,
        ):
            self.assertEqual(b.main(), 1)

        is_file.assert_called_once_with(overview)
        partials_init.assert_not_called()
        mkdir.assert_not_called()
        open_file.assert_not_called()
        self.assertEqual(stdout.getvalue(), json.dumps({'error': 'workspace overview path is not a file'}) + '\n')
        self.assertEqual(stderr.getvalue(), '')


class WorkspaceInitSchemaCliTests(unittest.TestCase):
    """Exercise optional schema selection without copying a schema."""

    def test_existing_nonfile_provenance_stops_before_scaffold_writes(self):
        root = Path('selected-project')
        algorithm = root / '_boosterAI/algorithm.md'
        provenance = root / '_boosterAI/algorithm.provenance.json'
        argv = ['booster.py', 'workspace-init', '--root', str(root), '--create-records']
        with (
            patch.object(sys, 'argv', argv),
            patch.object(b, 'checked_root', return_value=root),
            patch.object(b, 'checked', side_effect=lambda base, name: base / name),
            patch.object(Path, 'exists', autospec=True, side_effect={algorithm, provenance}.__contains__),
            patch.object(Path, 'is_file', autospec=True, side_effect=lambda path: path == algorithm) as is_file,
            patch.object(Path, 'read_text') as read_text,
            patch.object(Path, 'read_bytes') as read_bytes,
            patch.object(b, 'partials_init') as partials_init,
            patch.object(Path, 'mkdir') as mkdir,
            patch.object(Path, 'open') as open_file,
            redirect_stdout(io.StringIO()) as stdout,
            redirect_stderr(io.StringIO()) as stderr,
        ):
            self.assertEqual(b.main(), 1)

        self.assertEqual(is_file.call_args_list, [call(algorithm), call(provenance)])
        read_text.assert_not_called()
        read_bytes.assert_not_called()
        partials_init.assert_not_called()
        mkdir.assert_not_called()
        open_file.assert_not_called()
        self.assertEqual(stdout.getvalue(), json.dumps({'error': 'schema provenance path is not a file'}) + '\n')
        self.assertEqual(stderr.getvalue(), '')

    def test_missing_working_copy_with_provenance_stops_before_scaffold_writes(self):
        root = Path('selected-project')
        provenance = root / '_boosterAI/algorithm.provenance.json'
        argv = ['booster.py', 'workspace-init', '--root', str(root), '--create-records']
        with (
            patch.object(sys, 'argv', argv),
            patch.object(b, 'checked_root', return_value=root),
            patch.object(b, 'checked', side_effect=lambda base, name: base / name) as checked,
            patch.object(Path, 'exists', autospec=True, side_effect=lambda path: path == provenance) as exists,
            patch.object(Path, 'read_text') as read_text,
            patch.object(Path, 'read_bytes') as read_bytes,
            patch.object(b, 'partials_init') as partials_init,
            patch.object(Path, 'mkdir') as mkdir,
            patch.object(Path, 'open') as open_file,
            redirect_stdout(io.StringIO()) as stdout,
            redirect_stderr(io.StringIO()) as stderr,
        ):
            self.assertEqual(b.main(), 1)

        self.assertEqual(checked.call_args, call(root, '_boosterAI/algorithm.provenance.json'))
        self.assertEqual(exists.call_args, call(provenance))
        read_text.assert_not_called()
        read_bytes.assert_not_called()
        partials_init.assert_not_called()
        mkdir.assert_not_called()
        open_file.assert_not_called()
        self.assertEqual(json.loads(stdout.getvalue()), {
            'error': 'schema working copy missing; reconcile before initializing',
        })
        self.assertEqual(stderr.getvalue(), '')


class WorkspaceDefaultCliTests(unittest.TestCase):
    def setUp(self):
        self.root = workspace(self)
        self.owned = self.root / '_boosterAI'
        self.partials = self.owned / '_partials'
        self.partials.mkdir(parents=True)
        (self.owned / 'algorithm.md').write_bytes(b'# Existing algorithm\n')
        (self.owned / 'README.md').write_bytes(b'# Existing workspace\n')
        (self.partials / 'README.md').write_bytes(b'# Existing partial index\n')
        self.root_record = self.root / 'PROJECT_RECORDS.md'
        self.nested_record = self.owned / 'PROJECT_RECORDS.md'

    def _ordinary_path(self, path):
        info = path.lstat()
        self.assertFalse(path.is_symlink() or getattr(info, 'st_file_attributes', 0) & 0x400)
        return info

    def _snapshot(self):
        paths = [self.root]
        for directory in (self.root, self.owned, self.partials):
            self._ordinary_path(directory)
            self.assertTrue(directory.is_dir())
            paths.extend(directory.iterdir())

        state = {}
        for path in paths:
            info = self._ordinary_path(path)
            state[path.relative_to(self.root)] = (
                info.st_dev, info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns,
                path.read_bytes() if path.is_file() else None,
            )
        return state

    def _create_records(self):
        return subprocess.run(
            [sys.executable, '-I', '-S', '-B', str(ROOT / 'scripts/booster.py'),
             'workspace-init', '--root', str(self.root), '--create-records'],
            capture_output=True, text=True,
        )

    def test_workspace_create_records_reuses_existing_root_record(self):
        self.root_record.write_bytes(b'# Existing root records\r\n')
        before = self._snapshot()
        result = self._create_records()
        self.assertEqual(self._snapshot(), before)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(result.stderr, '')
        report = json.loads(result.stdout)
        self.assertEqual(report['project_record'], 'PROJECT_RECORDS.md')
        self.assertEqual(report['records_status'], 'selected')
        self.assertFalse(report['created'])
        self.assertTrue(report['preserved_existing'])
        self.assertEqual(report['algorithm'], 'preserved_existing')
        self.assertFalse(self.nested_record.exists())

    def test_workspace_create_records_reuses_existing_nested_record(self):
        self.nested_record.write_bytes(b'# Existing nested records\n')
        before = self._snapshot()
        self.assertNotIn(self.root_record.relative_to(self.root), before)
        result = self._create_records()
        self.assertEqual(self._snapshot(), before)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(result.stderr, '')
        report = json.loads(result.stdout)
        self.assertEqual(report['project_record'], str(self.nested_record.relative_to(self.root)))
        self.assertEqual(report['records_status'], 'selected')
        self.assertFalse(report['created'])
        self.assertTrue(report['preserved_existing'])
        self.assertEqual(report['algorithm'], 'preserved_existing')

    def test_workspace_create_records_rejects_both_defaults_without_changes(self):
        self.root_record.write_bytes(b'# Existing root records\r\n')
        self.nested_record.write_bytes(b'# Existing nested records\n')
        before = self._snapshot()
        result = self._create_records()
        self.assertEqual(self._snapshot(), before)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertEqual(result.stderr, '')
        self.assertEqual(json.loads(result.stdout), {
            'error': 'multiple project records exist; select one with --records-existing',
        })


if __name__=='__main__':unittest.main(verbosity=2)
