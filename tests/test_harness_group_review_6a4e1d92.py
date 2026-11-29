"""Contract tests for the read-only harness review matcher."""

from contextlib import ExitStack, redirect_stderr, redirect_stdout
from copy import deepcopy
import datetime as dt
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from repo_temp import workspace


_SPEC = importlib.util.spec_from_file_location(
    'booster_review_test_target',
    Path(__file__).resolve().parents[1] / 'scripts' / 'harness_review_6a4e1d92.py',
)
_MATCHER = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(_MATCHER)
_H = _MATCHER._H
_READ_PLAN = _H._source_snapshot
_SOURCE = '_boosterAI/algorithm.md'
_RAW_SOURCE_SHA256 = '7' * 64
_TASK = 'scope'
_RUN = '3' * 32
_CASE = 'Acceptance.test_result'
_CONTEXT = {'task': _TASK, 'run_id': _RUN, 'session_id': 'work-session', 'turn_id': 'work-turn'}


class ReviewMatcherParserTests(unittest.TestCase):
    def test_parser_errors_hide_unexpected_arguments_before_reading_input(self):
        selectors = ['--root', 'owned-placeholder', '--source', 'plan.json',
                     '--task', _TASK, '--run-id', _RUN, '--session-id', 'work-session',
                     '--turn-id', 'work-turn']
        private = 'synthetic-caller-value'
        for extra in (private, '--unexpected=' + private):
            with (self.subTest(extra=extra),
                  patch.object(_MATCHER.sys, 'stdin') as stdin,
                  patch.object(_MATCHER, 'match_finding') as match,
                  redirect_stdout(io.StringIO()) as stdout,
                  redirect_stderr(io.StringIO()) as stderr):
                with self.assertRaises(SystemExit) as raised:
                    _MATCHER.main([*selectors, extra])
                self.assertEqual(raised.exception.code, 2)
                self.assertEqual(stdout.getvalue(), '')
                self.assertTrue(stderr.getvalue().startswith('usage:'))
                self.assertTrue(stderr.getvalue().endswith(': error: invalid arguments\n'))
                self.assertNotIn(private, stderr.getvalue())
                stdin.buffer.read.assert_not_called()
                match.assert_not_called()


class ReviewMatcherSourceHashTests(unittest.TestCase):
    def test_source_growth_stops_at_first_excess_byte(self):
        root = workspace(self)
        source = 'plan.json'
        path = root / source
        limit = _H._MAX_SOURCE
        path.write_bytes(b'x' * limit)
        read = os.read
        bytes_read = 0

        def read_after_growth(descriptor, count):
            nonlocal bytes_read
            if bytes_read == 0:
                with path.open('ab') as stream:
                    stream.write(b'yz')
            chunk = read(descriptor, count)
            bytes_read += len(chunk)
            return chunk

        with patch.object(os, 'read', side_effect=read_after_growth):
            with self.assertRaisesRegex(_MATCHER._Rejected, '^SOURCE_MISSING_OR_TOO_LARGE$'):
                _MATCHER._source_hash(root, source)

        self.assertEqual(bytes_read, limit + 1)


class ReviewMatcherTests(unittest.TestCase):
    def setUp(self):
        self.card = self.card_for(_TASK)
        self.cards = {_TASK: self.card}
        self.plan = {'source_revision': 'plan', 'source_sha256': '1' * 64}
        self.files = {_TASK: {self._test_path(_TASK): '2' * 64, 'src/scope.py': '4' * 64}}
        self.tools = {'scripts/verifier.py': '5' * 64}
        self.item = {
            'run_id': _RUN, 'status': 'ACTIVE', 'card_sha256': _H._digest(self.card),
            'source_sha256': self.plan['source_sha256'], 'test': self._test_path(_TASK), 'case': _CASE,
            'started_at': (dt.datetime.now(dt.timezone.utc) - dt.timedelta(seconds=1)).isoformat(),
            'max_elapsed_seconds': 3600, 'max_attempts': 2, 'attempts': 0,
            'verification': None, 'retry_requires_change': False, 'attempt_history': [],
            'started_revision': _H._revision(self.card, {**self.files[_TASK], 'src/scope.py': '6' * 64},
                                             _CASE, self.tools),
        }
        self.state = {'format': _H._STATE.FORMAT, 'source': _SOURCE,
                      'stopped': False, 'tasks': {_TASK: self.item}}
        self.finding = {
            'format': 'boosterai-harness-review-finding-v1', 'source': _SOURCE,
            'task': _TASK, 'run_id': _RUN, 'reviewed_revision': self.revision(),
            'verdict': 'FAILED', 'finding_id': 'review-1', 'finding_sha256': 'a' * 64,
            'recipient': {'session_id': 'work-session', 'turn_id': 'work-turn'},
        }

        mocks = self._mocks = ExitStack()
        self.addCleanup(mocks.close)
        mocks.enter_context(patch.object(_H._CORE, '_root', return_value=Path('in-memory')))
        self.source_size = SimpleNamespace(st_size=1)
        source_path = SimpleNamespace(stat=lambda: self.source_size)
        mocks.enter_context(patch.object(_H._CORE, '_path', return_value=(source_path, True)))
        self.source_hash = mocks.enter_context(patch.object(_H._CORE, '_read_hash', return_value=_RAW_SOURCE_SHA256))
        self.read_state = mocks.enter_context(patch.object(_H._STATE, '_read_snapshot', side_effect=self.state_bytes))
        self.read_plan = mocks.enter_context(patch.object(_H, '_source_snapshot', side_effect=self.plan_copy))
        self.snapshot = mocks.enter_context(patch.object(_H, '_snapshot', side_effect=self.file_hashes))
        self.tool_snapshot = mocks.enter_context(patch.object(_H, '_tool_snapshot', side_effect=lambda: dict(self.tools)))
        for module, name in ((_H._STATE, 'locked'), (_H._STATE, 'write'), (_H, 'verify')):
            mocks.enter_context(patch.object(module, name, side_effect=AssertionError('unexpected mutation or test run')))

    @staticmethod
    def _test_path(task):
        return 'tests/' + task + '.py'

    def card_for(self, task):
        return {'id': task, 'read_files': [self._test_path(task)],
                'file_owners': {'src/' + task + '.py': 'owner'}, 'depends_on': []}

    def revision(self):
        return _H._revision(self.card, self.files[_TASK], _CASE, self.tools)

    def state_bytes(self, _root=None):
        return deepcopy(self.state), json.dumps(self.state, sort_keys=True).encode(), (1, 2, 3, 4, 1)

    def plan_copy(self, _root=None, _source=None):
        return deepcopy(self.plan), deepcopy(self.cards), _RAW_SOURCE_SHA256

    def source_document(self):
        card = {**self.card_for(_TASK), 'owner': 'owner', 'contract': 'Check the result',
                'inputs': [], 'outputs': ['Observed result'], 'acceptance': 'Result matches',
                'real_test': {'target': 'local result', 'action': 'Read the result', 'expected': 'match'}}
        plan = {'revision': 'plan-b', 'nodes': [{'id': 'step', 'depends_on': [], 'slices': [card]}]}
        document = '\r\n'.join(('# Review plan', _H._BEGIN, '```json', json.dumps(plan), '```', _H._END, ''))
        return plan, document.encode('utf-8-sig')

    def use_source_reads(self, buffers):
        """Use one file's scripted byte buffers for hashing and parsing."""
        readings = iter(buffers)

        def open_plan(mode):
            self.assertEqual(mode, 'rb')
            return io.BytesIO(next(readings))

        def read_hash(_root, _source, *, max_bytes=None):
            self.assertIn(max_bytes, (None, _H._MAX_SOURCE))
            with open_plan('rb') as stream:
                return hashlib.sha256(stream.read()).hexdigest()

        source_path = SimpleNamespace(suffix='.md', open=open_plan,
                                      stat=lambda: SimpleNamespace(st_size=len(buffers[0])))
        self._mocks.enter_context(patch.object(_H._CORE, '_path', return_value=(source_path, True)))
        self.source_hash.side_effect = read_hash

    def file_hashes(self, _root, card, _test):
        return dict(self.files[card['id']])

    def failed_attempt(self):
        report = {'format': 'boosterai-harness-unittest-v1', 'case': _CASE,
                  'tests_run': 1, 'failures': 1, 'errors': 0, 'skipped': 0,
                  'expected_failures': 0, 'unexpected_successes': 0, 'success': False, 'access_denied': False}
        return {'outcome': 'FAILED', 'case': _CASE, 'report': report, 'returncode': 1,
                'revision': self.revision(), 'started_at': self.item['started_at'], 'ended_at': _H._now(),
                'elapsed_seconds': 0.1, 'observed_files_after': dict(self.files[_TASK]),
                'external_effects_authenticated': False, 'reconciliation_required': True}

    def effect_review(self, declared=True):
        return {'observed_at': _H._now(), 'changed_paths': [], 'observed_files': dict(self.files[_TASK]),
                'host_review_declared': declared, 'external_effects_authenticated': False}

    def match(self, finding=None, **target):
        return _MATCHER.match_finding('in-memory', _SOURCE, **{**_CONTEXT, **target},
                                      finding=self.finding if finding is None else finding)

    def assert_rejected(self, result, reason):
        self.assertEqual(result['status'], 'NO_MATCH')
        self.assertEqual(result['reason'], reason)
        self.assertNotIn('binding', result)
        self.assertIs(result['host_identity_verified'], False)
        self.assertIs(result['delivery_authorized'], False)

    def test_current_dirty_revision_matches_both_negative_verdicts(self):
        initial = self.state_bytes()
        for verdict in ('FAILED', 'NOT_VERIFIED'):
            with self.subTest(verdict=verdict):
                finding = dict(self.finding, verdict=verdict)
                result = self.match(finding)
                self.assertNotEqual(finding['reviewed_revision'], self.item['started_revision'])
                self.assertEqual(result['status'], 'MATCH')
                self.assertEqual(result['binding'], finding)
                self.assertIsNot(result['binding']['recipient'], finding['recipient'])
                self.assertIs(result['host_identity_verified'], False)
                self.assertIs(result['delivery_authorized'], False)
        self.assertEqual(self.state_bytes(), initial)
        self.assertEqual(self.read_state.call_count, 4)

    def test_claims_must_match_exact_caller_context_before_any_state_read(self):
        for changes in ({'source': 'other.json'}, {'task': 'Scope'}, {'run_id': '4' * 32},
                        {'recipient': {'session_id': 'different', 'turn_id': 'work-turn'}},
                        {'recipient': {'session_id': 'work-session', 'turn_id': 'different'}}):
            with self.subTest(changes=changes):
                self.assert_rejected(self.match(dict(self.finding, **changes)), 'FINDING_CONTEXT_MISMATCH')
        self.read_state.assert_not_called()

    def test_caller_and_finding_agreement_cannot_select_wrong_record(self):
        for changes in ({'task': 'Scope'}, {'run_id': '4' * 32}):
            with self.subTest(changes=changes):
                self.assert_rejected(self.match(dict(self.finding, **changes), **changes), 'RUN_MISMATCH')
        self.read_plan.assert_not_called()

    def test_old_revision_and_terminal_record_are_rejected(self):
        finding = dict(self.finding, reviewed_revision=self.item['started_revision'])
        self.assert_rejected(self.match(finding), 'REVISION_MISMATCH')
        for status in ('VERIFIED', 'STALE', 'FAILED', 'AMBIGUOUS', 'VERIFYING', 'WAITING_PREREQUISITE'):
            with self.subTest(status=status):
                self.item['status'] = status
                self.assert_rejected(self.match(), 'RUN_NOT_ACTIVE')

    def test_stop_and_denial_barriers(self):
        self.state['stopped'] = True
        self.assert_rejected(self.match(), 'PROJECT_STOPPED')
        self.state['stopped'] = False
        self.state['tasks']['other'] = {'status': 'STOP_REQUESTED'}
        self.assert_rejected(self.match(), 'PROJECT_STOPPED')
        self.state['tasks']['other'] = {'status': 'STOPPED'}
        self.assert_rejected(self.match(), 'PROJECT_STOPPED')
        del self.state['tasks']['other']
        self.item['access_denial'] = {'retry_prohibited': True}
        self.assert_rejected(self.match(), 'ACCESS_DENIED')

    def test_unresolved_other_run_blocks_match(self):
        for status in ('ACTIVE', 'AMBIGUOUS', 'VERIFYING', 'UNKNOWN'):
            with self.subTest(status=status):
                self.state['tasks']['other'] = {'status': status}
                self.assert_rejected(self.match(), 'OTHER_RUN_UNRESOLVED')

    def test_serial_slot_uses_sealed_terminal_statuses(self):
        for status in ('STOPPED', 'FAILED', 'STALE', 'VERIFIED', 'NOT_RUN', 'WAITING_PREREQUISITE'):
            with self.subTest(status=status):
                self.assertTrue(_MATCHER._serial_slot_clear({'status': status}))
        for status in ('ACTIVE', 'VERIFYING', 'AMBIGUOUS', 'STOP_REQUESTED', 'UNKNOWN', None):
            with self.subTest(status=status):
                self.assertFalse(_MATCHER._serial_slot_clear({'status': status}))
        self.assertFalse(_MATCHER._serial_slot_clear({'status': 'DENIED'}))

    def test_denied_peer_with_unknown_effects_still_occupies_the_slot(self):
        denial = {'retry_prohibited': True, 'child_outcome_unknown': False, 'stop_outcome_unknown': False}
        self.state['tasks']['other'] = {'status': 'DENIED'}
        self.assert_rejected(self.match(), 'OTHER_RUN_UNRESOLVED')
        self.state['tasks']['other']['access_denial'] = denial
        self.assertEqual(self.match()['status'], 'MATCH')
        for field in ('child_outcome_unknown', 'stop_outcome_unknown'):
            with self.subTest(field=field):
                denial[field] = True
                self.assert_rejected(self.match(), 'OTHER_RUN_UNRESOLVED')
                denial[field] = False
        record = self.failed_attempt()
        denial_record = dict(record, outcome='DENIED', returncode=77, report=None, observed_files_after=None)
        self.state['tasks']['other'] = {'status': 'DENIED', 'case': _CASE, 'verification': denial_record}
        self.assertEqual(self.match()['status'], 'MATCH')
        denial_record['report'] = record['report']
        self.assert_rejected(self.match(), 'OTHER_RUN_UNRESOLVED')
        denial_report = dict(record['report'], access_denied=True)
        for exit_code in (0, 77):
            with self.subTest(exit_code=exit_code):
                denial_record.update(returncode=exit_code, report=denial_report)
                self.assert_rejected(self.match(), 'OTHER_RUN_UNRESOLVED')
        denial_record.update(returncode=1, report=dict(denial_report, success=True))
        self.assert_rejected(self.match(), 'OTHER_RUN_UNRESOLVED')
        denial_record['report'] = denial_report
        self.assertEqual(self.match()['status'], 'MATCH')

    def test_zero_attempt_with_pending_effect_review_is_ineligible(self):
        for pending in (self.effect_review(False), {'host_review_declared': True},
                        self.effect_review('yes'), []):
            with self.subTest(pending=pending):
                self.item['effect_review'] = pending
                self.assert_rejected(self.match(), 'RUN_UNRECONCILED')
        self.item['effect_review'] = self.effect_review()
        self.assertEqual(self.match()['status'], 'MATCH')

    def test_zero_attempt_with_saved_verifier_evidence_is_ineligible(self):
        for marker in (
            {'attempt_files': dict(self.files[_TASK])},
            {'attempt_tools': dict(self.tools)},
            {'verified_files': dict(self.files[_TASK])},
            {'verified_tools': dict(self.tools)},
            {'failed_tools': dict(self.tools)},
            {'rework_attempts': 1},
            {'cleanup': {'status': 'CLEANED', 'retry_prohibited': False}},
        ):
            with self.subTest(marker=marker):
                self.item.update(marker)
                try:
                    self.assert_rejected(self.match(), 'RUN_UNRECONCILED')
                    self.source_hash.assert_not_called()
                    self.snapshot.assert_not_called()
                finally:
                    for field in marker:
                        del self.item[field]

    def test_restored_failure_requires_complete_and_current_snapshot_scope(self):
        report = self.failed_attempt()
        self.item.update(attempts=1, ended_at=report['ended_at'], verification=report,
                         retry_requires_change=True, attempt_history=[report],
                         failed_files=dict(self.files[_TASK]), failed_tools=dict(self.tools),
                         cleanup={'status': 'CLEANED', 'retry_prohibited': False},
                         effect_review=self.effect_review())
        baseline = deepcopy(self.item)
        case_values = (
            ('failed_files', {}, False),
            ('failed_files', {self.item['test']: self.files[_TASK][self.item['test']]}, True),
            ('failed_files', {**self.files[_TASK], 'extra.py': '1' * 64}, True),
            ('failed_tools', {}, False),
            ('failed_tools', {'other.py': '1' * 64}, True),
            ('failed_tools', {'scripts/verifier.py': 'G' * 64}, False),
        )
        for field, value, observe_scope in case_values:
            with self.subTest(field=field, value=value):
                self.item.clear()
                self.item.update(deepcopy(baseline))
                self.item[field] = value
                if field == 'failed_files':
                    self.item['verification']['observed_files_after'] = value
                self.read_plan.reset_mock()
                stored = self.state_bytes()
                self.assert_rejected(self.match(), 'RUN_UNRECONCILED')
                self.assertEqual(self.read_plan.call_count, int(observe_scope))
                self.assertEqual(self.state_bytes(), stored)

        self.item.clear()
        self.item.update(baseline)
        self.item['failed_tools']['scripts/verifier.py'] = None
        result = self.match()
        self.assertEqual(result['status'], 'MATCH')
        self.assertIs(result['host_identity_verified'], False)
        self.assertIs(result['delivery_authorized'], False)

    def test_restored_active_failure_can_match_without_authorizing_retry(self):
        report = self.failed_attempt()
        self.item.update(attempts=1, ended_at=report['ended_at'], verification=report,
                         retry_requires_change=True, attempt_history=[report],
                         failed_files=dict(self.files[_TASK]), failed_tools=dict(self.tools),
                         cleanup={'status': 'CLEANED', 'retry_prohibited': False},
                         effect_review=self.effect_review(False))
        self.assert_rejected(self.match(), 'RUN_UNRECONCILED')
        self.item['effect_review']['host_review_declared'] = True
        self.assertEqual(self.match()['status'], 'MATCH')
        self.item['failed_files'] = {}
        self.assert_rejected(self.match(), 'RUN_UNRECONCILED')
        self.item['failed_files'] = dict(self.files[_TASK])
        self.item['effect_review']['observed_at'] = self.item['started_at']
        self.assert_rejected(self.match(), 'RUN_UNRECONCILED')
        self.item['effect_review'] = self.effect_review()
        self.item['cleanup'] = {'status': 'PRESERVED', 'retry_prohibited': True}
        self.assert_rejected(self.match(), 'RUN_UNRECONCILED')

    def test_observation_requires_complete_unambiguous_prior_history(self):
        report = self.failed_attempt()
        runner_report = report['report']
        self.item.update(attempts=2, max_attempts=3, verification=report, retry_requires_change=True,
                         failed_files=dict(self.files[_TASK]), failed_tools=dict(self.tools),
                         cleanup={'status': 'CLEANED', 'retry_prohibited': False},
                         effect_review=self.effect_review())
        self.item.pop('attempt_history')
        self.assert_rejected(self.match(), 'RUN_UNRECONCILED')
        self.item['attempt_history'] = [report]
        self.assert_rejected(self.match(), 'RUN_UNRECONCILED')
        earlier_stale = dict(report, outcome='STALE', returncode=0, reconciliation_required=False,
                             report=dict(runner_report, success=True, failures=0))
        self.item['attempt_history'] = [earlier_stale, report]
        self.assertEqual(self.match()['status'], 'MATCH')
        for earlier in (dict(report, outcome='DENIED'), dict(report, outcome='AMBIGUOUS'),
                        dict(report, returncode=77), dict(report, returncode=True),
                        dict(report, report=dict(runner_report, access_denied=True)),
                        dict(report, report=dict(runner_report, success=True))):
            with self.subTest(earlier=earlier):
                self.item['attempt_history'] = [earlier, report]
                self.assert_rejected(self.match(), 'RUN_UNRECONCILED')

    def test_incomplete_and_wrong_case_attempt_evidence_is_rejected(self):
        record = self.failed_attempt()
        runner_report = record['report']
        self.item.update(attempts=1, retry_requires_change=True,
                         failed_files=dict(self.files[_TASK]), failed_tools=dict(self.tools),
                         cleanup={'status': 'CLEANED', 'retry_prohibited': False},
                         effect_review=self.effect_review())
        for bad in (dict(record, report={'success': False, 'access_denied': False}),
                    dict(record, report=dict(runner_report, case='Acceptance.test_other')),
                    dict(record, report=dict(runner_report, tests_run=0)),
                    dict(record, report=dict(runner_report, failures=0)),
                    dict(record, case='Acceptance.test_other'), dict(record, revision=None),
                    dict(record, started_at=None), dict(record, ended_at=None),
                    dict(record, reconciliation_required=False),
                    {key: value for key, value in record.items() if key != 'elapsed_seconds'}):
            with self.subTest(bad=bad):
                self.item.update(verification=bad, attempt_history=[bad])
                self.assert_rejected(self.match(), 'RUN_UNRECONCILED')

    def test_budget_refusals_leave_run_untouched(self):
        self.item['attempts'] = self.item['max_attempts']
        before = self.state_bytes()
        self.assert_rejected(self.match(), 'RUN_BUDGET_INVALID_OR_EXHAUSTED')
        self.assertEqual(self.state_bytes(), before)
        self.item['attempts'] = 0
        self.item['started_at'] = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=1)).isoformat()
        self.assert_rejected(self.match(), 'RUN_EXPIRED')

    def test_changed_card_and_missing_test_fail_closed(self):
        self.card['contract'] = 'changed'
        self.assert_rejected(self.match(), 'CARD_MISMATCH')
        self.item['card_sha256'] = _H._digest(self.card)
        self.files[_TASK][self._test_path(_TASK)] = None
        self.assert_rejected(self.match(), 'TEST_MISSING')

    def test_protected_test_paths_are_rejected_before_file_observation(self):
        normal_test = self.item['test']
        normal_files = self.files[_TASK]
        result = self.match()
        self.assertEqual(result['status'], 'MATCH')
        self.assertEqual(result['binding'], self.finding)
        self.assertIs(result['host_identity_verified'], False)
        self.assertIs(result['delivery_authorized'], False)
        self.assertEqual(self.snapshot.call_count, 2)

        for path in ('_partials/__matcher_path_probe__.py',
                     '_BOOSTERAI/_PARTIALS/__matcher_path_probe__.py'):
            with self.subTest(path=path):
                self.item['test'] = path
                self.files[_TASK] = {**normal_files, path: normal_files[normal_test]}
                self.finding['reviewed_revision'] = self.revision()
                self.snapshot.reset_mock()

                result = self.match()
                self.snapshot.assert_not_called()
                self.assert_rejected(result, 'INVALID_TEST_CONTRACT')
                self.assertNotIn(path, str(result))

    def test_test_path_guard_requires_the_runner_suffix(self):
        for path in ('tests/__matcher_suffix_probe__.py', 'tests/.hidden.py',
                     'tests/__matcher_suffix_probe__.md', 'tests/__matcher_suffix_probe__.PY',
                     'tests/.py', 'tests/__matcher_suffix_probe__'):
            with self.subTest(path=path):
                if Path(path).suffix == '.py':
                    _H._require_test_path(path)
                else:
                    with self.assertRaisesRegex(ValueError, 'test must be a project Python file'):
                        _H._require_test_path(path)

        with self.assertRaisesRegex(ValueError, 'noncanonical path'):
            _H._require_test_path('./tests/__matcher_suffix_probe__.md')
        with self.assertRaisesRegex(ValueError, 'outside protected partials directories'):
            _H._require_test_path('_partials/__matcher_suffix_probe__.md')

    def test_non_python_test_path_is_rejected_before_file_observation(self):
        normal_test = self.item['test']
        result = self.match()
        self.assertEqual(result['status'], 'MATCH')
        self.assertEqual(result['binding'], self.finding)
        self.assertIs(result['host_identity_verified'], False)
        self.assertIs(result['delivery_authorized'], False)
        self.assertEqual(self.snapshot.call_count, 2)

        test = 'tests/__matcher_suffix_probe__.md'
        self.item['test'] = test
        self.files[_TASK][test] = self.files[_TASK][normal_test]
        self.finding['reviewed_revision'] = self.revision()
        self.snapshot.reset_mock()

        self.plan['source_sha256'] = 'e' * 64
        self.assert_rejected(self.match(), 'PLAN_MISMATCH')
        self.plan['source_sha256'] = self.item['source_sha256']
        self.item['card_sha256'] = 'e' * 64
        self.assert_rejected(self.match(), 'CARD_MISMATCH')
        self.item['card_sha256'] = _H._digest(self.card)

        result = self.match()
        self.snapshot.assert_not_called()
        self.assert_rejected(result, 'INVALID_TEST_CONTRACT')
        self.assertNotIn(test, str(result))

    def test_same_card_cannot_match_against_a_different_plan(self):
        self.plan['source_sha256'] = 'e' * 64
        self.assert_rejected(self.match(), 'PLAN_MISMATCH')
        self.snapshot.assert_not_called()

    def test_oversized_plan_is_rejected_before_raw_hashing(self):
        self.source_size.st_size = 4 * 1024 * 1024 + 1
        self.assert_rejected(self.match(), 'SOURCE_MISSING_OR_TOO_LARGE')
        self.source_hash.assert_not_called()
        self.read_plan.assert_not_called()

    def test_dependencies_use_current_transitive_evidence_in_both_passes(self):
        for task, dependent in (('parent', _TASK), ('leaf', 'parent')):
            self.cards[dependent]['depends_on'].append(task)
            self.cards[task] = self.card_for(task)
            self.files[task] = {self._test_path(task): '8' * 64, 'src/' + task + '.py': '9' * 64}
        for task in self.cards:
            if task != _TASK:
                self.state['tasks'][task] = {
                    'status': 'VERIFIED', 'card_sha256': _H._digest(self.cards[task]),
                    'test': self._test_path(task), 'verified_files': dict(self.files[task]),
                    'verified_tools': dict(self.tools),
                }
        self.item['card_sha256'] = _H._digest(self.card)
        self.finding['reviewed_revision'] = self.revision()
        self.assertEqual(self.match()['status'], 'MATCH')
        self.files['leaf']['src/leaf.py'] = 'b' * 64
        self.assert_rejected(self.match(), 'PREREQUISITE_STALE')
        self.files['leaf']['src/leaf.py'] = '9' * 64
        leaf_reads = 0

        def changing_leaf(root, card, test):
            nonlocal leaf_reads
            observed = self.file_hashes(root, card, test)
            if card['id'] == 'leaf':
                leaf_reads += 1
                if leaf_reads == 2:
                    observed['src/leaf.py'] = 'b' * 64
            return observed

        self.snapshot.side_effect = changing_leaf
        self.assert_rejected(self.match(), 'PREREQUISITE_STALE')

    def test_state_change_including_same_bytes_replacement_is_rejected(self):
        initial = self.state_bytes()
        for raw, identity in ((initial[1], (1, 9, 3, 4, 1)), (initial[1] + b' ', initial[2])):
            with self.subTest(raw_changed=raw != initial[1]):
                self.read_state.side_effect = [initial, (initial[0], raw, identity)]
                self.assert_rejected(self.match(), 'SNAPSHOT_CHANGED')

    def test_source_file_and_tool_changes_between_observations(self):
        checks = (
            (self.source_hash, None, [_RAW_SOURCE_SHA256, '8' * 64]),
            (self.snapshot, self.file_hashes,
             [self.files[_TASK], {**self.files[_TASK], 'src/scope.py': 'c' * 64}]),
            (self.tool_snapshot, lambda: dict(self.tools),
             [self.tools, {**self.tools, 'scripts/verifier.py': 'c' * 64}]),
        )
        for method, original, observations in checks:
            with self.subTest(method=method._mock_name):
                method.side_effect = observations
                self.assert_rejected(self.match(), 'SNAPSHOT_CHANGED')
                method.side_effect = original

    def test_source_snapshot_hashes_the_exact_buffer(self):
        plan, pinned = self.source_document()
        self.use_source_reads((pinned,) * 3)
        bundle, cards, digest = _READ_PLAN(Path('in-memory'), _SOURCE)
        self.assertEqual(bundle, _H._CARDS.generate_cards(plan))
        self.assertEqual(cards, {_TASK: bundle['cards'][0]})
        self.assertEqual(digest, hashlib.sha256(pinned).hexdigest())

        other = pinned.replace(b'"plan-b"', b'"plan-a"', 1)
        for buffers in ((pinned, other, pinned), (pinned, pinned, other)):
            self.use_source_reads(buffers)
            with self.assertRaisesRegex(ValueError, 'source changed while reading'):
                _READ_PLAN(Path('in-memory'), _SOURCE)

    def test_cli_binds_the_bytes_read_by_both_plan_parses(self):
        plan, pinned = self.source_document()
        other = pinned.replace(b'"plan-b"', b'"plan-a"', 1)
        bundle = _H._CARDS.generate_cards(plan)
        self.card = bundle['cards'][0]
        self.item.update(source_sha256=bundle['source_sha256'], card_sha256=_H._digest(self.card))
        self.finding['reviewed_revision'] = self.revision()
        self.read_plan.side_effect = _READ_PLAN
        finding = json.dumps(self.finding).encode('utf-8')

        self.use_source_reads((pinned,) * 8)
        status, result = self.cli(finding)
        self.assertEqual((status, result['status']), (0, 'MATCH'))
        self.assertIs(result['host_identity_verified'], False)
        self.assertIs(result['delivery_authorized'], False)

        for label, before, first, second, after in (
            ('A/B/B/A', other, pinned, pinned, other),
            ('B/A/B/B', pinned, other, pinned, pinned),
            ('B/B/A/B', pinned, pinned, other, pinned),
            ('B/B/B/A', pinned, pinned, pinned, other),
        ):
            with self.subTest(reads=label):
                # Each parse hashes the file before and after reading its buffer.
                self.use_source_reads((before,) + (first,) * 3 + (second,) * 3 + (after,))
                status, result = self.cli(finding)
                self.assert_rejected(result, 'SNAPSHOT_CHANGED')
                self.assertEqual(status, 1)

    def test_unavailable_and_denied_observations_redact_input(self):
        self.read_state.side_effect = None
        self.read_state.return_value = (None, None, None)
        self.assert_rejected(self.match(), 'STATE_MISSING')
        self.read_state.side_effect = PermissionError('private path')
        result = self.match()
        self.assert_rejected(result, 'READ_DENIED')
        self.assertNotIn('private path', str(result))

    def test_invalid_finding_shape_and_digest(self):
        for changes in ({'unrecognized': True}, {'verdict': 'PASSED'}, {'finding_sha256': 'bad'},
                        {'finding_id': 'abc\nxyz'}, {'recipient': {'session_id': 'work-session'}}):
            with self.subTest(changes=changes):
                self.assert_rejected(self.match(dict(self.finding, **changes)), 'INVALID_FINDING')
        self.read_state.assert_not_called()

    def cli(self, raw, extra=(), *, root_args=('--root', 'in-memory')):
        output = io.StringIO()
        stdin = None if raw is None else io.TextIOWrapper(io.BytesIO(raw))
        argv = [*root_args, '--source', _SOURCE, '--task', _TASK, '--run-id', _RUN,
                '--session-id', 'work-session', '--turn-id', 'work-turn']
        with patch.object(sys, 'stdin', stdin), redirect_stdout(output):
            status = _MATCHER.main(argv + list(extra))
        return status, json.loads(output.getvalue())

    def test_cli_positive_and_duplicate_or_oversized_json(self):
        raw = json.dumps(self.finding).encode('utf-8')
        status, result = self.cli(raw)
        self.assertEqual(status, 0)
        self.assertEqual(result['binding'], self.finding)
        for invalid in (raw.replace(b'"turn_id":', b'"turn_id": "other", "turn_id":'),
                        raw + b' ' * (16 * 1024), b'\xff'):
            status, result = self.cli(invalid)
            self.assertEqual(status, 2)
            self.assert_rejected(result, 'INVALID_FINDING')

    def test_cli_rejects_repeated_selectors_before_reading_stdin_or_state(self):
        for extra in (('--root', 'in-memory'), ('--source', _SOURCE), ('--task', _TASK),
                      ('--run-id', _RUN), ('--run-id', '4' * 32),
                      ('--run-id=' + _RUN,), ('--run-id=' + '4' * 32,),
                      ('--session-id', 'work-session'), ('--session-id=other-session',),
                      ('--turn-id', 'work-turn')):
            with self.subTest(extra=extra):
                status, result = self.cli(None, extra)
                self.assertEqual(status, 2)
                self.assert_rejected(result, 'INVALID_CONTEXT')
        self.read_state.assert_not_called()
        self.read_plan.assert_not_called()

    @staticmethod
    def blank_selector_args(flag):
        for blank in ('', ' ', '\t', '\u00a0', ' \t\u00a0'):
            yield flag, blank
            yield (flag + '=' + blank,)

    def test_cli_rejects_empty_root_before_reading_stdin_or_state(self):
        for root_args in self.blank_selector_args('--root'):
            with self.subTest(root_args=root_args):
                status, result = self.cli(None, root_args=root_args)
                self.assertEqual(status, 2)
                self.assert_rejected(result, 'INVALID_CONTEXT')
                _H._CORE._root.assert_not_called()
                self.read_state.assert_not_called()
                self.read_plan.assert_not_called()

        raw = json.dumps(self.finding).encode('utf-8')
        status, result = self.cli(raw, root_args=('--root', '.'))
        self.assertEqual((status, result['status']), (0, 'MATCH'))
        self.assertEqual(result['binding'], self.finding)
        self.assertIs(result['host_identity_verified'], False)
        self.assertIs(result['delivery_authorized'], False)
        _H._CORE._root.assert_called_once_with('.')
        self.assertEqual(self.read_state.call_count, 2)
        self.assertEqual(self.read_plan.call_count, 2)

        root = ' checkout with spaces'
        status, result = self.cli(raw, root_args=('--root', root))
        self.assertEqual((status, result['status']), (0, 'MATCH'))
        _H._CORE._root.assert_called_with(root)

    def test_cli_rejects_empty_non_root_selectors_before_reading_stdin_or_state(self):
        selectors = (
            ('--source', _SOURCE), ('--task', _TASK), ('--run-id', _RUN),
            ('--session-id', _CONTEXT['session_id']), ('--turn-id', _CONTEXT['turn_id']),
        )
        for blank_flag, _ in selectors:
            for blank_args in self.blank_selector_args(blank_flag):
                with self.subTest(blank_args=blank_args):
                    argv = ['--root', '.']
                    for flag, value in selectors:
                        argv.extend(blank_args if flag == blank_flag else (flag, value))
                    output = io.StringIO()
                    with patch.object(sys, 'stdin', None), redirect_stdout(output):
                        status = _MATCHER.main(argv)
                    self.assertEqual(status, 2)
                    self.assert_rejected(json.loads(output.getvalue()), 'INVALID_CONTEXT')
        _H._CORE._root.assert_not_called()
        self.read_state.assert_not_called()
        self.read_plan.assert_not_called()

    def test_cli_rejects_malformed_nonblank_selectors_before_consuming_finding(self):
        selectors = {'root': '.', 'source': _SOURCE, 'task': _TASK, 'run-id': _RUN,
                     'session-id': _CONTEXT['session_id'], 'turn-id': _CONTEXT['turn_id']}
        invalid = (('source', '../plan.json'), ('source', 'CON.json'),
                   ('task', 'a\x07b'), ('run-id', 'a' * 31),
                   ('session-id', ' leading'), ('turn-id', 'x' * 513))
        for name, value in invalid:
            argv = []
            for selector, expected in selectors.items():
                argv.extend(('--' + selector, value if selector == name else expected))
            output = io.StringIO()
            with self.subTest(name=name, value=value):
                with patch.object(sys, 'stdin', None), redirect_stdout(output):
                    status = _MATCHER.main(argv)
                self.assertEqual(status, 2)
                self.assert_rejected(json.loads(output.getvalue()), 'INVALID_CONTEXT')
        _H._CORE._root.assert_not_called()
        self.read_state.assert_not_called()
        self.read_plan.assert_not_called()

    def test_cli_requires_cleanup_evidence_for_a_restored_active_attempt(self):
        record = self.failed_attempt()
        self.item.update(attempts=1, ended_at=record['ended_at'], verification=record,
                         retry_requires_change=True, attempt_history=[record],
                         failed_files=dict(record['observed_files_after']), failed_tools=dict(self.tools),
                         effect_review=self.effect_review(), scratch=None)
        raw = json.dumps(self.finding).encode('utf-8')

        status, result = self.cli(raw)
        self.assertEqual(status, 1)
        self.assert_rejected(result, 'RUN_UNRECONCILED')
        for cleanup in (None, {'status': 'CLEANED', 'retry_prohibited': True},
                        {'status': 'ACCESS_DENIED', 'retry_prohibited': True},
                        {'status': 'PRESERVED', 'retry_prohibited': True}):
            with self.subTest(cleanup=cleanup):
                self.item['cleanup'] = cleanup
                status, result = self.cli(raw)
                self.assertEqual(status, 1)
                self.assert_rejected(result, 'RUN_UNRECONCILED')

        self.item['cleanup'] = {'status': 'CLEANED', 'retry_prohibited': False}
        self.item['scratch'] = 'retained-control'
        status, result = self.cli(raw)
        self.assertEqual(status, 1)
        self.assert_rejected(result, 'RUN_UNRECONCILED')
        self.read_plan.assert_not_called()

        self.item['scratch'] = None
        self.state['tasks']['legacy-peer'] = {'status': 'STALE', 'attempts': 5}
        status, result = self.cli(raw)
        self.assertEqual((status, result['status']), (0, 'MATCH'))
        self.assertIs(result['host_identity_verified'], False)
        self.assertIs(result['delivery_authorized'], False)

    def test_cli_rejects_attempt_ending_before_it_started(self):
        record = self.failed_attempt()
        self.item.update(attempts=1, ended_at=record['ended_at'], verification=record,
                         retry_requires_change=True, attempt_history=[record],
                         failed_files=dict(record['observed_files_after']), failed_tools=dict(self.tools),
                         cleanup={'status': 'CLEANED', 'retry_prohibited': False},
                         effect_review=self.effect_review())
        raw = json.dumps(self.finding).encode('utf-8')

        status, result = self.cli(raw)
        self.assertEqual((status, result['status']), (0, 'MATCH'))

        ended = dt.datetime.fromisoformat(record['ended_at'])
        other_zone = dt.timezone(dt.timedelta(hours=2))
        record['started_at'] = ended.astimezone(other_zone).isoformat()
        status, result = self.cli(raw)
        self.assertEqual((status, result['status']), (0, 'MATCH'))

        record['started_at'] = (ended + dt.timedelta(seconds=1)).isoformat()
        status, result = self.cli(raw)
        self.assertEqual(status, 1)
        self.assert_rejected(result, 'RUN_UNRECONCILED')


if __name__ == '__main__':
    unittest.main()
