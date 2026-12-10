"""Exercise the declared Dispatcher hook commands against an inert target."""
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import unittest

from repo_temp import workspace


ROOT = Path(__file__).resolve().parents[1]
EVENT = b'{"hook_event_name":"Interrupt","value":"\xc5\x9f"}\r\n'
BOOTSTRAP = '''\
import os
import runpy
import sys
from collections import namedtuple

arguments = sys.argv[1:]
if os.name == 'nt':
    assert arguments.pop(0) == '-3.12'
assert arguments[:3] == ['-I', '-S', '-B']
arguments = arguments[3:]
if arguments[0] == '-c':
    assert sys.stdin.buffer.read() == b''
    Version = namedtuple('Version', 'major minor micro releaselevel serial')
    mode = os.environ['TEST_HOOK_PYTHON']
    minor = 12 if os.name == 'nt' else 10
    level = 'candidate' if mode == 'prerelease' else 'final'
    sys.version_info = Version(3, minor - (mode == 'old'), 0, level, 0)
    exec(arguments[1])
else:
    sys.argv[:] = arguments
    runpy.run_path(arguments[0], run_name='__main__')
'''
TARGET = '''\
import sys
from pathlib import Path

assert sys.argv[1:] == ['hook']
with Path('target-starts').open('ab') as receipt:
    receipt.write(b'1')
sys.stdout.buffer.write(sys.stdin.buffer.read())
raise SystemExit(7)
'''


class DispatcherHookLauncherTests(unittest.TestCase):
    def setUp(self):
        self.project = workspace(self)
        self.plugin = self.project / 'plugin & (spaces) !'
        runtime = self.plugin / 'runtime'
        hook_dir = runtime / 'hooks'
        hook_dir.mkdir(parents=True)
        scripts = runtime / 'scripts'
        scripts.mkdir()
        (scripts / 'dispatcher_startup_28a6d5c1.py').write_text(TARGET, encoding='utf-8')
        self.binaries = self.project / 'bin'
        self.binaries.mkdir()
        self.receipt = self.project / 'target-starts'
        declaration = json.loads((ROOT / 'hooks' / 'dispatcher.json').read_bytes())
        self.start = declaration['hooks']['SessionStart'][0]
        self.interrupt = declaration['hooks']['Interrupt'][0]
        if os.name == 'nt':
            launcher = 'dispatcher-python.cmd'
            (hook_dir / launcher).write_bytes((ROOT / 'hooks' / launcher).read_bytes())

    def invoke(self, handler, mode):
        env = dict(os.environ, PLUGIN_ROOT=str(self.plugin), PATH=str(self.binaries),
                   TEST_HOOK_PYTHON=mode)
        if os.name == 'nt':
            shell = os.path.join(env['SYSTEMROOT'], 'System32', 'cmd.exe')
            # Keep cmd.exe discoverable, with no Python launcher on the fixture's PATH.
            env['PATH'] += os.pathsep + str(Path(shell).parent)
            launcher = self.binaries / 'py.cmd'
            body = f'@"{sys.executable}" -I -S -B "%~dp0probe.py" %*\r\n'
            command = f'"{shell}" /D /S /C "{handler["commandWindows"]}"'
        else:
            shell = '/bin/sh'
            launcher = self.binaries / 'python3'
            body = f'#!/bin/sh\nexec {shlex.quote(sys.executable)} -I -S -B {shlex.quote(str(self.binaries / "probe.py"))} "$@"\n'
            command = [shell, '-c', handler['command']]
        if mode != 'missing':
            (self.binaries / 'probe.py').write_text(BOOTSTRAP, encoding='utf-8')
            launcher.write_text(body, encoding='utf-8', newline='')
            launcher.chmod(0o700)
        return subprocess.run(command, executable=shell, cwd=self.project, env=env,
                              input=EVENT, capture_output=True, timeout=10)

    def test_declaration_keeps_both_events_and_timeouts(self):
        self.assertEqual(self.start['matcher'], '^(startup|resume)$')
        start, = self.start['hooks']
        interrupt, = self.interrupt['hooks']
        self.assertEqual((start['timeout'], interrupt['timeout']), (5, 3))
        self.assertEqual((start['type'], interrupt['type']), ('command', 'command'))
        for selector in ('command', 'commandWindows'):
            self.assertEqual(start[selector], interrupt[selector])

    def test_runtime_guard_preserves_event_input_and_target_exit(self):
        handler, = self.interrupt['hooks']
        mode_requirement = ('stable Python 3.12 via py -3.12' if os.name == 'nt'
                            else 'stable Python 3.10 or later via python3')
        message = f'BoosterAI Dispatcher hook requires {mode_requirement}.'
        for mode in ('missing', 'old', 'prerelease'):
            with self.subTest(mode=mode):
                result = self.invoke(handler, mode)
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertEqual(result.stdout, b'')
                self.assertEqual(result.stderr.decode().splitlines(), [message])
                self.assertFalse(self.receipt.exists())
        result = self.invoke(handler, 'supported')
        self.assertEqual((result.returncode, result.stdout, result.stderr), (7, EVENT, b''))
        self.assertEqual(self.receipt.read_bytes(), b'1')


if __name__ == '__main__':
    unittest.main()
