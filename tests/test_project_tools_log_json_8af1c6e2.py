"""Exercise owned daily-log parsing and preservation through the real CLI."""

import datetime as dt
import json
import os
import runpy
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch

from repo_temp import workspace


ROOT = Path(__file__).resolve().parents[1]
CLI = ROOT / 'scripts' / 'project_tools.py'
OLD_AT = '2000-01-01T00:00:00+00:00'


class ProjectToolsLogJsonAcceptance(unittest.TestCase):
    """Use isolated project records; no real user logs or approvals are involved."""

    def setUp(self):
        """Create a fresh project and its stable owner-selected scratch directory."""
        self.project = workspace(self)
        self.records = self.project / '_boosterAI'
        self.logs = self.records / 'logs'
        self.logs.mkdir(parents=True)
        self.scratch = self.project / '_temp-files'
        self.scratch.mkdir()
        self.env = dict(os.environ, BOOSTERAI_SCRATCH=str(self.scratch))
        self.env.update({key: str(self.scratch) for key in ('TEMP', 'TMP', 'TMPDIR')})

    def cli(self, command, *args):
        """Execute a real command and require a structured response and clean lock."""
        result = subprocess.run(
            [sys.executable, '-I', '-S', '-B', str(CLI), command,
             '--root', str(self.project), *args],
            cwd=self.project, env=self.env, capture_output=True, timeout=20,
        )
        self.assertEqual(result.stderr, b'')
        self.assertEqual(list(self.scratch.iterdir()), [])
        return result.returncode, json.loads(result.stdout)

    def seed(self, filename, content):
        """Write an owned fixture and retain the original bytes and file identity."""
        path = self.logs / filename
        path.write_bytes(content)
        info = path.stat()
        return path, content, (info.st_ino, info.st_mtime_ns)

    def preserved(self, snapshot):
        """Require preservation rather than deletion, replacement or append."""
        path, content, identity = snapshot
        self.assertEqual(path.read_bytes(), content)
        info = path.stat()
        self.assertEqual((info.st_ino, info.st_mtime_ns), identity)

    def assert_skipped(self, response, snapshots):
        """Require malformed records to be excluded without losing their bytes."""
        self.assertEqual({row['file'] for row in response['skipped']},
                         {snapshot[0].name for snapshot in snapshots})
        self.assertTrue(all(row['reason'] for row in response['skipped']))
        self.assertEqual(response['deleted'], [])
        for snapshot in snapshots:
            self.preserved(snapshot)

    def test_old_deep_json_does_not_lose_new_log_or_retention_plan(self):
        """Two malformed old logs cannot abort a new write or hide a valid candidate."""
        broken = [
            self.seed('2000-01-01.jsonl', b'[' * 10000 + b'0' + b']' * 10000),
            self.seed('2000-01-02.jsonl', b'{"a":' * 10000 + b'0' + b'}' * 10000),
        ]
        valid = self.seed('2000-01-03.jsonl', json.dumps({
            'format': 'boosterai-log-v1', 'at': OLD_AT,
        }).encode('utf-8'))
        code, result = self.cli('log', '--summary', 'private fixture detail')
        self.assertEqual(code, 0)
        self.assert_skipped(result, broken)
        self.assertEqual([row['path'] for row in result['plan']['files']],
                         ['logs/2000-01-03.jsonl'])
        self.preserved(valid)
        rows = (self.records / result['log']).read_bytes().splitlines()
        self.assertEqual(len(rows), 1)
        record = json.loads(rows[0])
        self.assertEqual(record['format'], 'boosterai-log-v2')
        self.assertEqual(record['summary'], 'work checkpoint')
        self.assertNotIn(b'private fixture detail', rows[0])

    def test_duplicate_keys_cannot_claim_log_ownership_or_age(self):
        """Reject repeated format, time and nested fields before planning deletion."""
        raws = [
            '{"format":"foreign","format":"boosterai-log-v2","at":"%s"}' % OLD_AT,
            '{"format":"boosterai-log-v1","at":"9999-01-01T00:00:00+00:00","at":"%s"}' % OLD_AT,
            '{"format":"boosterai-log-v1","at":"%s","extra":{"x":0,"x":1}}' % OLD_AT,
        ]
        snapshots = [self.seed('2000-02-%02d.jsonl' % (i + 1), raw.encode('utf-8'))
                     for i, raw in enumerate(raws)]
        code, result = self.cli('plan-log-deletion')
        self.assertEqual(code, 0)
        self.assertEqual(result['plan']['files'], [])
        self.assert_skipped(result, snapshots)

    def test_invalid_nonfinite_json_does_not_enter_retention_plan(self):
        """Python's nonstandard JSON constants must not establish ownership."""
        snapshots = [self.seed('2000-03-%02d.jsonl' % (i + 1), (
            '{"format":"boosterai-log-v1","at":"%s","extra":%s}' % (OLD_AT, token)
        ).encode('utf-8')) for i, token in enumerate(('NaN', 'Infinity', '-Infinity'))]
        code, result = self.cli('plan-log-deletion')
        self.assertEqual(code, 0)
        self.assertEqual(result['plan']['files'], [])
        self.assert_skipped(result, snapshots)

    def test_unknown_encoding_and_syntax_remain_untouched(self):
        """Existing malformed-file retention behavior must still work."""
        snapshots = [self.seed('2000-04-01.jsonl', b'\xff'),
                     self.seed('2000-04-02.jsonl', b'{"format":')]
        code, result = self.cli('plan-log-deletion')
        self.assertEqual(code, 0)
        self.assertEqual(result['plan']['files'], [])
        self.assert_skipped(result, snapshots)

    def current_log_fixtures(self, raw):
        """Seed today and tomorrow so a UTC midnight rollover cannot alter the test."""
        date = dt.datetime.now(dt.timezone.utc).date()
        return [self.seed(day.isoformat() + '.jsonl', raw)
                for day in (date, date + dt.timedelta(days=1))]

    def test_deep_current_log_refuses_append_without_traceback(self):
        """An invalid current file is preserved and the command reports failure."""
        snapshots = self.current_log_fixtures(b'[' * 10000 + b'0' + b']' * 10000)
        code, result = self.cli('log', '--summary', 'work')
        self.assertEqual(code, 1)
        self.assertIn('error', result)
        for snapshot in snapshots:
            self.preserved(snapshot)

    def test_duplicate_current_log_refuses_append(self):
        """A repeated ownership field cannot turn a foreign file into an owned log."""
        raw = ('{"format":"foreign","format":"boosterai-log-v2","at":"%s"}'
               % OLD_AT).encode('utf-8')
        snapshots = self.current_log_fixtures(raw)
        code, result = self.cli('log', '--summary', 'work')
        self.assertEqual(code, 1)
        self.assertIn('error', result)
        for snapshot in snapshots:
            self.preserved(snapshot)

    def test_valid_current_legacy_prefix_is_preserved_on_append(self):
        """Append one current row after an unchanged legacy row without a final LF."""
        raw = json.dumps({'format': 'boosterai-log-v1',
                          'at': dt.datetime.now(dt.timezone.utc).isoformat(),
                          'summary': 'legacy data'}).encode('utf-8')
        snapshots = self.current_log_fixtures(raw)
        code, result = self.cli('log', '--summary', 'work')
        self.assertEqual(code, 0)
        current = self.records / result['log']
        updated = current.read_bytes()
        self.assertTrue(updated.startswith(raw + b'\n'))
        rows = updated.splitlines()
        self.assertEqual(len(rows), 2)
        self.assertEqual(json.loads(rows[1])['format'], 'boosterai-log-v2')
        for snapshot in snapshots:
            if snapshot[0] != current:
                self.preserved(snapshot)

    def test_recent_row_still_excludes_old_filename(self):
        """One current record prevents an otherwise old file entering retention."""
        raw = json.dumps({'format': 'boosterai-log-v1', 'at': OLD_AT}) + '\n'
        raw += json.dumps({'format': 'boosterai-log-v2',
                           'at': dt.datetime.now(dt.timezone.utc).isoformat()})
        old = self.seed('2000-06-01.jsonl', raw.encode('utf-8'))
        code, result = self.cli('plan-log-deletion')
        self.assertEqual(code, 0)
        self.assertEqual(result['plan']['files'], [])
        self.assert_skipped(result, [old])


    def test_bad_retention_timestamps_are_fixed_skips(self):
        """Keep scanning after bad timestamp types, text, and UTC conversion."""
        values = (17, 'INERT_TIMESTAMP_SAMPLE', '0001-01-01T00:00:00+00:01',
                  '9999-12-31T23:59:59-00:01', '2000-07-01Z')
        rejected = [
            self.seed(f'2000-07-0{index}.jsonl', json.dumps({
                'format': 'boosterai-log-v2', 'at': value,
            }).encode('utf-8'))
            for index, value in enumerate(values, 1)
        ]
        escaped = br'{"format":"boosterai-log-v2","at":null,"a\u0074":"2000-01-01T00:00:00Z"}'
        duplicate = self.seed('2000-07-06.jsonl', escaped)
        healthy = self.seed('2000-07-07.jsonl',
                            b'{"format":"boosterai-log-v2","at":"2000-07-07T00:00:00Z"}')
        code, result = self.cli('plan-log-deletion')
        self.assertEqual(code, 0)
        self.assertEqual(result['skipped'], [
            {'file': snapshot[0].name, 'reason': 'invalid log record timestamp'}
            for snapshot in rejected
        ] + [{'file': duplicate[0].name, 'reason': 'invalid daily log JSON; preserved'}])
        self.assertEqual([row['path'] for row in result['plan']['files']], ['logs/2000-07-07.jsonl'])
        self.assertEqual(result['status'], 'NOT_DELETED_APPROVAL_REQUIRED')
        self.assertTrue(result['approval_required'])
        self.assertEqual(result['deleted'], [])
        for snapshot in (*rejected, duplicate, healthy):
            self.preserved(snapshot)

    def test_strict_cutoff_on_ordinary_files(self):
        """Keep the exact threshold and newer rows out of the planned batch."""
        api = runpy.run_path(str(CLI))
        now = dt.datetime(2026, 11, 27, 14, 15, 16, 123456, tzinfo=dt.timezone.utc)
        cutoff = now - dt.timedelta(days=7)
        microsecond = dt.timedelta(microseconds=1)
        controls = []
        for name, value in (
            ('2026-11-18.jsonl', cutoff - microsecond),
            ('2026-11-19.jsonl', cutoff),
            ('2026-11-20.jsonl', cutoff + microsecond),
        ):
            record = {'format': 'boosterai-log-v1', 'at': value.isoformat().replace('+00:00', 'Z')}
            controls.append(self.seed(name, json.dumps(record).encode('utf-8')))
        with patch.dict(os.environ, self.env):
            result = api['plan_logs'](self.project, now=now)
        self.assertEqual(result['plan']['cutoff_exclusive'], cutoff.isoformat())
        self.assertEqual([item['path'] for item in result['plan']['files']], ['logs/2026-11-18.jsonl'])
        self.assertEqual(result['skipped'], [
            {'file': item[0].name, 'reason': 'log contains a record not older than seven days'}
            for item in controls[1:]
        ])
        self.assertEqual(result['fingerprint'], api['plan_fingerprint'](result['plan']))
        self.assertEqual(result['status'], 'NOT_DELETED_APPROVAL_REQUIRED')
        self.assertTrue(result['approval_required'])
        self.assertEqual(result['deleted'], [])
        self.assertEqual(list(self.scratch.iterdir()), [])
        for snapshot in controls:
            self.preserved(snapshot)


if __name__ == '__main__':
    unittest.main()
