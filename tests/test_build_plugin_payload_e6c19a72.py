"""Exercise the standalone plugin payload builder with in-memory inputs."""

from contextlib import redirect_stderr, redirect_stdout
from hashlib import sha256
from io import BytesIO, StringIO
import json
import os
from pathlib import Path
import runpy
import subprocess
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from zipfile import ZIP_STORED, ZipFile


BUILDER = Path(__file__).resolve().parents[1] / 'scripts' / 'build_plugin_payload_e6c19a72.py'
PIN_OPTION = '--recipe-sha256'
ENVELOPE_PIN_OPTION = '--envelope-sha256'
PLUGIN_METADATA_PATH = '.codex-plugin/plugin.json'
WRAPPER_PATH = 'skills/booster-ai-workflow/SKILL.md'
WRAPPER_PIN_OPTION = '--expected-manifest-sha256'


def manifest_for(files):
    return {
        'format': 'boosterai-plugin-runtime-v1',
        'source_commit': '1' * 40,
        'files': {
            path: sha256(content.encode('utf-8')).hexdigest()
            for path, content in files.items()
        },
    }


def canonical_manifest(manifest):
    return (json.dumps(manifest, sort_keys=True, indent=2) + '\n').encode('utf-8')


def request_bytes(manifest, files, envelope=None):
    request = {'manifest': manifest, 'files': files}
    if envelope is not None:
        request['envelope'] = envelope
    return json.dumps(request, ensure_ascii=False).encode('utf-8')


def envelope_pin(envelope):
    return sha256((json.dumps(envelope, sort_keys=True, indent=2) + '\n').encode('utf-8')).hexdigest()


class BuildPluginPayloadTests(unittest.TestCase):
    def setUp(self):
        self.files = {'scripts/sample.py': 'print("sample")\n', 'README.md': 'Caf\u00e9\r\n'}
        self.manifest = manifest_for(self.files)
        self.manifest_bytes = canonical_manifest(self.manifest)
        self.pin = sha256(self.manifest_bytes).hexdigest()

    def run_builder(self, request, *arguments):
        return subprocess.run(
            [sys.executable, '-I', '-S', '-B', str(BUILDER), *arguments],
            input=request,
            capture_output=True,
            timeout=10,
        )

    def assert_rejected(self, request, *arguments):
        result = self.run_builder(request, *arguments)
        self.assertEqual(result.returncode, 2)
        self.assertEqual(result.stdout, b'')
        self.assertIn(result.stderr, (b'invalid runtime build input\n', b'invalid runtime build input\r\n'))

    def test_help_uses_the_builder_name_when_embedded(self):
        direct = self.run_builder(b'', '--help')
        launcher = (
            "import runpy, sys; main = runpy.run_path(sys.argv[1])['main']; "
            "sys.argv[0] = 'synthetic-builder-alias.py'; sys.stdin = None; "
            "raise SystemExit(main(['--help']))"
        )
        embedded = subprocess.run(
            [sys.executable, '-I', '-S', '-B', '-c', launcher, str(BUILDER)],
            capture_output=True, timeout=10,
        )

        self.assertEqual(direct.returncode, 0)
        self.assertTrue(direct.stdout.startswith(b'usage: build_plugin_payload_e6c19a72.py '))
        self.assertEqual(direct.stderr, b'')
        self.assertEqual((embedded.returncode, embedded.stdout, embedded.stderr),
                         (direct.returncode, direct.stdout, direct.stderr))

    def test_embedded_output_failure_preserves_original_process_stdout(self):
        """Keep the caller's original text stream and binary buffer open."""
        entry = r"""
import runpy
import sys

caller_stdout = sys.stdout
caller_buffer = caller_stdout.buffer
assert caller_stdout is sys.__stdout__ and not caller_stdout.closed and not caller_buffer.closed
main = runpy.run_path(sys.argv[1])['main']
try:
    code = main(sys.argv[2:])
except SystemExit as error:
    code = error.code
sys.stderr.write(f'caller_closed={int(caller_stdout.closed)} buffer_closed={int(caller_buffer.closed)}\n')
# The fixture closes its stream only after observing the caller's state.
if not caller_stdout.closed:
    try:
        caller_stdout.close()
    except OSError:
        pass
raise SystemExit(code)
"""
        inputs = (
            (('--help',), b''),
            ((PIN_OPTION, self.pin), request_bytes(self.manifest, self.files)),
        )
        for buffering in ((), ('-u',)):
            for arguments, request in inputs:
                with self.subTest(buffering=buffering, arguments=arguments):
                    reader, writer = os.pipe()
                    try:
                        os.close(reader)
                        result = subprocess.run(
                            [sys.executable, '-I', '-S', '-B', *buffering, '-c',
                             entry, str(BUILDER), *arguments],
                            input=request, stdout=writer, stderr=subprocess.PIPE, timeout=10,
                        )
                    finally:
                        os.close(writer)
                    self.assertEqual(result.returncode, 2)
                    self.assertEqual(result.stderr.splitlines(), [
                        b'unable to write runtime build output', b'caller_closed=0 buffer_closed=0',
                    ])

    def test_embedded_output_requires_complete_write_and_flush(self):
        """Require a full write and flush without closing the caller's streams."""
        class AcceptedCount(int):
            pass

        main = runpy.run_path(str(BUILDER))['main']
        outputs = (
            (('--help',), b'', False),
            ((PIN_OPTION, self.pin), request_bytes(self.manifest, self.files), True),
        )
        for arguments, request, binary in outputs:
            for outcome in ('zero', 'short', 'none', 'write-error', 'flush-error',
                            'complete', 'complete-int-subclass'):
                with self.subTest(binary=binary, outcome=outcome):
                    complete = outcome in ('complete', 'complete-int-subclass')
                    stdout, stderr = StringIO(), StringIO()
                    stdout.buffer = BytesIO()
                    source = BytesIO(request)
                    target = stdout.buffer if binary else stdout
                    write = target.write

                    def deliver(payload):
                        if outcome == 'write-error':
                            raise OSError('fixture write error')
                        if outcome == 'none':
                            return None
                        if outcome == 'short':
                            return write(payload[:3])
                        if outcome == 'zero':
                            return write(payload[:0])
                        written = write(payload)
                        return AcceptedCount(written) if outcome == 'complete-int-subclass' else written

                    flush_error = OSError('fixture flush error') if outcome == 'flush-error' else None
                    with (redirect_stdout(stdout), redirect_stderr(stderr),
                          patch.object(sys, 'stdin', SimpleNamespace(buffer=source)),
                          patch.object(target, 'write', side_effect=deliver) as output_write,
                          patch.object(target, 'flush', wraps=target.flush,
                                       side_effect=flush_error) as output_flush):
                        try:
                            code = main(arguments)
                        except SystemExit as error:
                            code = error.code

                    output_write.assert_called_once()
                    payload, = output_write.call_args.args
                    self.assertGreater(len(payload), 3)
                    if complete or outcome == 'flush-error':
                        output_flush.assert_called_once_with()
                        self.assertEqual(target.getvalue(), payload)
                    else:
                        output_flush.assert_not_called()
                        self.assertEqual(target.getvalue(), payload[:3 if outcome == 'short' else 0])
                    self.assertEqual(code, 0 if complete else 2)
                    self.assertEqual(stderr.getvalue(), '' if complete else
                                     'unable to write runtime build output\n')
                    for stream in (source, stdout, stdout.buffer, stderr):
                        self.assertFalse(stream.closed)

    def test_rejects_standard_input_read_error_with_fixed_diagnostic(self):
        """Report read failures without writing to or closing borrowed streams."""
        entry = runpy.run_path(str(BUILDER))
        for error in (OSError, ValueError, RecursionError):
            with self.subTest(error=error.__name__):
                source, stdout, stderr = BytesIO(), StringIO(), StringIO()
                stdout.buffer = BytesIO()
                with (patch.object(sys, 'stdin', SimpleNamespace(buffer=source)),
                      patch.object(source, 'read', side_effect=error('unreadable fixture')) as read,
                      redirect_stdout(stdout),
                      redirect_stderr(stderr)):
                    self.assertEqual(entry['main']((PIN_OPTION, self.pin)), 2)
                read.assert_called_once_with(entry['INPUT_LIMIT'] + 1)
                self.assertEqual(stdout.getvalue(), '')
                self.assertEqual(stdout.buffer.getvalue(), b'')
                self.assertEqual(stderr.getvalue(), 'invalid runtime build input\n')
                self.assertFalse(source.closed)
                self.assertFalse(stdout.closed)
                self.assertFalse(stdout.buffer.closed)
                self.assertFalse(stderr.closed)

    def test_builds_deterministic_stored_zip(self):
        first = self.run_builder(request_bytes(self.manifest, self.files), PIN_OPTION, self.pin)
        reordered_files = dict(reversed(list(self.files.items())))
        reordered_manifest = {
            'files': manifest_for(reordered_files)['files'],
            'source_commit': self.manifest['source_commit'],
            'format': self.manifest['format'],
        }
        second = self.run_builder(request_bytes(reordered_manifest, reordered_files), PIN_OPTION, self.pin)
        for result in (first, second):
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stderr, b'')
        self.assertEqual(first.stdout, second.stdout)

        with ZipFile(BytesIO(first.stdout)) as archive:
            expected_names = ['runtime/manifest.json', *(f'runtime/{path}' for path in self.files)]
            self.assertCountEqual(archive.namelist(), expected_names)
            self.assertTrue(all(entry.compress_type == ZIP_STORED for entry in archive.infolist()))
            self.assertEqual(archive.read('runtime/manifest.json'), self.manifest_bytes)
            for path, content in self.files.items():
                self.assertEqual(archive.read(f'runtime/{path}'), content.encode('utf-8'))

    def test_limits_canonical_runtime_manifest_size(self):
        limit = 1024 * 1024
        stems = [f'file-{i:04x}-' for i in range(4096)]
        minimal = manifest_for({stem + '.txt': '' for stem in stems})
        base_size = len(canonical_manifest(minimal))
        for size in (limit, limit + 1):
            with self.subTest(manifest_bytes=size):
                padding, remainder = divmod(size - base_size, len(stems))
                files = {
                    stem + 'x' * (padding + (index < remainder)) + '.txt': ''
                    for index, stem in enumerate(stems)
                }
                manifest = manifest_for(files)
                recipe = canonical_manifest(manifest)
                self.assertEqual(len(recipe), size)
                request = request_bytes(manifest, files)
                pin = sha256(recipe).hexdigest()
                if size > limit:
                    self.assert_rejected(request, PIN_OPTION, pin)
                else:
                    result = self.run_builder(request, PIN_OPTION, pin)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(result.stderr, b'')
                    with ZipFile(BytesIO(result.stdout)) as archive:
                        self.assertEqual(archive.read('runtime/manifest.json'), recipe)

    def test_runtime_member_limit_counts_utf8_bytes(self):
        """Accept the last verifier-compatible byte and reject the first excess byte."""
        limit = 8 * 1024 * 1024
        member = '\u00e9' * (limit // 2)
        for suffix in ('', 'x'):
            with self.subTest(overflow=bool(suffix)):
                files = {'sample.txt': member + suffix}
                manifest = manifest_for(files)
                pin = sha256(canonical_manifest(manifest)).hexdigest()
                request = request_bytes(manifest, files)
                if suffix:
                    self.assert_rejected(request, PIN_OPTION, pin)
                else:
                    result = self.run_builder(request, PIN_OPTION, pin)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(result.stderr, b'')
                    with ZipFile(BytesIO(result.stdout)) as archive:
                        self.assertIsNone(archive.testzip())
                        self.assertEqual(archive.getinfo('runtime/sample.txt').file_size, limit)
                        self.assertEqual(sha256(archive.read('runtime/sample.txt')).hexdigest(),
                                         manifest['files']['sample.txt'])

    def test_rejects_changed_content_under_original_manifest(self):
        files = {**self.files, 'README.md': 'changed content'}
        self.assert_rejected(request_bytes(self.manifest, files), PIN_OPTION, self.pin)

    def test_rejects_wrong_recipe_pin(self):
        self.assert_rejected(request_bytes(self.manifest, self.files), PIN_OPTION, 'e' * 64)

    def test_rejects_invalid_cli_arguments_with_fixed_diagnostic(self):
        request = request_bytes(self.manifest, self.files)
        selection = (PIN_OPTION, self.pin)
        cases = {
            'unknown option': (*selection, '--private-flag-marker=private-value-marker'),
            'abbreviated pin option': ('--recipe-sha', self.pin),
            'identical repeated pin': (*selection, *selection),
            'different repeated pin': (PIN_OPTION, 'e' * 64, *selection),
        }
        for case, arguments in cases.items():
            with self.subTest(case=case):
                self.assert_rejected(request, *arguments)

    def test_rejects_missing_and_extra_files(self):
        cases = {
            'missing': {'README.md': self.files['README.md']},
            'extra': {**self.files, 'extra.md': 'extra content'},
        }
        for case, files in cases.items():
            with self.subTest(case=case):
                self.assert_rejected(request_bytes(self.manifest, files), PIN_OPTION, self.pin)

    def test_rejects_duplicate_decoded_property(self):
        request = request_bytes(self.manifest, self.files)
        duplicate = b'{"f\\u0069les":"first value",' + request[1:]
        self.assert_rejected(duplicate, PIN_OPTION, self.pin)

    def test_rejects_invalid_paths_even_with_matching_pin(self):
        oversized_member = '/'.join(['a' * 255] * 255 + ['a' * 248])
        self.assertEqual(len('runtime/' + oversized_member), 65536)
        cases = {
            'parent traversal': ('../outside.md',),
            'absolute path': ('/absolute.md',),
            'backslash separator': ('nested\\separator.md',),
            'ZIP member exceeds 65535 bytes': (oversized_member,),
            'path component exceeds 255 bytes': ('nested/' + 'a' * 256,),
            'directory has case aliases': ('Shared/one.md', 'shared/two.md'),
            'file and directory collide': ('shared', 'Shared/one.md'),
        }
        for case, paths in cases.items():
            with self.subTest(case=case):
                files = {path: 'sample' for path in paths}
                manifest = manifest_for(files)
                pin = sha256(canonical_manifest(manifest)).hexdigest()
                self.assert_rejected(request_bytes(manifest, files), PIN_OPTION, pin)

    def draft_envelope(self):
        metadata = {
            'name': 'booster-ai',
            'version': '0.2.3',
            'license': 'MIT',
            'repository': 'https://github.com/QuillCrank/BoosterAI',
            'skills': './skills/',
            'onboardingSkill': './' + WRAPPER_PATH,
        }
        return {
            '.gitattributes': '* text=auto eol=lf\n',
            PLUGIN_METADATA_PATH: json.dumps(metadata, indent=2) + '\n',
            'LICENSE': 'Copyright \u00a9 Example\r\n',
            'verify_runtime_a84e3f19.py': 'raise AssertionError("builder must not execute verifier text")\n',
            WRAPPER_PATH: (
                '# BoosterAI Workflow\n\n'
                '    py -3.12 -I -S -B "<PLUGIN_ROOT>/verify_runtime_a84e3f19.py" '
                f'{WRAPPER_PIN_OPTION} {self.pin}\n'
            ),
        }

    def assert_draft_rejected(self, envelope):
        self.assert_rejected(
            request_bytes(self.manifest, self.files, envelope),
            PIN_OPTION, self.pin, ENVELOPE_PIN_OPTION, envelope_pin(envelope),
        )

    def test_builds_deterministic_full_draft_with_exact_bytes(self):
        envelope = self.draft_envelope()
        arguments = (PIN_OPTION, self.pin, ENVELOPE_PIN_OPTION, envelope_pin(envelope))
        first = self.run_builder(request_bytes(self.manifest, self.files, envelope), *arguments)
        second_request = json.dumps({
            'envelope': dict(reversed(list(envelope.items()))),
            'files': dict(reversed(list(self.files.items()))),
            'manifest': dict(reversed(list(self.manifest.items()))),
        }).encode('utf-8')
        second = self.run_builder(second_request, *arguments)
        for result in (first, second):
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stderr, b'')
        self.assertEqual(first.stdout, second.stdout)

        expected = {
            'runtime/manifest.json': self.manifest_bytes,
            **{f'runtime/{path}': content.encode('utf-8') for path, content in self.files.items()},
            **{path: content.encode('utf-8') for path, content in envelope.items()},
        }
        with ZipFile(BytesIO(first.stdout)) as archive:
            self.assertCountEqual(archive.namelist(), expected)
            self.assertTrue(all(entry.compress_type == ZIP_STORED for entry in archive.infolist()))
            for path, content in expected.items():
                self.assertEqual(archive.read(path), content)

    def test_current_owner_is_accepted_for_the_reviewed_envelope(self):
        """A new repository envelope keeps the exact plugin identity and bytes."""
        envelope = self.draft_envelope()
        metadata = json.loads(envelope[PLUGIN_METADATA_PATH])
        metadata['repository'] = 'https://github.com/QuillCrank/BoosterAI'
        envelope[PLUGIN_METADATA_PATH] = json.dumps(metadata, indent=2) + '\n'
        result = self.run_builder(request_bytes(self.manifest, self.files, envelope),
                                  PIN_OPTION, self.pin, ENVELOPE_PIN_OPTION, envelope_pin(envelope))
        self.assertEqual(result.returncode, 0, result.stderr)
        with ZipFile(BytesIO(result.stdout)) as archive:
            self.assertEqual(archive.read(PLUGIN_METADATA_PATH), envelope[PLUGIN_METADATA_PATH].encode())

    def test_requires_one_matching_envelope_pin_only_for_draft(self):
        envelope = self.draft_envelope()
        recipe_arguments = (PIN_OPTION, self.pin)
        envelope_arguments = (ENVELOPE_PIN_OPTION, envelope_pin(envelope))
        request = request_bytes(self.manifest, self.files, envelope)
        cases = {
            'draft without envelope pin': (request, recipe_arguments),
            'envelope pin without draft': (
                request_bytes(self.manifest, self.files), (*recipe_arguments, *envelope_arguments),
            ),
            'wrong envelope pin': (request, (*recipe_arguments, ENVELOPE_PIN_OPTION, 'e' * 64)),
            'identical repeated envelope pin': (
                request, (*recipe_arguments, *envelope_arguments, *envelope_arguments),
            ),
            'different repeated envelope pin': (
                request, (*recipe_arguments, ENVELOPE_PIN_OPTION, 'e' * 64, *envelope_arguments),
            ),
            'changed content under original pin': (
                request_bytes(self.manifest, self.files, {**envelope, 'LICENSE': 'edited\n'}),
                (*recipe_arguments, *envelope_arguments),
            ),
        }
        for case, (case_request, arguments) in cases.items():
            with self.subTest(case=case):
                self.assert_rejected(case_request, *arguments)

    def test_rejects_missing_and_extra_draft_envelope_files(self):
        envelope = self.draft_envelope()
        for missing in envelope:
            with self.subTest(missing=missing):
                self.assert_draft_rejected({path: text for path, text in envelope.items() if path != missing})
        self.assert_draft_rejected({**envelope, 'extra.md': 'extra content'})

    def test_rejects_incompatible_draft_metadata_even_with_matching_pin(self):
        envelope = self.draft_envelope()
        metadata = json.loads(envelope[PLUGIN_METADATA_PATH])
        wrong_values = {
            'name': 'other-plugin',
            'version': '0.2.3-rc.1',
            'license': 'Apache-2.0',
            'repository': 'https://example.com/BoosterAI',
            'skills': 'skills/',
            'onboardingSkill': './skills/other/SKILL.md',
        }
        for key, value in wrong_values.items():
            with self.subTest(key=key):
                changed = json.dumps({**metadata, key: value})
                self.assert_draft_rejected({**envelope, PLUGIN_METADATA_PATH: changed})

    def test_rejects_nonstandard_draft_metadata_json_even_with_matching_pin(self):
        envelope = self.draft_envelope()
        metadata = json.loads(envelope[PLUGIN_METADATA_PATH])
        malformed = json.dumps({**metadata, 'description': float('nan')})
        self.assert_draft_rejected({**envelope, PLUGIN_METADATA_PATH: malformed})

    def test_rejects_draft_metadata_decimal_overflow_with_matching_pin(self):
        envelope = self.draft_envelope()
        metadata = json.loads(envelope[PLUGIN_METADATA_PATH])
        metadata['fixture'] = {'number': 'FIXTURE_NUMBER'}
        descriptor = json.dumps(metadata, indent=2) + '\n'
        for number in ('1e309', '-1e309'):
            with self.subTest(number=number):
                changed = descriptor.replace('"FIXTURE_NUMBER"', number, 1)
                self.assert_draft_rejected({**envelope, PLUGIN_METADATA_PATH: changed})

    def test_requires_one_correct_wrapper_pin_at_end_of_line(self):
        envelope = self.draft_envelope()
        wrapper = envelope[WRAPPER_PATH]
        cases = {
            'missing': '# BoosterAI Workflow\n',
            'wrong': wrapper.replace(self.pin, 'e' * 64),
            'identical repeated': wrapper + f'{WRAPPER_PIN_OPTION} {self.pin}\n',
            'different repeated': wrapper + f'{WRAPPER_PIN_OPTION} {"e" * 64}\n',
            'trailing text': wrapper.rstrip('\n') + ' --another-option\n',
        }
        for case, changed in cases.items():
            with self.subTest(case=case):
                self.assert_draft_rejected({**envelope, WRAPPER_PATH: changed})

    def test_rejects_wrapper_pin_or_command_hidden_in_html_comment(self):
        envelope = self.draft_envelope()
        wrapper = envelope[WRAPPER_PATH]
        pin = f'{WRAPPER_PIN_OPTION} {self.pin}'
        unpinned = wrapper.removesuffix(f' {pin}\n')
        heading, command = wrapper.split('\n\n', 1)
        cases = {
            'hidden pin with visible unpinned command': f'{unpinned}\n\n<!--\n{pin}\n-->\n',
            'entire command hidden': f'{heading}\n\n<!--\n{command}-->\n',
            'inline comment splits command': wrapper.replace('py -3.12', 'py -3.<!-- note -->12'),
        }
        for case, changed in cases.items():
            with self.subTest(case=case):
                self.assert_draft_rejected({**envelope, WRAPPER_PATH: changed})


if __name__ == '__main__':
    unittest.main()
