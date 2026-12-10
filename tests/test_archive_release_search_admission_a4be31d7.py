"""Exercise the release archive search CLI on ordinary local snapshots."""

import hashlib
import json
from pathlib import Path
import subprocess
import sys
import unittest

from repo_temp import workspace


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / 'scripts' / 'archive_sync.py'
REPOSITORY = 'https://github.com/QuillCrank/BoosterAI'
COMMIT = 'a' * 40


class ArchiveReleaseSearchAdmissionTest(unittest.TestCase):
    def setUp(self):
        self.root = workspace(self)
        self.work = self.root / '_boosterAI' / 'archive-sync'
        self.work.mkdir(parents=True)
        self.pointer = self.work / 'active.json'

    def write_pointer(self, fields):
        self.pointer.write_text(json.dumps(dict(fields, repository=REPOSITORY)), encoding='utf-8')

    def assert_search(self, exit_code, expected, *filters):
        def inventory():
            return {path: path.read_bytes() if path.is_file() else None for path in self.root.rglob('*')}

        before = inventory()
        result = subprocess.run([
            sys.executable, '-I', '-S', '-B', str(SCRIPT), 'search', '--root', str(self.root), *filters,
        ], cwd=ROOT, capture_output=True, text=True, timeout=15)
        self.assertEqual(inventory(), before)
        self.assertEqual(result.returncode, exit_code, result.stdout + result.stderr)
        self.assertEqual(result.stderr, '')
        self.assertEqual(json.loads(result.stdout), expected)

    def test_distinguishes_invalid_commit_from_unavailable_snapshot(self):
        for case, fields, reason in (
            ('missing commit', {}, 'invalid snapshot commit'),
            ('numeric commit', {'commit': 123}, 'invalid snapshot commit'),
            ('valid commit without snapshot', {'commit': COMMIT}, 'active snapshot incomplete'),
        ):
            with self.subTest(case=case):
                self.write_pointer(fields)
                self.assert_search(1, {'status': 'FAILED', 'reason': reason})

    def test_healthy_v3_snapshot_search_preserves_inert_source(self):
        self.write_pointer({'commit': COMMIT})
        snapshot = self.work / 'snapshots' / COMMIT
        (snapshot / 'code').mkdir(parents=True)
        code = b'raise RuntimeError("snapshot source must remain inert")\n'
        digest = hashlib.sha256(code).hexdigest()
        inert_source = f'snapshots/{COMMIT}/code/{digest}.txt'
        (self.work / inert_source).write_bytes(code)
        name = 'release-fixture'
        suffix = hashlib.sha256(f'{name}:1:{digest}'.encode('ascii')).hexdigest()[:8]
        entry = {
            '@context': 'https://w3id.org/codemeta/4.0', '@type': 'SoftwareSourceCode',
            'format': 'boosterai-source-v1', 'name': name, 'title': 'Release snapshot fixture',
            'description': 'Local inert fixture for offline search', 'programmingLanguage': 'Python',
            'runtimePlatform': 'Python 3.12', 'codeRepository': REPOSITORY, 'codeSampleType': 'full',
            'license': 'MIT', 'revision': 1, 'categories': ['testing'], 'categoryAliases': [],
            'tags': ['offline'], 'keywords': ['offline'],
            'code': f'solutions/testing/{name}/revisions/0001/{name}-{suffix}.py',
            'code_sha256': digest, 'evidence_sha256': '0' * 64, 'outcome': 'success',
            'test_summary': 'Synthetic read-only control', 'provenance': 'Ordinary test fixture',
            'publication': 'Local test only', 'savings_measured': False,
        }
        index = json.dumps({
            'format': 'boosterai-index-v3', 'entries': [entry], 'categories': [['testing']],
            'tags': ['offline'], 'relationships': [],
        }).encode('utf-8')
        (snapshot / 'index.json').write_bytes(index)
        marker = snapshot / 'snapshot.json'
        marker.write_text(json.dumps({
            'commit': COMMIT, 'repository': REPOSITORY, 'index_sha256': hashlib.sha256(index).hexdigest(),
        }), encoding='utf-8')
        expected = {
            'commit': COMMIT,
            'results': [dict(entry, local_inert_source=inert_source, untrusted=True, related_files=[])],
            'related_files_by_record': {name: []},
            'execution_authorized': False,
        }
        self.assert_search(0, expected, '--query', 'fixture')

        # The legacy selector supplies a commit, while the verified marker supplies the repository.
        self.pointer.write_text(json.dumps({'commit': COMMIT}), encoding='utf-8')
        self.assert_search(0, dict(expected, snapshot_provenance={
            'commit': COMMIT,
            'marker': marker.relative_to(self.work).as_posix(),
            'repository': REPOSITORY,
        }), '--query', 'fixture', '--show-provenance')

        marker.unlink()
        failure = {'status': 'FAILED', 'reason': 'active snapshot incomplete'}
        self.assert_search(1, failure, '--query', 'fixture')
        self.assert_search(1, failure, '--query', 'fixture', '--show-provenance')
