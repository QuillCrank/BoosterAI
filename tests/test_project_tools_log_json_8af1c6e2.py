"""Exercise strict JSONL admission through the isolated daily-log CLI."""

import datetime as dt
import json
import os
from pathlib import Path
import subprocess
import sys
import unittest

from repo_temp import workspace


CLI = Path(__file__).resolve().parents[1] / 'scripts' / 'project_tools.py'
OLD_AT = '2000-01-01T00:00:00+00:00'


class ProjectToolsLogJsonAcceptance(unittest.TestCase):
    def setUp(self):
        self.project = workspace(self)
        self.logs = self.project / '_boosterAI' / 'logs'
        self.logs.mkdir(parents=True)
        self.scratch = self.project / '_temp-files'
        self.scratch.mkdir()
        self.env = dict(os.environ, BOOSTERAI_SCRATCH=str(self.scratch))
        self.env.update({name: str(self.scratch) for name in ('TEMP', 'TMP', 'TMPDIR')})

    def cli(self, command, *args):
        result = subprocess.run(
            [sys.executable, '-I', '-S', '-B', str(CLI), command,
             '--root', str(self.project), *args],
            cwd=self.project, env=self.env, capture_output=True, timeout=20,
        )
        self.assertEqual(result.stderr, b'')
        self.assertEqual(list(self.scratch.iterdir()), [])
        return result.returncode, json.loads(result.stdout)

    def seed(self, name, raw):
        path = self.logs / name
        path.write_bytes(raw)
        info = path.stat()
        return path, raw, (info.st_dev, info.st_ino, info.st_mtime_ns)

    def assert_preserved(self, snapshot):
        path, raw, identity = snapshot
        self.assertEqual(path.read_bytes(), raw)
        info = path.stat()
        self.assertEqual((info.st_dev, info.st_ino, info.st_mtime_ns), identity)

    def current_log_fixtures(self, raw):
        today = dt.datetime.now(dt.timezone.utc).date()
        return [self.seed(day.isoformat() + '.jsonl', raw)
                for day in (today, today + dt.timedelta(days=1))]

    def test_plan_skips_duplicate_names_and_nonstandard_constants(self):
        duplicate = [
            '{"format":"foreign","format":"boosterai-log-v2","at":"%s"}' % OLD_AT,
            '{"format":"boosterai-log-v1","at":"%s","extra":{"x":0,"\\u0078":1}}' % OLD_AT,
        ]
        nonstandard = [
            '{"format":"boosterai-log-v1","at":"%s","extra":%s}' % (OLD_AT, token)
            for token in ('NaN', 'Infinity', '-Infinity')
        ]
        bad = [self.seed(f'2000-01-0{i+1}.jsonl', row.encode('utf-8'))
               for i, row in enumerate(duplicate + nonstandard)]
        healthy = self.seed('2000-01-06.jsonl',
                            b'{"format":"boosterai-log-v1","at":"2000-01-06T01:00:00+01:00"}')
        code, result = self.cli('plan-log-deletion')
        self.assertEqual(code, 0)
        self.assertEqual([row['path'] for row in result['plan']['files']], ['logs/2000-01-06.jsonl'])
        self.assertEqual(result['skipped'], [
            {'file': path.name, 'reason': 'invalid daily log JSON; preserved'}
            for path, _, _ in bad
        ])
        self.assertEqual(result['status'], 'NOT_DELETED_APPROVAL_REQUIRED')
        self.assertTrue(result['approval_required'])
        self.assertEqual(result['deleted'], [])
        for snapshot in (*bad, healthy):
            self.assert_preserved(snapshot)

    def test_log_skips_old_unreadable_json_with_a_fixed_diagnostic(self):
        """Keep an ordinary append independent of malformed older JSON."""
        malformed = self.seed("2000-01-01.jsonl", b'{"format":')
        healthy = self.seed("2000-01-02.jsonl",
                            b'{"format":"boosterai-log-v1","at":"2000-01-02T00:00:00+00:00"}')

        code, result = self.cli("log", "--summary", "ordinary fixture work")

        self.assertEqual(code, 0)
        self.assertEqual(result["skipped"], [
            {"file": malformed[0].name, "reason": "invalid log record JSON"},
        ])
        self.assertEqual([row["path"] for row in result["plan"]["files"]], ["logs/2000-01-02.jsonl"])
        self.assertEqual(result["deleted"], [])
        new_log = self.logs.parent / result["log"]
        rows = [json.loads(row) for row in new_log.read_bytes().splitlines()]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["summary"], "work checkpoint")
        self.assert_preserved(malformed)
        self.assert_preserved(healthy)

    def test_plan_skips_unrepresentable_utc_timestamps(self):
        """Preserve logs whose timestamps cannot be converted to UTC."""
        timestamps = ("0001-01-01T00:00:00+01:00", "9999-12-31T23:59:59-01:00")
        invalid = [
            self.seed(f"2000-01-0{index}.jsonl",
                      json.dumps({"format": "boosterai-log-v1", "at": timestamp}).encode("utf-8"))
            for index, timestamp in enumerate(timestamps, 1)
        ]
        healthy = self.seed("2000-01-03.jsonl",
                            b'{"format":"boosterai-log-v1","at":"2000-01-03T00:00:00Z"}')

        code, result = self.cli("plan-log-deletion")

        self.assertEqual(code, 0)
        self.assertEqual(result["status"], "NOT_DELETED_APPROVAL_REQUIRED")
        self.assertTrue(result["approval_required"])
        self.assertEqual(result["deleted"], [])
        self.assertEqual([row["path"] for row in result["plan"]["files"]], ["logs/2000-01-03.jsonl"])
        self.assertEqual(result["skipped"], [
            {"file": path.name, "reason": "invalid log record timestamp"} for path, _, _ in invalid
        ])
        for log in (*invalid, healthy):
            self.assert_preserved(log)

    def test_current_ambiguous_records_refuse_append(self):
        duplicate = br'{"format":"foreign","f\u006frmat":"boosterai-log-v2"}'
        nonstandard = b'{"format":"boosterai-log-v1","extra":[NaN]}'
        for raw in (duplicate, nonstandard):
            with self.subTest(raw=raw):
                snapshots = self.current_log_fixtures(raw)
                code, result = self.cli('log', '--summary', 'ordinary fixture work')
                self.assertEqual((code, result), (1, {'error': 'existing daily file is not owned log'}))
                for snapshot in snapshots:
                    self.assert_preserved(snapshot)

    def test_valid_current_legacy_prefix_is_preserved_on_append(self):
        raw = json.dumps({'format': 'boosterai-log-v1', 'at': OLD_AT}).encode('utf-8')
        snapshots = self.current_log_fixtures(raw)
        code, result = self.cli('log', '--summary', 'ordinary fixture work')
        self.assertEqual(code, 0)
        current = self.logs.parent / result['log']
        updated = current.read_bytes()
        self.assertTrue(updated.startswith(raw + b'\n'))
        rows = updated.splitlines()
        self.assertEqual(len(rows), 2)
        record = json.loads(rows[1])
        self.assertEqual(set(record), {'format', 'at', 'status', 'summary'})
        self.assertEqual(record['format'], 'boosterai-log-v2')
        self.assertEqual(record['status'], 'work')
        self.assertEqual(record['summary'], 'work checkpoint')
        self.assertEqual(result['deleted'], [])
        for snapshot in snapshots:
            if snapshot[0] != current:
                self.assert_preserved(snapshot)
            else:
                info = current.stat()
                self.assertEqual((info.st_dev, info.st_ino), snapshot[2][:2])
