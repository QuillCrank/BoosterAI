"""Run the packaged Dispatcher entry contract through subprocesses."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from copy import deepcopy
from decimal import MAX_EMAX, MIN_ETINY
import hashlib
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import time
import unittest

from repo_temp import workspace


ROOT = Path(__file__).resolve().parents[1]
ENTRY = ROOT / 'scripts/dispatcher_startup_28a6d5c1.py'
HOST = '10000000-0000-4000-8000-000000000001'
DISPATCHER = '10000000-0000-4000-8000-000000000002'
WORKER = '10000000-0000-4000-8000-000000000003'
WRONG_WORKER = '10000000-0000-4000-8000-000000000004'
TURN = '10000000-0000-4000-8000-000000000005'
PROJECT = '10000000-0000-4000-8000-000000000006'
STOP_RUN = 'stop:1:C:\\Fixture \u0130ndex\\.codex\\hooks.json'
STOP_DEFINITION = 'sha256:' + 'a' * 64


class DispatcherStartupTests(unittest.TestCase):
    def setUp(self):
        self.project = workspace(self)

    def run_entry(self, *args, event=None):
        if args[0] not in ('hook', 'status', 'quota-check'):
            args = (*args, '--project', PROJECT, '--project-root', str(self.project))
        result = subprocess.run(
            [sys.executable, '-I', '-S', '-B', str(ENTRY), *args], cwd=self.project,
            input=json.dumps(event) if event else '', text=True, encoding='utf-8',
            capture_output=True, check=True, timeout=10)
        self.assertEqual(result.stderr, '')
        return json.loads(result.stdout)

    def event(self, name='SessionStart', source='startup', session=HOST):
        return {'hook_event_name': name, 'source': source, 'session_id': session,
                'cwd': str(self.project)}

    def reserve(self, target=WORKER, evidence='a' * 64, *, job='DSP-check', sender=HOST, turn=TURN):
        return self.run_entry('reserve-order', '--dispatcher', DISPATCHER,
                              '--recipient', target, '--job', job,
                              '--sender', sender, '--turn', turn, '--evidence', evidence)

    def quota_event(self):
        """Return a fresh scoped observation with the weekly window at the threshold."""
        now = int(time.time())
        scope = {'client': 'codex', 'hostId': 'local', 'accountId': 'test-account',
                 'sessionId': HOST, 'title': 'Quota acceptance'}
        bucket = {'limitId': 'codex', 'credits': {'balance': '1999.99', 'unlimited': False},
                  'primary': {'windowDurationMins': 300, 'usedPercent': 91, 'resetsAt': now + 300},
                  'secondary': {'windowDurationMins': 10080, 'usedPercent': 97, 'resetsAt': now + 600}}
        result = {'accountId': 'test-account', 'rateLimitsByLimitId': {'codex': bucket},
                  'rateLimitResetCredits': {'availableCount': 0, 'credits': None}}
        return {'expected': scope, 'observation': {'scope': dict(scope), 'observedAt': now,
                                                  'result': result}, 'checkpointed': False}

    def test_quota_thresholds_apply_to_duration_and_existing_checkpoint(self):
        for credit, resets, weekly, five_hour, checkpointed, status in (
            ('1999', 0, 97, 91, False, 'CHECKPOINT_REQUIRED'),
            ('1999.99', 0, 96, 92, False, 'QUOTA_CLEAR'),
            ('1999.99', 0, 96.99, 91.99, False, 'QUOTA_CLEAR'),
            ('2000', 0, 97, 92, False, 'QUOTA_CLEAR'),
            ('1999.99', 1, 97, 92, False, 'QUOTA_UNKNOWN'),
            ('1999.99', 0, 97, 92, True, 'QUOTA_HOLD'),
            ('2000', 0, 97, 92, True, 'RESUME_ELIGIBLE'),
        ):
            with self.subTest(status=status, credit=credit, weekly=weekly, five_hour=five_hour):
                event = self.quota_event()
                result = event['observation']['result']
                bucket = result['rateLimitsByLimitId']['codex']
                bucket['credits']['balance'] = credit
                bucket['primary']['usedPercent'] = five_hour
                bucket['secondary']['usedPercent'] = weekly
                result['rateLimitResetCredits']['availableCount'] = resets
                event['checkpointed'] = checkpointed
                self.assertEqual(self.run_entry('quota-check', event=event), {'status': status})
        self.assertFalse((self.project / '_boosterAI').exists())

    def test_quota_reset_checks_covered_active_windows_independently(self):
        event = self.quota_event()
        observation = event['observation']
        result = observation['result']
        bucket = result['rateLimitsByLimitId']['codex']
        credit = 'synthetic-approved-offer'
        result['rateLimitResetCredits'] = {'availableCount': 1, 'credits': [
            {'id': credit, 'resetType': 'codexRateLimits', 'status': 'available', 'expiresAt': None}]}
        observation['resetAuthority'] = {
            'coverageByCreditId': {credit: [300]}, 'approvedCreditId': credit,
            'assistantAllowed': True, 'customerApproved': True, 'accountReceipt': 'clear',
            'accountWideExecutor': 'synthetic-executor', 'accountStore': 'synthetic-store',
        }
        bucket['secondary']['usedPercent'] = 96
        bucket['primary']['usedPercent'] = 96
        self.assertEqual(self.run_entry('quota-check', event=event), {'status': 'RESET_CANDIDATE'})
        bucket['primary']['usedPercent'] = 95.99
        self.assertEqual(self.run_entry('quota-check', event=event), {'status': 'QUOTA_CLEAR'})
        bucket['primary']['usedPercent'] = 96
        observation['resetAuthority']['coverageByCreditId'][credit] = [10080]
        self.assertEqual(self.run_entry('quota-check', event=event), {'status': 'QUOTA_CLEAR'})
        bucket['secondary']['usedPercent'] = 98
        self.assertEqual(self.run_entry('quota-check', event=event), {'status': 'RESET_CANDIDATE'})
        observation['resetAuthority']['coverageByCreditId'][credit] = [10080, 300]
        self.assertEqual(self.run_entry('quota-check', event=event), {'status': 'RESET_CANDIDATE'})
        observation['resetAuthority']['approvedCreditId'] = 'different-offer'
        self.assertEqual(self.run_entry('quota-check', event=event), {'status': 'RESET_PERMISSION_REQUIRED'})
        self.assertFalse((self.project / '_boosterAI').exists())

    def test_quota_weekly_only_can_resume_and_short_window_is_fallback(self):
        event = self.quota_event()
        event['checkpointed'] = True
        bucket = event['observation']['result']['rateLimitsByLimitId']['codex']
        short = bucket.pop('primary')
        bucket['secondary']['usedPercent'] = 20
        self.assertEqual(self.run_entry('quota-check', event=event), {'status': 'RESUME_ELIGIBLE'})
        bucket['secondary']['usedPercent'] = 97
        self.assertEqual(self.run_entry('quota-check', event=event), {'status': 'QUOTA_HOLD'})
        del bucket['secondary']
        bucket['primary'] = dict(short, usedPercent=92)
        self.assertEqual(self.run_entry('quota-check', event=event), {'status': 'QUOTA_HOLD'})
        del bucket['primary']
        self.assertEqual(self.run_entry('quota-check', event=event), {'status': 'QUOTA_UNKNOWN'})

    def test_quota_uses_legacy_when_codex_per_limit_bucket_is_absent(self):
        event = self.quota_event()
        result = event['observation']['result']
        legacy = result['rateLimitsByLimitId'].pop('codex')
        result['rateLimits'] = legacy
        healthy = deepcopy(legacy)
        healthy['secondary']['usedPercent'] = 96
        for buckets, checkpointed, expected in (
            (None, False, 'CHECKPOINT_REQUIRED'),
            ({}, False, 'CHECKPOINT_REQUIRED'),
            ({'other': {'limitId': 'other'}}, True, 'QUOTA_HOLD'),
            ({'codex': healthy}, False, 'QUOTA_CLEAR'),
            ({'codex': None}, False, 'QUOTA_UNKNOWN'),
            ({'codex': {'limitId': 'other'}}, False, 'QUOTA_UNKNOWN'),
            ([], False, 'QUOTA_UNKNOWN'),
        ):
            with self.subTest(buckets=buckets, checkpointed=checkpointed):
                result['rateLimitsByLimitId'] = buckets
                event['checkpointed'] = checkpointed
                self.assertEqual(self.run_entry('quota-check', event=event), {'status': expected})
        result['rateLimitsByLimitId'] = {}
        result['rateLimits'] = {**legacy, 'limitId': 'other'}
        self.assertEqual(self.run_entry('quota-check', event=event), {'status': 'QUOTA_UNKNOWN'})
        self.assertEqual(list(self.project.iterdir()), [])

    def test_quota_missing_stale_or_mismatched_data_is_nonblocking(self):
        base = self.quota_event()
        for case in ('missing balance', 'missing bank', 'expired window', 'stale observation',
                     'other title', 'other session', 'other account', 'wrong bucket', 'wrong duration'):
            with self.subTest(case=case):
                event = deepcopy(base)
                if case in ('expired window', 'wrong duration'):
                    event['observation']['result']['rateLimitsByLimitId']['codex'].pop('primary')
                read = event['observation']
                result = read['result']
                bucket = result['rateLimitsByLimitId']['codex']
                if case == 'missing balance':
                    bucket['credits']['balance'] = None
                elif case == 'missing bank':
                    result['rateLimitResetCredits'] = {'credits': []}
                elif case == 'expired window':
                    bucket['secondary']['resetsAt'] = read['observedAt']
                elif case == 'stale observation':
                    read['observedAt'] -= 61
                elif case == 'other title':
                    read['scope']['title'] = 'Unrelated task'
                elif case == 'other session':
                    read['scope']['sessionId'] = WORKER
                elif case == 'other account':
                    result['accountId'] = 'other-account'
                elif case == 'wrong bucket':
                    result['rateLimitsByLimitId'] = {'codex_other': bucket}
                else:
                    bucket['secondary']['windowDurationMins'] = 1440
                self.assertEqual(self.run_entry('quota-check', event=event), {'status': 'QUOTA_UNKNOWN'})
                event['checkpointed'] = True
                self.assertEqual(self.run_entry('quota-check', event=event),
                                 {'status': 'QUOTA_UNKNOWN'})

    def test_quota_window_must_already_be_active_at_observation(self):
        for weekly, five_hour, beyond_week, status in (
            (96, 92, 15, 'QUOTA_HOLD'),
            (97, 91, 15, 'RESUME_ELIGIBLE'),
            (96, 92, 0, 'RESUME_ELIGIBLE'),
            (97, 91, 0, 'QUOTA_HOLD'),
        ):
            with self.subTest(weekly=weekly, five_hour=five_hour, beyond_week=beyond_week):
                event = self.quota_event()
                event['checkpointed'] = True
                observed = event['observation']
                observed['observedAt'] -= 30
                bucket = observed['result']['rateLimitsByLimitId']['codex']
                bucket['primary']['usedPercent'] = five_hour
                bucket['secondary'].update(
                    usedPercent=weekly, resetsAt=observed['observedAt'] + 10080 * 60 + beyond_week,
                )
                self.assertEqual(self.run_entry('quota-check', event=event), {'status': status})
        self.assertEqual(list(self.project.iterdir()), [])

    def test_quota_unrepresentable_number_returns_fixed_reconciliation(self):
        event = self.quota_event()
        event['checkpointed'] = True
        raw = json.dumps(event)
        invalid = raw.replace('"usedPercent": 97', '"usedPercent": 1e99999999999999999999999')
        self.assertNotEqual(invalid, raw)
        result = subprocess.run(
            [sys.executable, '-I', '-S', '-B', str(ENTRY), 'quota-check'],
            cwd=self.project, input=invalid, text=True, encoding='utf-8',
            capture_output=True, check=True, timeout=10)
        self.assertEqual(result.stderr, '')
        self.assertEqual(json.loads(result.stdout), {'status': 'RECONCILE'})
        self.assertFalse((self.project / '_boosterAI').exists())

    def test_quota_decimal_limits_match_the_standard_library_backends(self):
        event = self.quota_event()
        event['checkpointed'] = True
        raw = json.dumps(event)
        weekly = '"usedPercent": 97'
        self.assertIn(weekly, raw)
        # A fresh child loads decimal's normal fallback when _decimal is unavailable.
        pure_decimal_entry = (
            'import runpy, sys; sys.modules["_decimal"] = None; '
            'from decimal import Decimal; from _pydecimal import Decimal as PureDecimal; '
            'assert Decimal is PureDecimal; runpy.run_path(sys.argv.pop(1), run_name="__main__")'
        )
        tokens = (
            ('1e+99999999999999999999999', 'RECONCILE'),
            ('1e-99999999999999999999999', 'RECONCILE'),
            (f'0e{MAX_EMAX + 1}', 'RECONCILE'),
            (f'12e{MAX_EMAX}', 'RECONCILE'),
            (f'1.0e{MIN_ETINY}', 'RECONCILE'),
            (f'0.0e{MAX_EMAX + 1}', 'RESUME_ELIGIBLE'),
            (f'1e{MAX_EMAX}', 'RESUME_ELIGIBLE'),
            (f'1e{MIN_ETINY}', 'RESUME_ELIGIBLE'),
            ('1e1000', 'RESUME_ELIGIBLE'),
            ('"1e99999999999999999999999"', 'RESUME_ELIGIBLE'),
            ('9.7e1', 'QUOTA_HOLD'),
        )
        for backend in ((), ('-c', pure_decimal_entry)):
            for token, status in tokens:
                with self.subTest(pure_decimal=bool(backend), token=token):
                    result = subprocess.run(
                        [sys.executable, '-I', '-S', '-B', *backend, str(ENTRY), 'quota-check'],
                        cwd=self.project, input=raw.replace(weekly, '"usedPercent": ' + token),
                        text=True, encoding='utf-8', capture_output=True, check=True, timeout=10)
                    self.assertEqual(result.stderr, '')
                    self.assertEqual(json.loads(result.stdout), {'status': status})
        self.assertFalse((self.project / '_boosterAI').exists())
        self.run_entry('stop')
        stopped = subprocess.run(
            [sys.executable, '-I', '-S', '-B', '-c', pure_decimal_entry, str(ENTRY), 'quota-check'],
            cwd=self.project, input=raw.replace(weekly, '"usedPercent": ' + tokens[0][0]),
            text=True, encoding='utf-8', capture_output=True, check=True, timeout=10)
        self.assertEqual(stopped.stderr, '')
        self.assertEqual(json.loads(stopped.stdout), {'status': 'STOPPED'})

    def test_quota_balance_string_limits_match_decimal_backends(self):
        event = self.quota_event()
        event['checkpointed'] = True
        credits = event['observation']['result']['rateLimitsByLimitId']['codex']['credits']
        pure_decimal_entry = (
            'import runpy, sys; sys.modules["_decimal"] = None; '
            'from decimal import Decimal; from _pydecimal import Decimal as PureDecimal; '
            'assert Decimal is PureDecimal; runpy.run_path(sys.argv.pop(1), run_name="__main__")'
        )
        for backend in ((), ('-c', pure_decimal_entry)):
            for balance, status in (
                (f'1e{MAX_EMAX + 1}', 'QUOTA_UNKNOWN'),
                (f'1e{MIN_ETINY - 1}', 'QUOTA_UNKNOWN'),
                (f'1e{MAX_EMAX}', 'RESUME_ELIGIBLE'),
                (f'1e{MIN_ETINY}', 'QUOTA_HOLD'),
                ('1999.99', 'QUOTA_HOLD'),
                ('2000', 'RESUME_ELIGIBLE'),
            ):
                with self.subTest(pure_decimal=bool(backend), balance=balance):
                    credits['balance'] = balance
                    result = subprocess.run(
                        [sys.executable, '-I', '-S', '-B', *backend, str(ENTRY), 'quota-check'],
                        cwd=self.project, input=json.dumps(event), text=True, encoding='utf-8',
                        capture_output=True, check=True, timeout=10)
                    self.assertEqual(result.stderr, '')
                    self.assertEqual(json.loads(result.stdout), {'status': status})
        self.assertEqual(list(self.project.iterdir()), [])

    def test_quota_is_routed_on_startup_and_cannot_override_stop(self):
        reply = self.run_entry('hook', event=self.event())['hookSpecificOutput']['additionalContext']
        self.assertIn('before new work, reservation, or dispatch and at a safe step boundary', reply)
        self.assertIn('Use quota-check with a fresh authorized host read', reply)
        self.run_entry('stop')
        event = self.quota_event()
        event['checkpointed'] = True
        event['observation']['result']['rateLimitResetCredits']['availableCount'] = 1
        self.assertEqual(self.run_entry('quota-check', event=event), {'status': 'STOPPED'})

    def test_duplicate_project_root_does_not_select_the_last_value(self):
        self.assertEqual(self.run_entry('pool', 'inspect', '--actor', HOST), {'status': 'UNBOUND'})
        for extra_root in (self.project, self.project.parent):
            with self.subTest(extra_root=extra_root):
                self.assertEqual(self.run_entry('pool', 'inspect', '--actor', HOST,
                                                '--project-root', str(extra_root)),
                                 {'status': 'RECONCILE'})
        self.assertFalse((self.project / '_boosterAI').exists())

    def test_repeated_identity_selectors_hold_before_dispatch(self):
        order = ('reserve-order', '--dispatcher', DISPATCHER, '--recipient', WORKER,
                 '--job', 'independent', '--sender', HOST, '--turn', TURN, '--evidence', 'a' * 64)
        cases = [
            ('pool', 'inspect', '--actor', WORKER, '--actor', HOST),
            ('pool', 'inspect', '--actor', HOST, '--project', WORKER),
            ('reserve-create', '--startup-thread', WORKER, '--startup-thread', HOST),
            ('bind', '--thread', DISPATCHER, '--startup-thread', WORKER, '--startup-thread', HOST),
            ('bind', '--thread', DISPATCHER, '--thread', DISPATCHER),
        ]
        cases.extend((*order, flag, value) for flag, value in zip(order[1::2], order[2::2]))
        for args in cases:
            with self.subTest(command=args[0], selector=args[-2]):
                self.assertEqual(self.run_entry(*args), {'status': 'RECONCILE'})
        self.assertFalse((self.project / '_boosterAI').exists())

    def test_startup_reuses_binding_and_concurrent_reservations_are_once_only(self):
        event = self.run_entry('hook', event=self.event())
        self.assertIn('reserve-create', event['hookSpecificOutput']['additionalContext'])
        self.assertFalse((self.project / '_boosterAI').exists())
        self.assertEqual(self.run_entry('reserve-create', '--startup-thread', HOST)['status'], 'RESERVED')
        self.assertEqual(self.run_entry('reserve-create', '--startup-thread', HOST)['status'], 'RECONCILE')
        self.assertEqual(self.run_entry('bind', '--thread', WRONG_WORKER, '--startup-thread', WORKER)['status'], 'CONFLICT')
        self.assertEqual(self.run_entry('bind', '--thread', DISPATCHER, '--startup-thread', HOST)['status'], 'BOUND')
        self.assertEqual(self.run_entry('bind', '--thread', WRONG_WORKER)['status'], 'CONFLICT')
        self.assertEqual(self.run_entry('reserve-create', '--startup-thread', HOST)['thread'], DISPATCHER)
        with ThreadPoolExecutor(max_workers=2) as workers:
            reservations = list(workers.map(self.reserve, (WORKER, WORKER)))
        self.assertCountEqual([item['status'] for item in reservations], ['RESERVED', 'RECONCILE'])
        winner, = [item for item in reservations if item['status'] == 'RESERVED']
        self.assertEqual(winner['recipient'], WORKER)
        after_restart = self.run_entry('hook', event=self.event(source='resume'))
        self.assertIn(DISPATCHER, after_restart['hookSpecificOutput']['additionalContext'])
        self.assertEqual(self.reserve(WRONG_WORKER, evidence='c' * 64), {**winner, 'status': 'RECONCILE'})
        record = self.project / '_boosterAI' / 'dispatcher.sqlite3'
        with closing(sqlite3.connect(record.as_uri() + '?mode=ro', uri=True)) as database:
            self.assertEqual(database.execute('SELECT report, recipient, evidence FROM orders').fetchall(),
                             [(winner['report'], WORKER, 'a' * 64)])

    def test_legacy_job_reservation_is_shared_across_report_origins(self):
        self.assertEqual(self.run_entry('bind', '--thread', DISPATCHER)['status'], 'BOUND')
        with ThreadPoolExecutor(max_workers=2) as workers:
            first = workers.submit(self.reserve)
            second = workers.submit(self.reserve, WRONG_WORKER, 'b' * 64,
                                    sender=WORKER, turn=WRONG_WORKER)
            reservations = [first.result(), second.result()]
        self.assertCountEqual([item['status'] for item in reservations], ['RESERVED', 'RECONCILE'])
        winner, = [item for item in reservations if item['status'] == 'RESERVED']
        held = {**winner, 'status': 'RECONCILE'}
        # A busy contender may return before reading the stored order.
        loser, = [item for item in reservations if item['status'] == 'RECONCILE']
        self.assertIn(loser, ({'status': 'RECONCILE'}, held))
        record = self.project / '_boosterAI' / 'dispatcher.sqlite3'
        with closing(sqlite3.connect(record)) as database:
            self.assertEqual(database.execute(
                'SELECT report, recipient FROM orders').fetchall(), [(winner['report'], winner['recipient'])])
        before = record.read_bytes()
        self.run_entry('hook', event=self.event(source='resume', session=DISPATCHER))
        self.assertEqual(self.reserve(WRONG_WORKER, 'c' * 64, sender=WORKER, turn=PROJECT), held)
        self.assertEqual(record.read_bytes(), before)
        self.assertEqual(self.reserve(WRONG_WORKER, job='independent')['status'], 'RESERVED')

    def test_dispatcher_resume_supplies_bounded_task_readback(self):
        self.assertEqual(self.run_entry('bind', '--thread', DISPATCHER)['status'], 'BOUND')
        record = self.project / '_boosterAI' / 'dispatcher.sqlite3'
        before = record.read_bytes()

        event = self.event(source='resume', session=DISPATCHER)
        context = self.run_entry('hook', event=event)['hookSpecificOutput']['additionalContext']
        self.assertIn('maxOutputCharsPerItem at most 20000', context)
        self.assertIn('page.nextCursor for older turns', context)
        self.assertIn('nextItemCursor as itemCursor for older items', context)
        self.assertIn('A failed or truncated read keeps the original attempt pending', context)
        self.assertEqual(record.read_bytes(), before)

    def test_interruption_of_bound_dispatcher_persists_and_harness_stop_is_respected(self):
        self.run_entry('bind', '--thread', DISPATCHER)
        self.assertEqual(self.run_entry('hook', event=self.event(name='Interrupt')), {})
        self.assertEqual(self.run_entry('status')['status'], 'READY')
        harness = self.project / '_boosterAI/harness-state.json'
        harness.write_text(json.dumps({'format': 'boosterai-harness-v1', 'stopped': False,
                                       'tasks': {'slice': {'status': 'STOP_REQUESTED'}}}), encoding='utf-8')
        self.assertEqual(self.run_entry('hook', event=self.event(source='resume')), {})
        self.assertEqual(self.reserve()['status'], 'STOPPED')
        harness.unlink()
        self.assertEqual(self.run_entry('status')['status'], 'READY')
        self.assertEqual(self.run_entry('hook', event={**self.event(name='Interrupt', session=DISPATCHER),
                                                      'permission_mode': 'plan'}), {})
        self.assertEqual(self.run_entry('hook', event=self.event(source='resume')), {})
        self.assertEqual(self.run_entry('reserve-create', '--startup-thread', HOST)['status'], 'STOPPED')
        self.assertEqual(self.reserve(evidence='b' * 64)['status'], 'STOPPED')

    def test_interrupt_before_binding_holds_pending_creation(self):
        self.assertEqual(self.run_entry('reserve-create', '--startup-thread', HOST)['status'], 'RESERVED')
        self.assertEqual(self.run_entry('hook', event=self.event(name='Interrupt', session=DISPATCHER)), {})
        self.assertEqual(self.run_entry('status')['status'], 'STOPPED')
        self.assertEqual(self.run_entry('bind', '--thread', DISPATCHER, '--startup-thread', HOST)['status'], 'STOPPED')

    def test_existing_wal_record_without_sidecars_holds_without_writing(self):
        self.assertEqual(self.run_entry('bind', '--thread', DISPATCHER)['status'], 'BOUND')
        record = self.project / '_boosterAI' / 'dispatcher.sqlite3'
        with closing(sqlite3.connect(record)) as connection:
            self.assertEqual(connection.execute('PRAGMA journal_mode=WAL').fetchone(), ('wal',))
        original = record.read_bytes()
        self.assertEqual(original[18:20], b'\x02\x02')
        inventory = set(record.parent.iterdir())
        for suffix in ('-wal', '-shm'):
            self.assertNotIn(record.with_name(record.name + suffix), inventory)

        self.assertEqual(self.run_entry('status'), {'status': 'RECONCILE'})
        self.assertEqual(self.run_entry('hook', event=self.event(source='resume')), {
            'systemMessage': 'BoosterAI Dispatcher is held pending state reconciliation.'})
        self.assertEqual(record.read_bytes(), original)
        self.assertEqual(set(record.parent.iterdir()), inventory)

    def pool(self, operation, actor=DISPATCHER, **request):
        return self.run_entry('pool', operation, '--actor', actor, event=request)

    def plan_independent_pool_jobs(self, workers, jobs=('first', 'second'), *, revision='no-effect'):
        return self.plan_pool_jobs(workers, [(job, []) for job in jobs], revision)

    def plan_pool_jobs(self, workers, jobs, revision, **legacy):
        self.assertEqual(self.run_entry('bind', '--thread', DISPATCHER)['status'], 'BOUND')
        slices = [{'id': name, 'owner': 'pool', 'contract': 'Inspect an owned fixture',
                   'inputs': [], 'outputs': ['Evidence'], 'read_files': [], 'file_owners': {},
                   'depends_on': prerequisites, 'acceptance': 'Fixture is verified',
                   'real_test': {'target': 'fixture', 'action': 'Inspect', 'expected': 'PASS'}}
                  for name, prerequisites in jobs]
        source = {'revision': revision, 'nodes': [{'id': 'slice', 'depends_on': [], 'slices': slices}]}
        result = self.pool('plan', HOST, source=source, workers=workers, **legacy)
        self.assertEqual(result['status'], 'PLANNED')
        return {'revision': revision, 'sha256': result['plan']}

    def native_stop_event(self, turn=TURN):
        return {**self.event(name='Stop', session=DISPATCHER), 'turn_id': turn,
                'permission_mode': 'default', 'stop_hook_active': False}

    def record_native_stop_origin(self, turn=TURN, job='first', *, actor=HOST, **overrides):
        event = 'codex-stop:' + DISPATCHER + ':' + turn
        proof = {'event': event, 'job': job, 'session': DISPATCHER, 'turn': turn,
                 'hook_run': STOP_RUN, 'hook_definition': STOP_DEFINITION, 'readback': 'fixture-readback-' + turn}
        return self.pool('record-stop-origin', actor, **(proof | overrides))

    def native_stop_occurrence(self, event, job):
        original = json.dumps([event, job, STOP_RUN, STOP_DEFINITION], separators=(',', ':'))
        return 'codex-stop-occurrence:' + hashlib.sha256(original.encode('ascii')).hexdigest()

    def test_native_stop_offer_survives_wait_and_queue_head_change(self):
        self.plan_independent_pool_jobs([WORKER, WRONG_WORKER])
        record = self.project / '_boosterAI/dispatcher.sqlite3'
        old_event = 'codex-stop:' + DISPATCHER + ':' + TURN
        readback = 'fixture-readback-' + TURN
        result = self.run_entry('hook', event=self.native_stop_event())
        self.assertIn('native_job first exactly once', result['reason'])
        # The predecessor's ordinary native schedule ignores the added proof key.
        # It needs no owner record, so the same WAIT and rebinding exercise can run there.
        inspected = self.pool('inspect')
        if 'native_stop_offers' in inspected:
            self.assertEqual(self.record_native_stop_origin()['status'], 'ORIGIN_RECORDED')
        snapshot = {'census': 'complete-synthetic-census', 'complete': True, 'blocked_files': [],
                    'workers': {WORKER: {'state': 'idle', 'eligible': [], 'readback': 'idle-one'},
                                WRONG_WORKER: {'state': 'idle', 'eligible': [], 'readback': 'idle-two'}}}
        before_wait = record.read_bytes()
        self.assertEqual(self.pool('schedule', event=old_event, native_job='first', native_origin=readback,
                                   **snapshot), {'status': 'WAIT'})
        self.assertEqual(record.read_bytes(), before_wait)
        snapshot['workers'][WORKER]['eligible'] = ['first']
        gone = self.pool('schedule', event='other-operator-event', **snapshot)
        self.assertEqual((gone['status'], gone['job']), ('SEND_ONCE', 'first'))
        snapshot['workers'][WORKER] = {'state': 'active', 'eligible': [], 'turn': HOST}
        snapshot['workers'][WRONG_WORKER]['eligible'] = ['second']
        before_retry = record.read_bytes()
        replay = self.pool('schedule', event=old_event, native_job='second', native_origin=readback, **snapshot)
        self.assertEqual((replay['status'], replay.get('job')), ('RECONCILE', None))
        self.assertEqual(record.read_bytes(), before_retry)
        self.assertEqual(self.run_entry('hook', event=self.native_stop_event()), {})
        self.assertEqual(self.record_native_stop_origin(job='second'), {'status': 'RECONCILE'})
        self.assertEqual(record.read_bytes(), before_retry)
        ledger = self.pool('inspect')
        first_offer = {'event': old_event, 'job': 'first',
                       'hook_run': self.native_stop_occurrence(old_event, 'first'), 'readback': readback}
        self.assertEqual(ledger['native_stop_offers'], [first_offer])
        self.assertEqual([row['state'] for row in ledger['jobs']], ['SEND', 'QUEUED'])
        self.assertEqual(self.pool('schedule', event=old_event, native_job='first', native_origin=readback,
                                   **snapshot), {'status': 'WAIT'})

        next_turn = '10000000-0000-4000-8000-000000000008'
        next_event = 'codex-stop:' + DISPATCHER + ':' + next_turn
        next_readback = 'fixture-readback-' + next_turn
        continuation = self.run_entry('hook', event=self.native_stop_event(next_turn))
        self.assertIn('native_job second exactly once', continuation['reason'])
        second_occurrence = self.native_stop_occurrence(next_event, 'second')
        before_origin = record.read_bytes()
        for override in ({'readback': readback}, {'hook_run': second_occurrence},
                         {'readback': second_occurrence}, {'hook_definition': 'invalid-definition'},
                         {'readback': STOP_DEFINITION},
                         {'hook_run': 'stop:1:fixture.hooks.json', 'readback': 'stop:1:fixture.hooks.json'}):
            with self.subTest(override=override):
                self.assertEqual(self.record_native_stop_origin(next_turn, 'second', **override),
                                 {'status': 'RECONCILE'})
                self.assertEqual(record.read_bytes(), before_origin)
        self.assertEqual(self.record_native_stop_origin(next_turn, 'second')['status'], 'ORIGIN_RECORDED')
        recorded = record.read_bytes()
        self.assertEqual(self.record_native_stop_origin(next_turn, 'second', readback='another-original-readback'),
                         {'status': 'RECONCILE'})
        self.assertEqual(record.read_bytes(), recorded)
        outcome = self.pool('schedule', event=next_event, native_job='second', native_origin=next_readback,
                            **snapshot)
        self.assertEqual((outcome['status'], outcome['worker'], outcome['job']), ('SEND_ONCE', WRONG_WORKER, 'second'))
        self.assertNotEqual(first_offer['hook_run'], second_occurrence)
        after = self.pool('inspect')
        self.assertEqual(after['native_stop_offers'], [first_offer, {
            'event': next_event, 'job': 'second', 'hook_run': second_occurrence, 'readback': next_readback}])
        self.assertEqual(after['jobs'][0], ledger['jobs'][0])
        with closing(sqlite3.connect(record)) as database:
            self.assertEqual(database.execute('SELECT event, job FROM pool_events ORDER BY rowid').fetchall(),
                             [('other-operator-event', 'first'), (next_event, 'second')])

    def test_native_stop_concurrent_offer_and_owner_origin_are_separate(self):
        self.plan_independent_pool_jobs([WORKER])
        record = self.project / '_boosterAI/dispatcher.sqlite3'
        event = 'codex-stop:' + DISPATCHER + ':' + TURN
        readback = 'fixture-readback-' + TURN
        before_offer = record.read_bytes()
        self.assertEqual(self.pool('schedule', event=event, native_job='first', native_origin=readback),
                         {'status': 'RECONCILE'})
        self.assertEqual(self.record_native_stop_origin(), {'status': 'RECONCILE'})
        self.assertEqual(record.read_bytes(), before_offer)
        with ThreadPoolExecutor(max_workers=2) as clients:
            replies = list(clients.map(lambda _: self.run_entry('hook', event=self.native_stop_event()), range(2)))
        self.assertEqual(sorted(reply.get('decision', '') for reply in replies), ['', 'block'])
        self.assertEqual(self.pool('inspect')['native_stop_offers'],
                         [{'event': event, 'job': 'first', 'hook_run': None, 'readback': None}])
        offered = record.read_bytes()
        self.assertEqual(self.pool('schedule', event=event, native_job='first', native_origin=readback),
                         {'status': 'RECONCILE'})
        self.assertEqual(self.record_native_stop_origin(actor=DISPATCHER), {'status': 'RECONCILE'})
        self.assertEqual(self.record_native_stop_origin(session=WORKER), {'status': 'RECONCILE'})
        self.assertEqual(self.record_native_stop_origin(hook_run=readback), {'status': 'RECONCILE'})
        self.assertEqual(record.read_bytes(), offered)
        with ThreadPoolExecutor(max_workers=2) as clients:
            origins = list(clients.map(lambda _: self.record_native_stop_origin(), range(2)))
        self.assertEqual(sorted(origin['status'] for origin in origins), ['ORIGIN_RECORDED', 'RECONCILE'])
        persisted = record.read_bytes()
        self.assertEqual(self.record_native_stop_origin(readback='substituted-owner-readback'), {'status': 'RECONCILE'})
        self.assertEqual(self.pool('schedule', event=event, native_job='first', native_origin='other-readback'),
                         {'status': 'RECONCILE'})
        self.assertEqual(record.read_bytes(), persisted)
        with closing(sqlite3.connect(record)) as database:
            self.assertEqual(database.execute('PRAGMA user_version').fetchone(), (22,))
            self.assertEqual(database.execute('SELECT event, job FROM pool_events').fetchall(), [])
            self.assertEqual(database.execute('SELECT receipt, turn, first_action FROM pool_jobs').fetchall(),
                             [(None, None, None), (None, None, None)])

    def test_native_stop_persists_only_offer_and_refuses_wrong_event_or_stop(self):
        event = self.native_stop_event()
        self.assertEqual(self.run_entry('hook', event=event), {})
        self.assertFalse((self.project / '_boosterAI').exists())
        self.plan_independent_pool_jobs([WORKER])
        directory = self.project / '_boosterAI'
        record = directory / 'dispatcher.sqlite3'
        def fingerprint():
            return (record.read_bytes(), record.stat().st_mtime_ns, sorted(p.name for p in directory.iterdir()))

        opening = fingerprint()
        expected = 'codex-stop:' + DISPATCHER + ':' + TURN
        result = self.run_entry('hook', event=event)
        self.assertEqual(result.get('decision'), 'block')
        self.assertIn('event ' + expected + ' and native_job first exactly once', result['reason'])
        self.assertNotEqual(fingerprint(), opening)
        self.assertEqual(self.pool('inspect')['native_stop_offers'], [
            {'event': expected, 'job': 'first', 'hook_run': None, 'readback': None}])
        opening = fingerprint()
        self.assertEqual(self.run_entry('hook', event=event), {})
        self.assertEqual(fingerprint(), opening)
        for overrides in ({'stop_hook_active': True}, {'stop_hook_active': 0},
                          {'stop_hook_active': None}, {'permission_mode': 'plan'},
                          {'permission_mode': 'unknown'}, {'turn_id': None},
                          {'turn_id': 'not-a-turn'}, {'turn_id': DISPATCHER},
                          {'session_id': HOST}, {'session_id': WORKER}):
            with self.subTest(overrides=overrides):
                self.assertEqual(self.run_entry('hook', event={**event, **overrides}), {})
        foreign = self.project / 'foreign'
        foreign.mkdir()
        self.assertEqual(self.run_entry('hook', event={**event, 'cwd': str(foreign)}), {
            'systemMessage': 'BoosterAI Dispatcher is held pending state reconciliation.'})
        self.assertEqual(fingerprint(), opening)
        harness = directory / 'harness-state.json'
        harness.write_text(json.dumps({'format': 'boosterai-harness-v1', 'stopped': False,
                                       'tasks': {'slice': {'status': 'STOP_REQUESTED'}}}), encoding='utf-8')
        stopped = fingerprint()
        self.assertEqual(self.run_entry('hook', event=event), {})
        self.assertEqual(fingerprint(), stopped)
        harness.unlink()
        self.assertEqual(self.run_entry('hook', event=self.event(name='Interrupt', session=DISPATCHER)), {})
        stopped = fingerprint()
        self.assertEqual(self.run_entry('hook', event=event), {})
        self.assertEqual(self.pool('schedule', event=expected, native_job='first'), {'status': 'STOPPED'})
        self.assertEqual(fingerprint(), stopped)

    def test_native_stop_scopes_offer_without_fallback_or_replay(self):
        protected, approved = 'a-protected', 'b-approved'
        source = self.plan_independent_pool_jobs([WORKER], (protected, approved))
        record = self.project / '_boosterAI/dispatcher.sqlite3'
        event = self.native_stop_event()
        scope = ('--stop-offer-scope', PROJECT, HOST, TURN, approved, protected, source['revision'])
        queued = self.pool('inspect')['jobs']
        self.assertEqual([(job['job'], job['state']) for job in queued],
                         [(protected, 'QUEUED'), (approved, 'QUEUED')])

        opening = record.read_bytes()
        self.assertEqual(self.run_entry('hook', *scope, '0' * 64, event=event), {})
        self.assertEqual(record.read_bytes(), opening)

        result = self.run_entry('hook', *scope, source['sha256'], event=event)
        self.assertEqual(result.get('decision'), 'block')
        self.assertIn(f'native_job {approved} exactly once', result['reason'])

        def offer(turn, job):
            return {'event': f'codex-stop:{DISPATCHER}:{turn}', 'job': job,
                    'hook_run': None, 'readback': None}

        selected_offer = offer(TURN, approved)
        inspected = self.pool('inspect')
        self.assertEqual(inspected['native_stop_offers'], [selected_offer])
        self.assertEqual(inspected['jobs'], queued)

        saved = record.read_bytes()
        self.assertEqual(self.run_entry('hook', *scope, source['sha256'], event=event), {})
        self.assertEqual(record.read_bytes(), saved)

        next_turn = '10000000-0000-4000-8000-000000000007'
        result = self.run_entry('hook', event=self.native_stop_event(next_turn))
        self.assertEqual(result.get('decision'), 'block')
        self.assertIn(f'native_job {protected} exactly once', result['reason'])
        inspected = self.pool('inspect')
        self.assertEqual(inspected['native_stop_offers'], [selected_offer, offer(next_turn, protected)])
        self.assertEqual(inspected['jobs'], queued)
        with closing(sqlite3.connect(record.as_uri() + '?mode=ro', uri=True)) as database:
            self.assertEqual(database.execute('SELECT event, job FROM pool_events').fetchall(), [])

    def test_native_stop_reconciles_one_job_and_next_turn_can_select_another(self):
        self.plan_independent_pool_jobs([WORKER, WRONG_WORKER])
        record = self.project / '_boosterAI' / 'dispatcher.sqlite3'
        first = 'codex-stop:' + DISPATCHER + ':' + TURN
        second_turn = '10000000-0000-4000-8000-000000000007'
        second = 'codex-stop:' + DISPATCHER + ':' + second_turn
        snapshot = {'census': 'complete-synthetic-census', 'complete': True, 'blocked_files': [],
                    'workers': {WORKER: {'state': 'idle', 'eligible': ['first', 'second'],
                                         'readback': 'idle-worker-one'},
                                WRONG_WORKER: {'state': 'idle', 'eligible': ['first', 'second'],
                                               'readback': 'idle-worker-two'}}}
        opening = record.read_bytes()
        invalid = ({'event': first, 'native_job': 'second'},
                   {'event': first, 'native_job': 'first', 'fill_ready': True},
                   {'event': first.upper(), 'native_job': 'first'},
                   {'event': 'codex-stop:' + HOST + ':' + TURN, 'native_job': 'first'},
                   {'event': 'codex-stop:' + DISPATCHER + ':broken', 'native_job': 'first'},
                   {'event': 'unrelated-event', 'native_job': 'first'},
                   {'event': first})
        for request in invalid:
            with self.subTest(request=request):
                self.assertEqual(self.pool('schedule', **snapshot, **request), {'status': 'RECONCILE'})
                self.assertEqual(record.read_bytes(), opening)
        self.assertEqual(self.run_entry('hook', event=self.native_stop_event())['decision'], 'block')
        self.assertEqual(self.record_native_stop_origin()['status'], 'ORIGIN_RECORDED')
        opening = record.read_bytes()
        origin = 'fixture-readback-' + TURN
        incomplete = {**snapshot, 'complete': False}
        self.assertEqual(self.pool('schedule', event=first, native_job='first', native_origin=origin, **incomplete),
                         {'status': 'RECONCILE'})
        ineligible = deepcopy(snapshot)
        for observation in ineligible['workers'].values():
            observation['eligible'] = ['second']
        self.assertEqual(self.pool('schedule', event=first, native_job='first', native_origin=origin,
                                   **ineligible), {'status': 'WAIT'})
        self.assertEqual(record.read_bytes(), opening)

        one = self.pool('schedule', event=first, native_job='first', native_origin=origin, **snapshot)
        self.assertEqual((one['status'], one['worker'], one['job']), ('SEND_ONCE', WORKER, 'first'))
        after_first = record.read_bytes()
        self.assertEqual(self.run_entry('hook', event=self.native_stop_event()), {})
        self.assertEqual(self.pool('schedule', event=first, native_job='second', **snapshot),
                         {'status': 'RECONCILE', 'job': 'first'})
        self.assertEqual(record.read_bytes(), after_first)
        snapshot['workers'][WORKER] = {'state': 'active', 'eligible': ['second'], 'turn': HOST}
        next_hook = self.run_entry('hook', event=self.native_stop_event(second_turn))
        self.assertIn('event ' + second + ' and native_job second exactly once', next_hook['reason'])
        self.assertEqual(self.record_native_stop_origin(second_turn, 'second')['status'], 'ORIGIN_RECORDED')
        two = self.pool('schedule', event=second, native_job='second',
                        native_origin='fixture-readback-' + second_turn, **snapshot)
        self.assertEqual((two['status'], two['worker'], two['job']), ('SEND_ONCE', WRONG_WORKER, 'second'))
        self.assertNotEqual(one['reservation'], two['reservation'])
        self.assertEqual(self.run_entry('hook', event=self.native_stop_event(second_turn)), {})
        with closing(sqlite3.connect(record)) as database:
            self.assertEqual(database.execute('SELECT event, job FROM pool_events ORDER BY rowid').fetchall(),
                             [(first, 'first'), (second, 'second')])
            self.assertEqual(database.execute('SELECT receipt, turn, first_action FROM pool_jobs').fetchall(),
                             [(None, None, None), (None, None, None)])

    def test_native_stop_holds_blocked_dependencies_and_all_claimed_workers(self):
        self.plan_pool_jobs([WORKER, WRONG_WORKER], [
            ('first', []), ('blocked', ['first'])], 'stop-dependencies')
        record = self.project / '_boosterAI' / 'dispatcher.sqlite3'
        snapshot = {'census': 'complete-synthetic-census', 'complete': True, 'blocked_files': [],
                    'workers': {WORKER: {'state': 'idle', 'eligible': ['first'], 'readback': 'idle-one'},
                                WRONG_WORKER: {'state': 'idle', 'eligible': [], 'readback': 'idle-two'}}}
        self.assertEqual(self.pool('schedule', event='existing-reservation', **snapshot)['status'], 'SEND_ONCE')
        opening = record.read_bytes()
        self.assertEqual(self.run_entry('hook', event=self.native_stop_event()), {})
        self.assertEqual(record.read_bytes(), opening)

        self.plan_pool_jobs([WORKER, WRONG_WORKER], [
            ('first', []), ('blocked', ['first']), ('independent', []), ('last', [])], 'stop-dependencies')
        snapshot['workers'][WORKER] = {'state': 'active', 'eligible': [], 'turn': HOST}
        snapshot['workers'][WRONG_WORKER]['eligible'] = ['independent']
        self.assertEqual(self.pool('schedule', event='second-reservation', **snapshot)['status'], 'SEND_ONCE')
        opening = record.read_bytes()
        self.assertEqual(self.run_entry('hook', event=self.native_stop_event()), {})
        self.assertEqual(record.read_bytes(), opening)

    def test_pool_fills_idle_workers_once_per_original_event(self):
        self.plan_pool_jobs([WORKER, WRONG_WORKER], [
            ('a-ready', []), ('b-ready', []), ('c-dependent', ['a-ready', 'b-ready'])], 'fill-ready')
        record = self.project / '_boosterAI' / 'dispatcher.sqlite3'
        self.assertEqual(self.pool('schedule', event='bad-batch-flag', fill_ready=1),
                         {'status': 'RECONCILE'})
        snapshot = {'census': 'complete-desktop-census', 'complete': True, 'blocked_files': [],
                    'workers': {
                        WORKER: {'state': 'idle', 'eligible': ['a-ready', 'b-ready', 'c-dependent'],
                                 'readback': 'idle-one'},
                        WRONG_WORKER: {'state': 'idle', 'eligible': ['a-ready', 'b-ready', 'c-dependent'],
                                       'readback': 'idle-two'}}}
        with ThreadPoolExecutor(max_workers=2) as clients:
            replies = list(clients.map(lambda _: self.pool('schedule', event='original-event',
                                                         fill_ready=True, **snapshot), range(2)))
        batch, = [reply for reply in replies if reply['status'] == 'BATCH']
        self.assertEqual([(item['job'], item['worker'], item['status']) for item in batch['orders']],
                         [('a-ready', WORKER, 'SEND_ONCE'), ('b-ready', WRONG_WORKER, 'SEND_ONCE')])
        held = {'status': 'RECONCILE', 'jobs': ['a-ready', 'b-ready']}
        # A busy contender may return before reading the stored batch.
        loser, = [reply for reply in replies if reply['status'] != 'BATCH']
        self.assertIn(loser, ({'status': 'RECONCILE'}, held))
        original = record.read_bytes()
        self.run_entry('hook', event=self.event(source='resume', session=DISPATCHER))
        self.assertEqual(self.pool('schedule', event='original-event', **snapshot), held)
        self.assertEqual(record.read_bytes(), original)
        self.assertEqual([item['state'] for item in self.pool('inspect')['jobs']],
                         ['SEND', 'SEND', 'QUEUED'])
        with closing(sqlite3.connect(record)) as database:
            self.assertEqual(database.execute('PRAGMA user_version').fetchone(), (12,))
            self.assertEqual(database.execute('SELECT event, job FROM pool_events ORDER BY rowid').fetchall(),
                             [('original-event', 'a-ready'), ('original-event', 'b-ready')])

    def test_pool_fill_ready_allows_one_capacity_after_idle_assignment(self):
        self.plan_independent_pool_jobs([WORKER, WRONG_WORKER], ('a-idle', 'b-grow', 'c-wait'))
        snapshot = {'census': 'mixed-desktop-census', 'complete': True, 'blocked_files': [],
                    'workers': {
                        WORKER: {'state': 'idle', 'eligible': ['a-idle'], 'readback': 'idle-one'},
                        WRONG_WORKER: {'state': 'active', 'eligible': ['b-grow', 'c-wait'], 'turn': TURN}}}
        response = self.pool('schedule', event='mixed-event', fill_ready=True, **snapshot)
        self.assertEqual(response['status'], 'BATCH')
        self.assertEqual([(item['job'], item['status']) for item in response['orders']],
                         [('a-idle', 'SEND_ONCE'), ('b-grow', 'CAPACITY')])
        self.assertEqual([item['state'] for item in self.pool('inspect')['jobs']],
                         ['SEND', 'CAPACITY', 'QUEUED'])
        record = self.project / '_boosterAI' / 'dispatcher.sqlite3'
        original = record.read_bytes()
        self.assertEqual(self.pool('schedule', event='mixed-event', fill_ready=True, **snapshot),
                         {'status': 'RECONCILE', 'jobs': ['a-idle', 'b-grow']})
        self.assertEqual(record.read_bytes(), original)

    def plan_schema_eight_pool(self, workers, jobs):
        self.assertEqual(self.run_entry('bind', '--thread', DISPATCHER)['status'], 'BOUND')
        self.assertEqual(self.reserve(job='fixture-legacy-order')['status'], 'RESERVED')
        source = self.plan_pool_jobs(
            workers, [(job, []) for job in jobs], 'schema-eight-selected',
            legacy_readback='fixture-legacy-readback',
            legacy_orders=[{'job': 'fixture-legacy-order', 'sender': HOST, 'turn': TURN}])
        record = self.project / '_boosterAI/dispatcher.sqlite3'
        with closing(sqlite3.connect(record.as_uri() + '?mode=ro', uri=True)) as database:
            self.assertEqual(database.execute('PRAGMA user_version').fetchone(), (8,))
        return record, source

    def test_pool_schedule_selected_reserves_one_job_per_event_without_migration(self):
        third = '10000000-0000-4000-8000-000000000007'
        pairs = [('b-read', WORKER), ('c-inspect', WRONG_WORKER), ('d-observe', third)]
        jobs = [job for job, _ in pairs]
        record, source = self.plan_schema_eight_pool(
            [worker for _, worker in pairs], ['a-unselected', *jobs])
        workers = {worker: {'state': 'idle', 'eligible': [job], 'readback': f'idle-{job}'}
                   for job, worker in pairs}
        request = {'event': 'selected-b-read', 'census': 'fixture-census', 'complete': True,
                   'blocked_files': [], 'fill_ready': True, 'jobs': [jobs[0]], 'workers': workers}
        before = self.pool('inspect')['jobs'][0]
        opening = record.read_bytes()
        self.assertEqual(self.pool('schedule-selected', **dict(request, jobs=jobs)),
                         {'status': 'RECONCILE'})
        self.assertEqual(record.read_bytes(), opening)
        for invalid in ([], ['unregistered']):
            with self.subTest(jobs=invalid):
                self.assertEqual(self.pool('schedule-selected', **dict(request, jobs=invalid)),
                                 {'status': 'RECONCILE'})
                self.assertEqual(record.read_bytes(), opening)
        unmatched = {worker: dict(entry, eligible=[]) for worker, entry in workers.items()}
        self.assertEqual(self.pool('schedule-selected', **dict(request, workers=unmatched)),
                         {'status': 'WAIT'})
        self.assertEqual(self.pool('schedule-selected', HOST, **request), {'status': 'RECONCILE'})
        harness = record.with_name('harness-state.json')
        harness.write_text(json.dumps({'format': 'boosterai-harness-v1', 'stopped': True, 'tasks': {}}),
                           encoding='utf-8')
        try:
            self.assertEqual(self.pool('schedule-selected', **request), {'status': 'STOPPED'})
        finally:
            harness.unlink()
        self.assertEqual(record.read_bytes(), opening)

        for job, worker in pairs:
            with self.subTest(job=job):
                request = dict(request, event=f'selected-{job}', jobs=[job])
                answer = self.pool('schedule-selected', **request)
                self.assertEqual(answer['status'], 'BATCH')
                self.assertEqual([(order['job'], order['worker'], order['status'], order['source'])
                                  for order in answer['orders']], [(job, worker, 'SEND_ONCE', source)])
                saved = record.read_bytes()
                self.assertEqual(self.pool('schedule-selected', **request),
                                 {'status': 'RECONCILE', 'jobs': [job]})
                self.assertEqual(record.read_bytes(), saved)
                with closing(sqlite3.connect(record.as_uri() + '?mode=ro', uri=True)) as database:
                    self.assertEqual(database.execute('PRAGMA user_version').fetchone(), (8,))
        actual = self.pool('inspect')['jobs']
        self.assertEqual(actual[0], before)
        self.assertEqual([job['state'] for job in actual], ['QUEUED', 'SEND', 'SEND', 'SEND'])
        with closing(sqlite3.connect(record.as_uri() + '?mode=ro', uri=True)) as database:
            self.assertEqual(database.execute('SELECT event, job FROM pool_events ORDER BY rowid').fetchall(),
                             [(f'selected-{job}', job) for job in jobs])

    def test_pool_schedule_selected_rolls_back_terminal_trigger_migration(self):
        record, _ = self.plan_schema_eight_pool([WORKER], ('a-closed', 'b-next'))
        worker = {'state': 'idle', 'eligible': ['a-closed'], 'readback': 'idle-first'}
        census = {'census': 'fixture-census', 'complete': True, 'blocked_files': [],
                  'workers': {WORKER: worker}}
        first = self.pool('schedule', event='history-order', **census)
        self.assertEqual((first['status'], first['job']), ('SEND_ONCE', 'a-closed'))
        terminal = 'fixture-terminal-proof'
        self.assertEqual(self.pool('close-unstarted', HOST, job=first['job'],
                                   reservation=first['reservation'], marker=first['marker'],
                                   worker=WORKER, disposition='rejected-before-dispatch',
                                   attempt='fixture-attempt', readback=terminal)['status'], 'NO_EFFECT')
        before = self.pool('inspect')
        opening = record.read_bytes()
        worker['eligible'] = ['b-next']
        self.assertEqual(self.pool('schedule-selected', event=terminal, jobs=['b-next'],
                                   fill_ready=True, **census), {'status': 'RECONCILE'})
        self.assertEqual(record.read_bytes(), opening)
        self.assertEqual(self.pool('inspect'), before)

    def test_pool_schedule_selected_rolls_back_historical_protection_on_wait_and_replay(self):
        record, _ = self.plan_schema_eight_pool([WORKER], ('a-history', 'b-next'))
        worker = {'state': 'idle', 'eligible': ['a-history'], 'readback': 'idle-history'}
        census = {'census': 'fixture-census', 'complete': True, 'blocked_files': [],
                  'workers': {WORKER: worker}}
        event = 'history-order'
        first = self.pool('schedule', event=event, **census)
        self.assertEqual((first['status'], first['job']), ('SEND_ONCE', 'a-history'))
        order = {'job': first['job'], 'reservation': first['reservation'], 'worker': WORKER,
                 'turn': '10000000-0000-4000-8000-000000000007'}
        self.assertEqual(self.pool('observe', **order, outcome='started', marker=first['marker'],
                                   readback='history-start', receipt='history-receipt',
                                   first_action='history-action', started_at='2026-11-25T00:00:00Z')['status'],
                         'STARTED')
        self.assertEqual(self.pool('report', **order, evidence='original-history-report',
                                   outcome='PASS', subagents=[])['status'], 'REPORTED')
        # Model the order/report alias written by an older Dispatcher.
        with closing(sqlite3.connect(record)) as database, database:
            raw, = database.execute("SELECT report FROM pool_jobs WHERE job = 'a-history'").fetchone()
            report = dict(json.loads(raw), evidence=event)
            database.execute("UPDATE pool_jobs SET report = ? WHERE job = 'a-history'",
                             (json.dumps(report),))
            self.assertEqual(database.execute('PRAGMA user_version').fetchone(), (8,))
        before = self.pool('inspect')
        self.assertEqual(before['held_result_order_aliases'], ['a-history'])
        self.assertFalse(before['historical_result_order_protected'])
        opening = record.read_bytes()
        census['workers'][WORKER] = {'state': 'idle', 'eligible': [], 'readback': 'idle-unmatched',
                                     'last_pool_turn': order['turn']}
        for original_event in ('unmatched-selected', event):
            self.assertEqual(self.pool('schedule-selected', event=original_event, jobs=['b-next'],
                                       fill_ready=True, **census), {'status': 'RECONCILE'})
            self.assertEqual(record.read_bytes(), opening)
        self.assertEqual(self.pool('inspect'), before)

    def test_pool_orders_keep_original_source_after_plan_extension(self):
        first_source = self.plan_independent_pool_jobs([WORKER], ('first',), revision='original')
        second_source = self.plan_independent_pool_jobs([WORKER], revision='extended')
        self.assertNotEqual(first_source['sha256'], second_source['sha256'])

        worker = {'state': 'idle', 'eligible': ['first', 'second'], 'readback': 'initial-idle'}
        snapshot = {'census': 'desktop-roster', 'complete': True, 'blocked_files': [],
                    'workers': {WORKER: worker}}
        first = self.pool('schedule', event='dispatch-first', **snapshot)
        self.assertEqual((first['status'], first['job'], first.get('source')),
                         ('SEND_ONCE', 'first', first_source))
        self.assertEqual(self.pool('observe', job=first['job'], reservation=first['reservation'],
                                   outcome='started', worker=WORKER, marker=first['marker'],
                                   readback='first-start', receipt='fco_first', turn=TURN,
                                   first_action='exec-first', started_at='2026-11-25T00:00:00Z')['status'],
                         'STARTED')
        worker.update(state='active', turn=TURN, last_pool_turn=TURN)
        second = self.pool('schedule', event='dispatch-second', **snapshot)
        self.assertEqual((second['status'], second['job'], second.get('source')),
                         ('CAPACITY', 'second', second_source))
        claim = self.pool('claim-create', HOST, job=second['job'], reservation=second['reservation'],
                          create_available=True, **snapshot)
        self.assertEqual((claim['status'], claim.get('source'), claim['marker']),
                         ('CREATE_ONCE', second_source, second['marker']))
        self.assertEqual([job.get('source') for job in self.pool('inspect')['jobs']],
                         [first_source, second_source])

    def test_pool_preserves_a_legacy_order_across_activation(self):
        self.assertEqual(self.run_entry('bind', '--thread', DISPATCHER)['status'], 'BOUND')
        legacy = self.reserve(target=WRONG_WORKER)
        self.assertEqual(legacy['status'], 'RESERVED')
        record = self.project / '_boosterAI' / 'dispatcher.sqlite3'
        with closing(sqlite3.connect(record)) as database, database:
            database.execute('DROP TABLE IF EXISTS pool_legacy_orders')
            old_order = database.execute('SELECT report, recipient, evidence FROM orders').fetchone()
        slices = [{'id': name, 'owner': 'pool', 'contract': 'Inspect an owned fixture',
                   'inputs': [], 'outputs': ['Evidence'], 'read_files': [], 'file_owners': {},
                   'depends_on': [], 'acceptance': 'Fixture is verified',
                   'real_test': {'target': 'fixture', 'action': 'Inspect', 'expected': 'PASS'}}
                  for name in ('DSP-check', 'ready')]
        source = {'revision': 'legacy-activation', 'nodes': [
            {'id': 'slice', 'depends_on': [], 'slices': slices}]}
        proof = {'job': 'DSP-check', 'sender': HOST, 'turn': TURN}
        request = {'source': source, 'workers': [WORKER], 'legacy_readback': 'legacy-host-readback'}
        previous = record.read_bytes()
        self.assertEqual(self.reserve(evidence='b' * 64, sender=WORKER, turn=PROJECT),
                         {'status': 'RECONCILE'})
        self.assertEqual(self.reserve(evidence='c' * 64), {**legacy, 'status': 'RECONCILE'})
        self.assertEqual(self.pool('inspect'), {'status': 'UNPLANNED',
                                               'legacy_orders_unresolved': [legacy['report']]})
        self.assertEqual(self.pool('inspect', HOST), {'status': 'UNPLANNED'})
        self.assertEqual(self.pool('plan', HOST, **request), {'status': 'RECONCILE'})
        self.assertEqual(self.pool('plan', HOST, **request, legacy_orders=[{**proof, 'turn': PROJECT}]),
                         {'status': 'RECONCILE'})
        self.assertEqual(record.read_bytes(), previous)
        self.assertEqual(self.pool('plan', HOST, **request, legacy_orders=[proof])['status'], 'PLANNED')
        census = {'census': 'desktop-roster', 'complete': True, 'blocked_files': [], 'workers': {
            WORKER: {'state': 'idle', 'eligible': ['DSP-check', 'ready'], 'readback': 'worker-idle'}}}
        order = self.pool('schedule', event='after-activation', **census)
        self.assertEqual((order['status'], order['job'], order['worker']), ('SEND_ONCE', 'ready', WORKER))
        state = self.pool('inspect')
        self.assertEqual(state['legacy_job_conflicts'], ['DSP-check'])
        earlier = next(job for job in state['jobs'] if job['job'] == 'DSP-check')
        self.assertEqual((earlier['state'], earlier['token']), ('QUEUED', None))
        original = record.read_bytes()
        self.assertEqual(self.pool('schedule', event='after-activation', **census),
                         {'status': 'RECONCILE', 'job': 'ready'})
        self.assertEqual(record.read_bytes(), original)
        with closing(sqlite3.connect(record)) as database:
            self.assertEqual(database.execute('SELECT report, recipient, evidence FROM orders').fetchone(),
                             old_order)
            self.assertEqual(database.execute('SELECT report, job, readback FROM pool_legacy_orders').fetchone(),
                             (old_order[0], 'DSP-check', 'legacy-host-readback'))
            self.assertEqual(database.execute('PRAGMA user_version').fetchone(), (8,))

    def test_pool_holds_unmapped_legacy_receipts_until_owner_reconciles(self):
        self.plan_independent_pool_jobs([WORKER], ('first',))
        census = {'census': 'desktop-roster', 'complete': True, 'blocked_files': [], 'workers': {
            WORKER: {'state': 'active', 'turn': TURN, 'eligible': ['first']}}}
        order = self.pool('schedule', event='before-legacy-receipt', **census)
        self.assertEqual((order['status'], order['job']), ('CAPACITY', 'first'))
        legacy = self.reserve(target=WRONG_WORKER)
        self.assertEqual(legacy['status'], 'RESERVED')
        record = self.project / '_boosterAI' / 'dispatcher.sqlite3'
        with closing(sqlite3.connect(record)) as database, database:
            self.assertEqual(database.execute('PRAGMA user_version').fetchone(), (8,))
            self.assertEqual(database.execute('SELECT report, job, readback FROM pool_legacy_orders').fetchone(),
                             (legacy['report'], 'DSP-check', None))
            database.execute('DROP TABLE pool_legacy_orders')
            database.execute('PRAGMA user_version = 2')
        snapshot = record.read_bytes()
        old = self.pool('inspect')
        self.assertEqual(old['legacy_orders_unresolved'], [legacy['report']])
        claim = {'job': order['job'], 'reservation': order['reservation'], 'create_available': True, **census}
        self.assertEqual(self.pool('claim-create', HOST, **claim), {'status': 'RECONCILE'})
        self.assertEqual(self.pool('schedule', event='after-unmapped-receipt', **census),
                         {'status': 'RECONCILE'})
        self.assertEqual(record.read_bytes(), snapshot)

        self.plan_pool_jobs([WORKER], [('first', [])], 'legacy-reconciliation',
                            legacy_readback='verified-legacy-job', legacy_orders=[
                                {'job': 'DSP-check', 'sender': HOST, 'turn': TURN}])
        restored = self.pool('inspect')
        self.assertNotIn('legacy_orders_unresolved', restored)
        self.assertEqual(restored['jobs'], old['jobs'])
        claimed = self.pool('claim-create', HOST, **claim)
        self.assertEqual((claimed['status'], claimed['marker']), ('CREATE_ONCE', order['marker']))
        released = record.read_bytes()
        self.assertEqual(self.pool('claim-create', HOST, **claim), {'status': 'RECONCILE', 'job': 'first'})
        self.assertEqual(record.read_bytes(), released)

    def test_pool_legacy_job_source_is_not_inferred_from_a_later_plan(self):
        self.plan_independent_pool_jobs([WORKER], ('first',))
        record = self.project / '_boosterAI' / 'dispatcher.sqlite3'
        with closing(sqlite3.connect(record)) as old:
            old.execute('DROP TABLE IF EXISTS pool_job_sources')

        no_source = self.pool('inspect')['jobs'][0]
        self.assertNotIn('source', no_source)
        second_source = self.plan_independent_pool_jobs([WORKER], revision='after-upgrade')
        first, second = self.pool('inspect')['jobs']
        self.assertNotIn('source', first)
        self.assertEqual(second.get('source'), second_source)
        worker = {'state': 'idle', 'eligible': ['first'], 'readback': 'same-idle'}
        order = self.pool('schedule', event='legacy-dispatch', census='desktop-roster',
                          complete=True, blocked_files=[], workers={WORKER: worker})
        self.assertEqual((order['status'], order['job']), ('SEND_ONCE', 'first'))
        self.assertNotIn('source', order)

    def test_pool_closes_proven_unstarted_creation_and_keeps_original_event(self):
        self.plan_independent_pool_jobs([])
        snapshot = {'census': 'desktop-roster', 'complete': True, 'blocked_files': [], 'workers': {}}
        first = self.pool('schedule', event='initial-event', **snapshot)
        token = {'job': first['job'], 'reservation': first['reservation']}
        self.assertEqual(self.pool('claim-create', HOST, **token, **snapshot,
                                   create_available=True)['status'], 'CREATE_ONCE')
        self.assertEqual(self.pool('observe', **token, outcome='error',
                                   readback='ambiguous-transport-error')['status'], 'RECONCILE')
        self.assertEqual(self.pool('observe', **token, outcome='error',
                                   readback='repeated-ambiguous-readback')['status'], 'RECONCILE')
        self.assertEqual(self.pool('schedule', event='later-event', **snapshot)['status'], 'RECONCILE')

        proof = {**token, 'attempt': 'actual-create-attempt', 'marker': first['marker'],
                 'disposition': 'rejected-before-dispatch', 'readback': 'authoritative-no-start'}
        self.assertEqual(self.pool('close-unstarted', **proof)['status'], 'RECONCILE')
        self.assertEqual(self.pool('close-unstarted', HOST, **{**proof, 'marker': 'unrelated'})['status'],
                         'RECONCILE')
        self.assertEqual(self.pool('close-unstarted', HOST, **{**proof, 'disposition': 'not-listed'})['status'],
                         'RECONCILE')
        self.assertEqual(self.pool('close-unstarted', HOST,
                                   **{**proof, 'readback': 'ambiguous-transport-error'})['status'], 'RECONCILE')
        self.assertEqual(self.pool('close-unstarted', HOST,
                                   **{**proof, 'readback': 'repeated-ambiguous-readback'})['status'], 'RECONCILE')
        record = self.project / '_boosterAI' / 'dispatcher.sqlite3'
        reserved = record.read_bytes()
        self.assertEqual(self.pool('close-unstarted', HOST, **{**proof, 'readback': 'initial-event'}),
                         {'status': 'RECONCILE'})
        self.assertEqual(record.read_bytes(), reserved)
        self.assertEqual(self.pool('close-unstarted', HOST, **proof)['status'], 'NO_EFFECT')
        self.assertEqual(self.pool('close-unstarted', HOST, **proof)['status'], 'RECONCILE')
        self.assertEqual(self.pool('schedule', event='initial-event', **snapshot)['status'], 'RECONCILE')
        self.assertEqual(self.pool('claim-create', HOST, **token, **snapshot,
                                   create_available=True)['status'], 'RECONCILE')
        second = self.pool('schedule', event='later-event', **snapshot)
        self.assertEqual((second['status'], second['job']), ('CAPACITY', 'second'))
        original = self.pool('inspect')['jobs'][0]
        self.assertEqual((original['state'], original['turn'], original['token']),
                         ('NO_EFFECT', None, first['reservation']))
        self.assertEqual(json.loads(original['observation'])['no_effect']['attempt'], proof['attempt'])

        second_token = {'job': second['job'], 'reservation': second['reservation']}
        self.assertEqual(self.pool('claim-create', HOST, **second_token, **snapshot,
                                   create_available=True)['status'], 'CREATE_ONCE')
        before = self.pool('inspect')
        second_proof = {**proof, **second_token, 'marker': second['marker'],
                        'readback': 'second-authoritative-no-start'}
        self.assertEqual(self.pool('close-unstarted', HOST, **second_proof)['status'], 'RECONCILE')
        self.assertEqual(self.pool('inspect'), before)
        second_proof['attempt'] = 'distinct-create-attempt'
        record = self.project / '_boosterAI' / 'dispatcher.sqlite3'
        reserved = record.read_bytes()
        for readback in (proof['readback'], 'repeated-ambiguous-readback'):
            with self.subTest(readback=readback):
                self.assertEqual(self.pool('close-unstarted', HOST, **{**second_proof, 'readback': readback}),
                                 {'status': 'RECONCILE'})
                self.assertEqual(self.pool('inspect'), before)
                self.assertEqual(record.read_bytes(), reserved)
        self.assertEqual(self.pool('close-unstarted', HOST, **second_proof)['status'], 'NO_EFFECT')
        self.assertEqual(self.pool('close-unstarted', HOST, **second_proof)['status'], 'RECONCILE')

    def test_pool_keeps_own_scheduling_events_out_of_no_start_proof(self):
        self.plan_pool_jobs([WORKER], [('first', []), ('second', [])], 'own-scheduling-events')
        census = {'census': 'desktop-roster', 'complete': True, 'blocked_files': [],
                  'workers': {WORKER: {'state': 'idle', 'eligible': [], 'readback': 'idle-worker'}}}
        order = self.pool('schedule', event='capacity-event', **census)
        self.assertEqual((order['status'], order['job']), ('CAPACITY', 'first'))
        census['workers'][WORKER]['eligible'] = ['first']
        send = self.pool('schedule', event='send-event', **census)
        self.assertEqual((send['status'], send['reservation']), ('SEND_ONCE', order['reservation']))
        token = {'job': 'first', 'reservation': send['reservation']}
        proof = {**token, 'marker': send['marker'], 'worker': WORKER,
                 'attempt': 'original-send-attempt', 'disposition': 'rejected-before-dispatch'}
        record = self.project / '_boosterAI' / 'dispatcher.sqlite3'
        reserved = record.read_bytes()
        for event in ('capacity-event', 'send-event'):
            with self.subTest(event=event):
                self.assertEqual(self.pool('close-unstarted', HOST, **proof, readback=event),
                                 {'status': 'RECONCILE'})
                self.assertEqual(record.read_bytes(), reserved)
        self.assertEqual(self.pool('close-unstarted', HOST, **proof, readback='distinct-no-start'),
                         {'status': 'NO_EFFECT', 'job': 'first'})
        # The original result can still trigger scheduling for a different job.
        census['workers'][WORKER]['eligible'] = ['second']
        following = self.pool('schedule', event='distinct-no-start', **census)
        self.assertEqual((following['status'], following['job']), ('SEND_ONCE', 'second'))
        status = self.pool('inspect')
        self.assertNotIn('held_no_start_readbacks', status)
        self.assertEqual(status['jobs'][0]['state'], 'NO_EFFECT')

    def test_pool_no_start_attempt_requires_job_provenance(self):
        self.plan_pool_jobs([WORKER], [('first', []), ('second', [])], 'attempt-provenance')
        census = {'census': 'desktop-roster', 'complete': True, 'blocked_files': [],
                  'workers': {WORKER: {'state': 'idle', 'eligible': [], 'readback': 'idle-worker'}}}
        first = self.pool('schedule', event='first-event', **census)
        first_token = {'job': 'first', 'reservation': first['reservation']}
        self.assertEqual(self.pool('claim-create', HOST, **first_token, **census,
                                   create_available=True)['status'], 'CREATE_ONCE')
        self.assertEqual(self.pool('observe', **first_token, outcome='error',
                                   readback='first-transport')['status'], 'RECONCILE')
        first_proof = {**first_token, 'marker': first['marker'], 'disposition': 'rejected-before-dispatch',
                       'readback': 'first-definitive'}
        record = self.project / '_boosterAI' / 'dispatcher.sqlite3'
        before = record.read_bytes()
        self.assertEqual(self.pool('close-unstarted', HOST, **first_proof, attempt='first-event'),
                         {'status': 'RECONCILE'})
        self.assertEqual(record.read_bytes(), before)
        self.assertEqual(self.pool('close-unstarted', HOST, **first_proof, attempt='first-host-attempt'),
                         {'status': 'NO_EFFECT', 'job': 'first'})

        census['workers'][WORKER]['eligible'] = ['second']
        second = self.pool('schedule', event='second-event', **census)
        self.assertEqual(second['status'], 'SEND_ONCE')
        token = {'job': 'second', 'reservation': second['reservation']}
        before = record.read_bytes()
        self.assertEqual(self.pool('observe', **token, outcome='error', readback='first-host-attempt'),
                         {'status': 'RECONCILE'})
        self.assertEqual(record.read_bytes(), before)
        self.assertEqual(self.pool('observe', **token, outcome='queued', worker=WORKER,
                                   queue_item='second-queue', readback='second-readback')['status'],
                         'RECONCILE')
        before = record.read_bytes()
        self.assertEqual(self.pool('observe', **token, outcome='started', worker=WORKER,
                                   marker=second['marker'], receipt='first-host-attempt',
                                   queue_item='second-queue', readback='observed-start', turn=TURN,
                                   first_action='material-action', started_at='2026-11-25T00:00:00Z'),
                         {'status': 'RECONCILE'})
        self.assertEqual(record.read_bytes(), before)
        second_proof = {**token, 'marker': second['marker'], 'worker': WORKER,
                        'disposition': 'canceled-before-delivery', 'queue_item': 'second-queue',
                        'readback': 'second-definitive'}
        for attempt in ('second-event', 'first-transport', 'first-definitive', 'first-host-attempt'):
            with self.subTest(attempt=attempt):
                self.assertEqual(self.pool('close-unstarted', HOST, **second_proof, attempt=attempt),
                                 {'status': 'RECONCILE'})
                self.assertEqual(record.read_bytes(), before)
        self.assertEqual(self.pool('close-unstarted', HOST, **second_proof, attempt='second-host-attempt'),
                         {'status': 'NO_EFFECT', 'job': 'second'})
        self.assertNotIn('held_no_start_attempts', self.pool('inspect'))

        # An older helper may have stored the scheduling event as the attempt.
        with closing(sqlite3.connect(record)) as database, database:
            saved, = database.execute("SELECT observation FROM pool_jobs WHERE job = 'first'").fetchone()
            observation = json.loads(saved)
            observation['no_effect']['attempt'] = 'first-event'
            database.execute("UPDATE pool_jobs SET observation = ? WHERE job = 'first'",
                             (json.dumps(observation),))
        historical = record.read_bytes()
        status = self.pool('inspect')
        self.assertEqual(status['held_no_start_attempts'], ['first'])
        self.assertFalse(status['historical_no_start_protected'])
        self.assertEqual(record.read_bytes(), historical)

    def test_pool_keeps_foreign_scheduling_events_out_of_no_start_proof(self):
        self.plan_independent_pool_jobs([WORKER, WRONG_WORKER], ('a-other', 'b-pending', 'c-follow'))
        census = {'census': 'owned-desktop-census', 'complete': True, 'blocked_files': [],
                  'workers': {
                      WORKER: {'state': 'idle', 'eligible': ['a-other'], 'readback': 'idle-one'},
                      WRONG_WORKER: {'state': 'idle', 'eligible': ['b-pending'], 'readback': 'idle-two'}}}
        first = self.pool('schedule', event='other-event', **census)
        pending = self.pool('schedule', event='pending-event', **census)
        self.assertEqual((first['job'], pending['job']), ('a-other', 'b-pending'))
        proof = {'job': pending['job'], 'reservation': pending['reservation'],
                 'marker': pending['marker'], 'worker': WRONG_WORKER,
                 'disposition': 'rejected-before-dispatch', 'attempt': 'host-attempt',
                 'readback': 'terminal-readback'}
        record = self.project / '_boosterAI' / 'dispatcher.sqlite3'
        before = record.read_bytes()
        for role in ('attempt', 'readback'):
            with self.subTest(role=role):
                self.assertEqual(self.pool('close-unstarted', HOST, **{**proof, role: 'other-event'}),
                                 {'status': 'RECONCILE'})
                self.assertEqual(record.read_bytes(), before)
        self.assertEqual(self.pool('close-unstarted', HOST, **proof),
                         {'status': 'NO_EFFECT', 'job': 'b-pending'})
        before = record.read_bytes()
        census['workers'][WRONG_WORKER]['eligible'] = ['c-follow']
        self.assertEqual(self.pool('schedule', event='host-attempt', **census), {'status': 'RECONCILE'})
        self.assertEqual(record.read_bytes(), before)
        self.assertEqual(self.pool('schedule', event='terminal-readback', **census)['job'], 'c-follow')
        state = self.pool('inspect')
        self.assertNotIn('held_no_start_readbacks', state)
        self.assertNotIn('held_no_start_attempts', state)
        self.assertEqual(state['terminal_triggers'], [
            {'event': 'terminal-readback', 'source_job': 'b-pending', 'readback': None}])
        before = record.read_bytes()
        self.assertEqual(self.pool('schedule', event='terminal-readback', **census),
                         {'status': 'RECONCILE', 'job': 'c-follow'})
        self.assertEqual(record.read_bytes(), before)
        with closing(sqlite3.connect(record)) as database:
            self.assertEqual(database.execute('PRAGMA user_version').fetchone(), (14,))

    def test_pool_requires_original_chronology_for_a_legacy_terminal_trigger(self):
        self.assertEqual(self.run_entry('bind', '--thread', DISPATCHER)['status'], 'BOUND')
        self.assertEqual(self.reserve(target=WRONG_WORKER)['status'], 'RESERVED')
        record = self.project / '_boosterAI' / 'dispatcher.sqlite3'
        with closing(sqlite3.connect(record)) as database, database:
            database.execute('DROP TABLE pool_legacy_orders')
        source = self.plan_pool_jobs([WORKER], [
            ('first', []), ('dependent', ['first']), ('unrelated', [])], 'legacy-trigger',
            legacy_readback='legacy-order-readback',
            legacy_orders=[{'job': 'DSP-check', 'sender': HOST, 'turn': TURN}])
        census = {'census': 'desktop-roster', 'complete': True, 'blocked_files': [],
                  'workers': {WORKER: {'state': 'idle', 'eligible': ['first'], 'readback': 'idle-worker'}}}
        terminal = 'e' * 64
        first = self.pool('schedule', event='first-order', **census)
        reservation = {'job': 'first', 'reservation': first['reservation']}
        self.assertEqual(self.pool('close-unstarted', HOST, **reservation, marker=first['marker'],
                                   worker=WORKER, disposition='rejected-before-dispatch',
                                   attempt='original-attempt', readback=terminal)['status'], 'NO_EFFECT')
        self.assertEqual(self.pool(
            'accept-no-effect', HOST, **reservation, source=source, no_start_readback=terminal,
            completion_author='author', completion_evidence='completion', auditor='independent-auditor',
            audit_evidence='first-audit', integrated_revision='first-revision')['status'], 'ACCEPTED')
        census['workers'][WORKER]['eligible'] = ['unrelated']
        self.assertEqual(self.pool('schedule', event=terminal, **census)['job'], 'unrelated')
        with closing(sqlite3.connect(record)) as database, database:
            database.execute('DROP TABLE pool_terminal_triggers')
            database.execute('PRAGMA user_version = 12')
        before = record.read_bytes()
        state = self.pool('inspect')
        self.assertEqual(state['held_no_start_readbacks'], ['first'])
        self.assertEqual(state['held_acceptances'], ['first'])
        self.assertFalse(state['historical_no_start_protected'])
        self.assertEqual(record.read_bytes(), before)
        self.assertEqual(self.pool('protect-history'), {'status': 'PROTECTED'})

        chronology = 'd' * 64
        attribution = {**reservation, 'event': terminal, 'jobs': ['unrelated'],
                       'readback': chronology}
        before = record.read_bytes()
        self.assertEqual(self.pool('reconcile-trigger', **attribution), {'status': 'RECONCILE'})
        self.assertEqual(self.pool('reconcile-trigger', HOST, **{**attribution, 'jobs': ['dependent']}),
                         {'status': 'RECONCILE'})
        for borrowed in ('first-order', 'legacy-order-readback', 'a' * 64):
            with self.subTest(borrowed=borrowed):
                self.assertEqual(self.pool('reconcile-trigger', HOST, **{**attribution, 'readback': borrowed}),
                                 {'status': 'RECONCILE'})
        self.assertEqual(record.read_bytes(), before)
        self.assertEqual(self.pool('reconcile-trigger', HOST, **attribution),
                         {'status': 'ATTRIBUTED', 'job': 'first'})
        before = record.read_bytes()
        self.assertEqual(self.pool('reconcile-trigger', HOST, **attribution),
                         {'status': 'RECONCILE', 'job': 'first'})
        self.assertEqual(self.pool('schedule', event=chronology, **census), {'status': 'RECONCILE'})
        for proof in (chronology, terminal):
            with self.subTest(proof=proof):
                self.assertEqual(self.reserve(target=WRONG_WORKER, evidence=proof, job='later-legacy'),
                                 {'status': 'RECONCILE'})
        self.assertEqual(self.pool('schedule', event=terminal, **census),
                         {'status': 'RECONCILE', 'job': 'unrelated'})
        self.assertEqual(record.read_bytes(), before)
        resolved = self.pool('inspect')
        self.assertNotIn('held_acceptances', resolved)
        self.assertEqual(resolved['terminal_triggers'], [
            {'event': terminal, 'source_job': 'first', 'readback': chronology}])
        self.assertEqual(resolved['jobs'], state['jobs'])

    def test_pool_keeps_definitive_closure_out_of_new_transport_roles(self):
        source = self.plan_pool_jobs([WORKER, WRONG_WORKER], [
            ('closed', []), ('dependent', ['closed']), ('unrelated', [])], 'closure-role')
        workers = {
            WORKER: {'state': 'idle', 'eligible': ['closed', 'dependent'], 'readback': 'idle-first'},
            WRONG_WORKER: {'state': 'idle', 'eligible': ['unrelated'], 'readback': 'idle-second'}}
        census = {'census': 'desktop-roster', 'complete': True, 'blocked_files': [], 'workers': workers}
        closed = self.pool('schedule', event='close-order', **census)
        self.assertEqual((closed['job'], closed['worker']), ('closed', WORKER))
        terminal = '10000000-0000-4000-8000-00000000001a'
        token = {'job': 'closed', 'reservation': closed['reservation']}
        self.assertEqual(self.pool(
            'close-unstarted', HOST, **token, marker=closed['marker'], worker=WORKER,
            disposition='rejected-before-dispatch', attempt='original-host-attempt', readback=terminal)['status'],
            'NO_EFFECT')
        self.assertEqual(self.pool(
            'accept-no-effect', HOST, **token, source=source, no_start_readback=terminal,
            completion_author='author', completion_evidence='completed-work', auditor='separate-reviewer',
            audit_evidence='original-review', integrated_revision='reviewed-revision')['status'], 'ACCEPTED')
        workers[WORKER]['eligible'] = []
        unrelated = self.pool('schedule', event='other-order', **census)
        self.assertEqual((unrelated['job'], unrelated['worker']), ('unrelated', WRONG_WORKER))
        start = {'job': 'unrelated', 'reservation': unrelated['reservation'],
                 'marker': unrelated['marker'], 'worker': WRONG_WORKER,
                 'outcome': 'started', 'readback': 'original-start-readback', 'receipt': 'start-receipt',
                 'turn': TURN, 'first_action': 'original-first-action', 'started_at': '2026-11-25T00:00:00Z'}
        record = self.project / '_boosterAI' / 'dispatcher.sqlite3'
        before = record.read_bytes()
        for patch in (
                {'outcome': 'error', 'readback': terminal},
                {'outcome': 'queued', 'readback': terminal, 'queue_item': 'new-queue-item'},
                {'outcome': 'queued', 'queue_item': terminal},
                *({field: terminal} for field in ('receipt', 'readback', 'turn', 'first_action', 'queue_item'))):
            with self.subTest(patch=patch):
                self.assertEqual(self.pool('observe', **{**start, **patch}), {'status': 'RECONCILE'})
                self.assertEqual(record.read_bytes(), before)
        state = self.pool('inspect')
        self.assertEqual({row['job']: row['state'] for row in state['jobs']},
                         {'closed': 'ACCEPTED', 'dependent': 'QUEUED', 'unrelated': 'SEND'})
        self.assertNotIn('held_acceptances', state)
        self.assertEqual(self.pool('observe', **start)['status'], 'STARTED')
        after_start = record.read_bytes()
        self.assertEqual(self.pool('observe', **start), {'status': 'RECONCILE', 'job': 'unrelated'})
        self.assertEqual(record.read_bytes(), after_start)
        workers[WORKER]['eligible'] = ['dependent']
        result = self.pool('schedule', event=terminal, **census)
        self.assertEqual((result['status'], result['job'], result['worker']), ('SEND_ONCE', 'dependent', WORKER))
        after_schedule = record.read_bytes()
        self.assertEqual(self.pool('schedule', event=terminal, **census),
                         {'status': 'RECONCILE', 'job': 'dependent'})
        self.assertEqual(record.read_bytes(), after_schedule)

    def test_pool_protects_foreign_event_attempts_on_an_earlier_ledger(self):
        self.plan_independent_pool_jobs([WORKER, WRONG_WORKER], ('a-other', 'b-pending'))
        census = {'census': 'older-desktop-census', 'complete': True, 'blocked_files': [],
                  'workers': {
                      WORKER: {'state': 'idle', 'eligible': ['a-other'], 'readback': 'idle-one'},
                      WRONG_WORKER: {'state': 'idle', 'eligible': ['b-pending'], 'readback': 'idle-two'}}}
        self.assertEqual(self.pool('schedule', event='other-event', **census)['job'], 'a-other')
        pending = self.pool('schedule', event='pending-event', **census)
        self.assertEqual(self.pool('close-unstarted', HOST, job='b-pending', worker=WRONG_WORKER,
                                   reservation=pending['reservation'], marker=pending['marker'],
                                   disposition='rejected-before-dispatch', attempt='host-attempt',
                                   readback='terminal-readback')['status'], 'NO_EFFECT')
        record = self.project / '_boosterAI' / 'dispatcher.sqlite3'
        with closing(sqlite3.connect(record)) as database, database:
            saved, = database.execute("SELECT observation FROM pool_jobs WHERE job = 'b-pending'").fetchone()
            observation = json.loads(saved)
            observation['no_effect']['attempt'] = 'other-event'
            database.execute("UPDATE pool_jobs SET observation = ? WHERE job = 'b-pending'",
                             (json.dumps(observation),))
            self.assertEqual(database.execute('PRAGMA user_version').fetchone(), (2,))
        before = record.read_bytes()
        state = self.pool('inspect')
        self.assertEqual(state['held_no_start_attempts'], ['b-pending'])
        self.assertFalse(state['historical_no_start_protected'])
        self.assertEqual(record.read_bytes(), before)
        self.assertEqual(self.pool('protect-history', HOST), {'status': 'PROTECTED'})
        protected = self.pool('inspect')
        self.assertEqual(protected, {**state, 'historical_no_start_protected': True})
        with closing(sqlite3.connect(record)) as database:
            self.assertEqual(database.execute('PRAGMA user_version').fetchone(), (13,))
            columns = database.execute('PRAGMA table_info(pool_events)').fetchall()
            self.assertEqual([(row[1], row[-1]) for row in columns], [('event', 1), ('job', 2)])
            self.assertEqual(database.execute('SELECT event, job FROM pool_events ORDER BY rowid').fetchall(),
                             [('other-event', 'a-other'), ('pending-event', 'b-pending')])

    def test_pool_holds_legacy_shared_no_start_readbacks(self):
        source = self.plan_pool_jobs(
            [WORKER], [('first', []), ('second', []), ('dependent', ['first']), ('unrelated', [])],
            'legacy-no-start')
        census = {'census': 'desktop-roster', 'complete': True, 'blocked_files': [],
                  'workers': {WORKER: {'state': 'idle', 'eligible': [], 'readback': 'idle-worker'}}}
        completions = {}
        for job in ('first', 'second'):
            order = self.pool('schedule', event=f'{job}-order', **census)
            self.assertEqual((order['status'], order['job']), ('CAPACITY', job))
            token = {'job': job, 'reservation': order['reservation']}
            self.assertEqual(self.pool('claim-create', HOST, **token, **census,
                                       create_available=True)['status'], 'CREATE_ONCE')
            readback = f'{job}-definitive-readback'
            self.assertEqual(self.pool('close-unstarted', HOST, **token, marker=order['marker'],
                                       disposition='rejected-before-dispatch', attempt=f'{job}-attempt',
                                       readback=readback)['status'], 'NO_EFFECT')
            completions[job] = {**token, 'source': source, 'no_start_readback': readback,
                                'completion_author': f'{job}-author', 'completion_evidence': f'{job}-effect',
                                'auditor': f'{job}-auditor', 'audit_evidence': f'{job}-audit',
                                'integrated_revision': f'{job}-revision'}
        self.assertEqual(self.pool('accept-no-effect', HOST, **completions['first'])['status'], 'ACCEPTED')

        record = self.project / '_boosterAI' / 'dispatcher.sqlite3'
        clean = record.read_bytes()
        self.assertEqual(self.pool('protect-history', HOST), {'status': 'UNCHANGED'})
        self.assertEqual(record.read_bytes(), clean)
        # Reproduce the ledger an earlier helper could leave after borrowing a readback.
        with closing(sqlite3.connect(record)) as database, database:
            raw, = database.execute("SELECT observation FROM pool_jobs WHERE job = 'second'").fetchone()
            observation = json.loads(raw)
            observation['no_effect']['readback'] = completions['first']['no_start_readback']
            database.execute("UPDATE pool_jobs SET observation = ? WHERE job = 'second'",
                             (json.dumps(observation),))
        saved = record.read_bytes()
        status = self.pool('inspect')
        self.assertEqual(status['held_no_start_readbacks'], ['first', 'second'])
        self.assertEqual(status['held_acceptances'], ['first'])
        self.assertFalse(status['historical_no_start_protected'])
        self.assertEqual(self.pool('protect-history', WORKER), {'status': 'RECONCILE'})
        self.assertEqual(record.read_bytes(), saved)

        self.assertEqual(self.pool('protect-history', HOST), {'status': 'PROTECTED'})
        saved = record.read_bytes()
        self.assertEqual(self.pool('inspect'), {**status, 'historical_no_start_protected': True})
        with closing(sqlite3.connect(record)) as database:
            self.assertEqual(database.execute('PRAGMA user_version').fetchone(), (9,))
        self.assertEqual(self.pool('protect-history'), {'status': 'PROTECTED'})
        self.assertEqual(record.read_bytes(), saved)
        self.assertEqual(self.pool('accept-no-effect', HOST, **{
            **completions['second'], 'no_start_readback': completions['first']['no_start_readback']}),
            {'status': 'RECONCILE'})
        self.assertEqual(self.pool('reconcile-review', HOST, job='first',
                                   reservation=completions['first']['reservation'], source=source,
                                   previous_audit='first-audit', no_start_readback='first-definitive-readback',
                                   auditor='fresh-auditor', audit_evidence='fresh-review',
                                   integrated_revision='first-revision', readback='fresh-effect'),
                         {'status': 'RECONCILE'})
        self.assertEqual(record.read_bytes(), saved)

        census['workers'][WORKER]['eligible'] = ['dependent', 'unrelated']
        unrelated = self.pool('schedule', event='later', **census)
        self.assertEqual((unrelated['status'], unrelated['job'], unrelated['worker']),
                         ('SEND_ONCE', 'unrelated', WORKER))
        self.assertEqual(self.pool('schedule', event='later', **census),
                         {'status': 'RECONCILE', 'job': 'unrelated'})

    def test_pool_accepts_verified_work_after_a_definitive_no_start(self):
        source = self.plan_pool_jobs(
            [WORKER, WRONG_WORKER],
            [('first', []), ('dependent', ['first']), ('unrelated', [])], 'original-scope')
        main = {'state': 'idle', 'eligible': ['first', 'dependent'], 'readback': 'worker-idle'}
        other = {'state': 'held', 'eligible': ['unrelated']}
        census = {'census': 'host-census', 'complete': True, 'blocked_files': [],
                  'workers': {WORKER: main, WRONG_WORKER: other}}
        original = self.pool('schedule', event='original-order', **census)
        self.assertEqual((original['status'], original['job']), ('SEND_ONCE', 'first'))
        job = {'job': original['job'], 'reservation': original['reservation']}
        original_close = {**job, 'marker': original['marker'], 'worker': WORKER,
                          'disposition': 'rejected-before-dispatch', 'attempt': 'original-attempt',
                          'readback': 'definitive-no-start'}
        self.assertEqual(self.pool('close-unstarted', HOST, **original_close)['status'], 'NO_EFFECT')
        record = self.project / '_boosterAI' / 'dispatcher.sqlite3'
        closed = self.pool('inspect')['jobs'][0]
        saved = record.read_bytes()
        self.assertEqual(self.pool('schedule', event='before-recovery', **census)['status'], 'RECONCILE')
        self.assertEqual(record.read_bytes(), saved)
        other.update(state='idle', readback='other-idle')
        unrelated = self.pool('schedule', event='unrelated-order', **census)
        self.assertEqual((unrelated['status'], unrelated['job']), ('SEND_ONCE', 'unrelated'))
        other_job = {'job': unrelated['job'], 'reservation': unrelated['reservation']}
        self.assertEqual(self.pool('observe', **other_job, outcome='error',
                                   readback='other-error')['status'], 'RECONCILE')
        saved = record.read_bytes()
        proof = {**job, 'source': source, 'no_start_readback': original_close['readback'],
                 'completion_author': 'completion-author', 'completion_evidence': 'completion-result',
                 'auditor': 'independent-reviewer', 'audit_evidence': 'completion-review',
                 'integrated_revision': 'completed-revision'}
        self.assertEqual(self.pool('accept', HOST, **proof), {'status': 'RECONCILE'})
        for actor, changed in (
            (DISPATCHER, {}),
            (HOST, {'source': {**source, 'revision': 'later-plan'}}),
            (HOST, {'no_start_readback': 'other-error'}),
            (HOST, {'auditor': proof['completion_author']}),
            (HOST, {'completion_evidence': original_close['attempt']}),
            (HOST, {'completion_evidence': 'other-error'}),
            (HOST, {'audit_evidence': proof['completion_evidence']}),
            (HOST, {'audit_evidence': original_close['readback']}),
        ):
            self.assertEqual(self.pool('accept-no-effect', actor, **{**proof, **changed}),
                             {'status': 'RECONCILE'})
            self.assertEqual(record.read_bytes(), saved)

        self.assertEqual(self.pool('accept-no-effect', HOST, **proof),
                         {'status': 'ACCEPTED', 'job': 'first'})
        accepted = self.pool('inspect')['jobs'][0]
        self.assertEqual({key: value for key, value in accepted.items() if key not in ('state', 'audit')},
                         {key: value for key, value in closed.items() if key not in ('state', 'audit')})
        audit = json.loads(accepted['audit'])
        self.assertEqual(audit['completion'], {key: proof[key] for key in (
            'source', 'no_start_readback', 'completion_author', 'completion_evidence')})
        upgraded = record.read_bytes()
        with closing(sqlite3.connect(record)) as database:
            self.assertEqual(database.execute('PRAGMA user_version').fetchone(), (7,))
        self.assertEqual(self.pool('accept-no-effect', HOST, **proof), {'status': 'RECONCILE'})
        self.assertEqual(self.pool('schedule', event='original-order', **census),
                         {'status': 'RECONCILE', 'job': 'first'})
        self.assertEqual(self.pool('observe', **other_job, outcome='error',
                                   readback=proof['completion_evidence']), {'status': 'RECONCILE'})
        other_close = {**other_job, 'marker': unrelated['marker'], 'worker': WRONG_WORKER,
                       'disposition': 'rejected-before-dispatch', 'attempt': original_close['attempt'],
                       'readback': 'unrelated-no-start'}
        self.assertEqual(self.pool('close-unstarted', HOST, **other_close), {'status': 'RECONCILE'})
        self.assertEqual(record.read_bytes(), upgraded)

        with closing(sqlite3.connect(record)) as database, database:
            # Simulate the state produced by invalidating an upstream review.
            database.execute("UPDATE pool_jobs SET state = 'REVIEW_REQUIRED' WHERE job = 'first'")
        held = record.read_bytes()
        self.assertEqual(self.pool('schedule', event='review-pending', **census)['status'], 'RECONCILE')
        self.assertEqual(record.read_bytes(), held)
        rereview = {**job, 'source': source, 'no_start_readback': original_close['readback'],
                    'previous_audit': proof['audit_evidence'], 'readback': 'current-effect',
                    'auditor': 'fresh-reviewer', 'audit_evidence': 'renewed-review',
                    'integrated_revision': proof['integrated_revision']}
        for changed in ({'integrated_revision': 'different-revision'}, {'auditor': proof['auditor']},
                        {'readback': proof['completion_evidence']}, {'readback': 'other-error'}):
            self.assertEqual(self.pool('reconcile-review', HOST, **{**rereview, **changed}),
                             {'status': 'RECONCILE'})
            self.assertEqual(record.read_bytes(), held)
        self.assertEqual(self.pool('reconcile-review', HOST, **rereview),
                         {'status': 'ACCEPTED', 'job': 'first'})
        reviewed = self.pool('inspect')
        self.assertEqual(reviewed['jobs'][0]['observation'], closed['observation'])
        self.assertEqual(json.loads(reviewed['jobs'][0]['audit'])['completion'], audit['completion'])
        self.assertEqual(json.loads(reviewed['review_history'][0]['previous_audit']), audit)
        reviewed_bytes = record.read_bytes()
        self.assertEqual(self.pool('observe', **other_job, outcome='error',
                                   readback=rereview['readback']), {'status': 'RECONCILE'})
        for event in (proof['audit_evidence'], proof['completion_evidence'],
                      rereview['audit_evidence'], rereview['readback']):
            self.assertEqual(self.pool('schedule', event=event, **census), {'status': 'RECONCILE'})
        self.assertEqual(record.read_bytes(), reviewed_bytes)
        other_turn = '10000000-0000-4000-8000-000000000007'
        self.assertEqual(self.pool('observe', **other_job, outcome='started', worker=WRONG_WORKER,
                                   marker=unrelated['marker'], readback='unrelated-start',
                                   receipt='unrelated-delivery', turn=other_turn, first_action='other-action',
                                   started_at='2026-11-25T00:00:01Z')['status'], 'STARTED')
        other_report = {**other_job, 'worker': WRONG_WORKER, 'turn': other_turn,
                        'outcome': 'PASS', 'subagents': []}
        other_started = record.read_bytes()
        self.assertEqual(self.pool('report', **other_report, evidence=rereview['readback']),
                         {'status': 'RECONCILE'})
        self.assertEqual(record.read_bytes(), other_started)
        self.assertEqual(self.pool('report', **other_report, evidence='unrelated-report')['status'], 'REPORTED')
        other_reported = record.read_bytes()
        self.assertEqual(self.pool('accept', HOST, **other_job, audit_evidence=rereview['readback'],
                                   auditor='unrelated-reviewer', integrated_revision='unrelated-revision'),
                         {'status': 'RECONCILE'})
        self.assertEqual(record.read_bytes(), other_reported)
        dependent = self.pool('schedule', event='after-recovery', **census)
        self.assertEqual((dependent['status'], dependent['job']), ('SEND_ONCE', 'dependent'))
        self.assertEqual(self.pool('schedule', event='after-recovery', **census),
                         {'status': 'RECONCILE', 'job': 'dependent'})
        next_job = {'job': dependent['job'], 'reservation': dependent['reservation']}
        self.assertEqual(self.pool('observe', **next_job, outcome='started', worker=WORKER,
                                   marker=dependent['marker'], readback='dependent-start',
                                   receipt='dependent-delivery', turn=TURN, first_action='dependent-action',
                                   started_at='2026-11-25T00:00:01Z')['status'], 'STARTED')
        self.assertEqual(self.pool('report', **next_job, worker=WORKER, turn=TURN,
                                   evidence='dependent-failed', outcome='FAIL', subagents=[]),
                         {'status': 'REPORTED', 'job': 'dependent'})
        self.assertEqual(self.pool('accept-repair', HOST, **next_job, turn=TURN,
                                   failed_report='dependent-failed', failed_revision='failed-revision',
                                   terminal_readback='dependent-terminal', repair_evidence='dependent-repair',
                                   repair_author='repair-author', auditor='repair-reviewer',
                                   audit_evidence='repair-review', integrated_revision='repaired-revision'),
                         {'status': 'ACCEPTED', 'job': 'dependent'})
        with closing(sqlite3.connect(record)) as database:
            self.assertEqual(database.execute('PRAGMA user_version').fetchone(), (7,))

    def test_pool_no_effect_acceptance_preserves_worker_stop(self):
        source = self.plan_independent_pool_jobs([WORKER], ('first',))
        order = self.pool('schedule', event='original-order', census='desktop-roster',
                          complete=True, blocked_files=[], workers={
                              WORKER: {'state': 'idle', 'eligible': ['first'], 'readback': 'idle'}})
        job = {'job': order['job'], 'reservation': order['reservation']}
        self.assertEqual(self.pool('close-unstarted', HOST, **job, marker=order['marker'],
                                   worker=WORKER, disposition='rejected-before-dispatch',
                                   attempt='original-attempt', readback='definitive-no-start')['status'],
                         'NO_EFFECT')
        self.run_entry('hook', event=self.event('Interrupt', session=WORKER))
        record = self.project / '_boosterAI' / 'dispatcher.sqlite3'
        stopped = record.read_bytes()
        self.assertEqual(self.pool('accept-no-effect', HOST, **job, source=source,
                                   no_start_readback='definitive-no-start', completion_author='writer',
                                   completion_evidence='completed-result', auditor='reviewer',
                                   audit_evidence='review-result', integrated_revision='revision'),
                         {'status': 'RECONCILE'})
        self.assertEqual(record.read_bytes(), stopped)

    def test_pool_queue_cancellation_releases_only_the_matched_unstarted_item(self):
        self.plan_independent_pool_jobs([WORKER])
        snapshot = {'census': 'desktop-roster', 'complete': True, 'blocked_files': [],
                    'workers': {WORKER: {'state': 'idle', 'eligible': ['first', 'second'],
                                        'readback': 'idle-before-send'}}}
        first = self.pool('schedule', event='initial-event', **snapshot)
        token = {'job': first['job'], 'reservation': first['reservation']}
        self.assertEqual(first['status'], 'SEND_ONCE')
        self.assertEqual(self.pool('observe', **token, outcome='queued', readback='queue-readback',
                                   worker=WORKER, queue_item='original-queue-item')['status'], 'RECONCILE')
        proof = {**token, 'attempt': 'actual-send-attempt', 'marker': first['marker'],
                 'readback': 'authoritative-cancellation', 'worker': WORKER}
        self.assertEqual(self.pool('close-unstarted', HOST, **proof,
                                   disposition='rejected-before-dispatch')['status'], 'RECONCILE')
        self.assertEqual(self.pool('close-unstarted', HOST, **proof, disposition='canceled-before-delivery',
                                   queue_item='different-item')['status'], 'RECONCILE')
        for readback in ('queue-readback', 'original-queue-item'):
            with self.subTest(readback=readback):
                self.assertEqual(self.pool('close-unstarted', HOST, **{**proof, 'readback': readback},
                                           disposition='canceled-before-delivery',
                                           queue_item='original-queue-item')['status'], 'RECONCILE')
        self.assertEqual(self.pool('schedule', event='next-event', **snapshot)['status'], 'RECONCILE')
        self.assertEqual(self.pool('close-unstarted', HOST, **proof, disposition='canceled-before-delivery',
                                   queue_item='original-queue-item')['status'], 'NO_EFFECT')
        snapshot['workers'][WORKER]['readback'] = 'verified-idle-after-cancellation'
        second = self.pool('schedule', event='next-event', **snapshot)
        self.assertEqual((second['status'], second['job'], second['worker']), ('SEND_ONCE', 'second', WORKER))
        self.assertEqual(self.pool('observe', **token, outcome='started', worker=WORKER,
                                   marker=first['marker'], readback='contradictory-readback',
                                   queue_item='original-queue-item', receipt='fco_late',
                                   turn=TURN, first_action='exec-late',
                                   started_at='2026-11-25T00:00:00Z')['status'], 'RECONCILE')

        next_token = {'job': second['job'], 'reservation': second['reservation'], 'worker': WORKER}
        before = self.pool('inspect')
        self.assertEqual(self.pool('observe', **next_token, outcome='queued',
                                   readback='old-queue-readback', queue_item='original-queue-item')['status'],
                         'RECONCILE')
        self.assertEqual(self.pool('inspect'), before)

        cancel = {**next_token, 'attempt': 'second-send-attempt', 'marker': second['marker'],
                  'readback': 'old-cancel-readback', 'disposition': 'canceled-before-delivery'}
        start = {**next_token, 'outcome': 'started', 'marker': second['marker'],
                 'readback': 'second-start', 'receipt': 'fco_second', 'turn': TURN,
                 'first_action': 'exec-second', 'started_at': '2026-11-25T00:00:01Z'}

        self.assertEqual(self.pool('observe', **start, queue_item='original-queue-item')['status'],
                         'RECONCILE')
        self.assertEqual(self.pool('inspect'), before)

        # Older versions could save the same queue item on both jobs.
        path = self.project / '_boosterAI' / 'dispatcher.sqlite3'
        with closing(sqlite3.connect(path)) as database, database:
            observation = json.dumps({'queued': {'queue_item': 'original-queue-item',
                                                 'readback': 'legacy-queue-readback'}})
            database.execute('UPDATE pool_jobs SET observation = ? WHERE job = ?', (observation, second['job']))
        legacy = self.pool('inspect')
        self.assertEqual(self.pool('observe', **start, queue_item='original-queue-item')['status'],
                         'RECONCILE')
        self.assertEqual(self.pool('close-unstarted', HOST, **cancel, queue_item='original-queue-item')['status'],
                         'RECONCILE')
        self.assertEqual(self.pool('inspect'), legacy)
        with closing(sqlite3.connect(path)) as database, database:
            database.execute('UPDATE pool_jobs SET observation = NULL WHERE job = ?', (second['job'],))
        self.assertEqual(self.pool('inspect'), before)

        self.assertEqual(self.pool('observe', **next_token, outcome='queued',
                                   readback='next-queue-readback', queue_item='next-queue-item')['status'],
                         'RECONCILE')
        queued = self.pool('inspect')
        self.assertEqual(self.pool('close-unstarted', HOST, **cancel, queue_item='original-queue-item')['status'],
                         'RECONCILE')
        self.assertEqual(self.pool('inspect'), queued)
        self.assertEqual(self.pool('observe', **start, queue_item='next-queue-item')['status'], 'STARTED')
        self.assertEqual(self.pool('observe', **start, queue_item='next-queue-item')['status'], 'RECONCILE')

    def test_pool_records_queue_item_seen_first_at_start(self):
        """Bind queue ownership even when the first read already sees a turn."""
        self.plan_independent_pool_jobs([WORKER])
        worker = {'state': 'idle', 'eligible': ['first', 'second'], 'readback': 'initial-idle'}
        snapshot = {'census': 'desktop-roster', 'complete': True, 'blocked_files': [],
                    'workers': {WORKER: worker}}
        first = self.pool('schedule', event='first-direct', **snapshot)
        first_token = {'job': first['job'], 'reservation': first['reservation']}
        self.assertEqual((first['status'], first['job'], first['worker']), ('SEND_ONCE', 'first', WORKER))
        self.assertEqual(self.pool('observe', **first_token, outcome='started', worker=WORKER,
                                   marker=first['marker'], readback='first-start', receipt='fco_first',
                                   turn=TURN, first_action='exec-first', queue_item='first-item',
                                   started_at='2026-11-25T00:00:00Z')['status'], 'STARTED')
        first_observation = json.loads(self.pool('inspect')['jobs'][0]['observation'])
        self.assertEqual(first_observation, {'started': {'readback': 'first-start',
                                                         'queue_item': 'first-item'}})
        self.assertEqual(self.pool('report', **first_token, worker=WORKER, turn=TURN, outcome='PASS',
                                   evidence='first-report', subagents=[])['status'], 'REPORTED')

        worker.update(last_pool_turn=TURN, readback='first-terminal')
        second = self.pool('schedule', event='second-direct', **snapshot)
        self.assertEqual((second['status'], second['job'], second['worker']), ('SEND_ONCE', 'second', WORKER))
        second_token = {'job': second['job'], 'reservation': second['reservation'], 'worker': WORKER}
        start = {**second_token, 'outcome': 'started', 'marker': second['marker'],
                 'readback': 'second-start', 'receipt': 'fco_second', 'first_action': 'exec-second',
                 'turn': '10000000-0000-4000-8000-000000000007', 'started_at': '2026-11-25T00:00:01Z'}
        before = self.pool('inspect')
        self.assertEqual(self.pool('observe', **start, queue_item='first-item')['status'], 'RECONCILE')
        self.assertEqual(self.pool('inspect'), before)
        self.assertEqual(self.pool('observe', **second_token, outcome='queued',
                                   readback='stale-queue', queue_item='first-item')['status'], 'RECONCILE')
        self.assertEqual(self.pool('inspect'), before)
        self.assertEqual(self.pool('observe', **start, queue_item='second-item')['status'], 'STARTED')
        saved = self.pool('inspect')
        second_observation = json.loads(saved['jobs'][1]['observation'])
        self.assertEqual(second_observation, {'started': {'readback': 'second-start',
                                                          'queue_item': 'second-item'}})
        self.assertEqual(self.pool('observe', **start, queue_item='second-item')['status'], 'RECONCILE')
        self.assertEqual(self.pool('inspect'), saved)

    def reserve_second_pool_start(self, *, dependent=False):
        if dependent:
            self.plan_pool_jobs([WORKER, WRONG_WORKER],
                                [('first', []), ('second', []), ('dependent', ['second'])], 'review-origin')
        else:
            self.plan_independent_pool_jobs([WORKER, WRONG_WORKER])
        worker = {'state': 'idle', 'eligible': ['first', 'second'], 'readback': 'first-idle'}
        peer = {'state': 'idle', 'eligible': ['first', 'second'], 'readback': 'second-idle'}
        snapshot = {'census': 'desktop-roster', 'complete': True, 'blocked_files': [],
                    'workers': {WORKER: worker, WRONG_WORKER: peer}}
        first = self.pool('schedule', event='first-event', **snapshot)
        self.assertEqual((first['status'], first['job'], first['worker']), ('SEND_ONCE', 'first', WORKER))
        self.assertEqual(self.pool('observe', job=first['job'], reservation=first['reservation'],
                                   outcome='started', worker=WORKER, marker=first['marker'],
                                   readback='first-start', receipt='fco_first', turn=TURN,
                                   first_action='exec-first', started_at='2026-11-25T00:00:00Z')['status'],
                         'STARTED')

        worker.update(state='active', turn=TURN, last_pool_turn=TURN, readback='first-active')
        second = self.pool('schedule', event='second-event', **snapshot)
        self.assertEqual((second['status'], second['job'], second['worker']), ('SEND_ONCE', 'second', WRONG_WORKER))
        order = {'job': second['job'], 'reservation': second['reservation'], 'worker': WRONG_WORKER,
                 'queue_item': 'second-queue-item'}
        self.assertEqual(self.pool('observe', **order, outcome='queued', readback='queued')['status'], 'RECONCILE')
        return {**order, 'outcome': 'started', 'marker': second['marker'], 'readback': 'second-start',
                'turn': '10000000-0000-4000-8000-000000000007', 'first_action': 'exec-second',
                'started_at': '2026-11-25T00:00:01Z'}

    def test_pool_rejects_delivery_receipt_already_bound_to_another_job(self):
        start = self.reserve_second_pool_start()
        before = self.pool('inspect')
        self.assertEqual(self.pool('observe', **start, receipt='fco_first')['status'], 'RECONCILE')
        self.assertEqual(self.pool('inspect'), before)
        self.assertEqual(self.pool('observe', **start, receipt='fco_second')['status'], 'STARTED')
        self.assertEqual(self.pool('observe', **start, receipt='fco_second')['status'], 'RECONCILE')

    def test_pool_rejects_foreign_work_evidence_as_start_readback_receipt_or_turn(self):
        start = {**self.reserve_second_pool_start(), 'receipt': 'fco_second'}
        first = self.pool('inspect')['jobs'][0]
        self.assertEqual(self.pool('report', job=first['job'], reservation=first['token'],
                                   worker=WORKER, turn=TURN, outcome='PASS',
                                   evidence='first-worker-report', subagents=[])['status'], 'REPORTED')
        record = self.project / '_boosterAI' / 'dispatcher.sqlite3'
        before = record.read_bytes()
        for patch in ({'readback': 'fco_first', 'outcome': 'error'},
                      {'readback': 'exec-first', 'outcome': 'queued'},
                      {'readback': TURN}, {'receipt': 'exec-first'}, {'receipt': TURN},
                      {'receipt': 'first-worker-report'}, {'receipt': 'first-start'}):
            with self.subTest(patch=patch):
                self.assertEqual(self.pool('observe', **{**start, **patch}), {'status': 'RECONCILE'})
                self.assertEqual(record.read_bytes(), before)
        self.assertEqual(self.pool('observe', **start)['status'], 'STARTED')
        self.assertEqual(self.pool('observe', **start), {'status': 'RECONCILE', 'job': 'second'})

    def test_pool_preserves_earlier_start_alias_and_protects_the_reported_work(self):
        start = {**self.reserve_second_pool_start(), 'receipt': 'fco_second'}
        self.assertEqual(self.pool('observe', **start)['status'], 'STARTED')
        token = {key: start[key] for key in ('job', 'reservation', 'worker', 'turn')}
        self.assertEqual(self.pool('report', **token, evidence='second-worker-report',
                                   outcome='PASS', subagents=[])['status'], 'REPORTED')
        record = self.project / '_boosterAI' / 'dispatcher.sqlite3'
        with closing(sqlite3.connect(record)) as database, database:
            database.execute("UPDATE pool_jobs SET receipt = 'exec-first' WHERE job = 'second'")
        before = record.read_bytes()
        state = self.pool('inspect')
        self.assertEqual(state['held_start_attributions'], ['second'])
        self.assertFalse(state['historical_start_protected'])
        self.assertEqual(record.read_bytes(), before)
        self.assertEqual(self.pool('accept', HOST, job='second', reservation=start['reservation'],
                                   auditor='independent-reviewer', audit_evidence='second-review',
                                   integrated_revision='completed-revision'), {'status': 'RECONCILE'})
        self.assertEqual(record.read_bytes(), before)
        self.assertEqual(self.pool('protect-history'), {'status': 'PROTECTED'})
        self.assertEqual(self.pool('inspect'), {**state, 'historical_start_protected': True})
        with closing(sqlite3.connect(record)) as database:
            self.assertEqual(database.execute('PRAGMA user_version').fetchone(), (15,))
            self.assertEqual(database.execute('SELECT event, job FROM pool_events ORDER BY rowid').fetchall(),
                             [('first-event', 'first'), ('second-event', 'second')])

    def test_legacy_order_marks_a_historical_start_hold_before_it_can_send(self):
        start = self.reserve_second_pool_start(dependent=True)
        self.assertEqual(self.pool('observe', **start, receipt='fco_second')['status'], 'STARTED')
        record = self.project / '_boosterAI' / 'dispatcher.sqlite3'
        # Model the saved receipt alias produced by an older helper.
        with closing(sqlite3.connect(record)) as database, database:
            database.execute("UPDATE pool_jobs SET receipt = 'exec-first' WHERE job = 'second'")
        before = self.pool('inspect')
        opening = record.read_bytes()
        self.assertEqual(before['held_start_attributions'], ['second'])
        self.assertFalse(before['historical_start_protected'])
        self.assertEqual(self.reserve(job='still-in-pool')['status'], 'RECONCILE')
        self.assertEqual(record.read_bytes(), opening)

        recipient = '10000000-0000-4000-8000-000000000008'
        order = self.reserve(recipient, job='independent-legacy-job')
        self.assertEqual(order['status'], 'RESERVED')
        self.assertEqual(self.pool('inspect'), {**before, 'historical_start_protected': True})
        with closing(sqlite3.connect(record)) as database:
            self.assertEqual(database.execute('PRAGMA user_version').fetchone(), (15,))
            self.assertEqual(database.execute('SELECT report FROM orders').fetchall(), [(order['report'],)])
        saved = record.read_bytes()
        self.run_entry('hook', event=self.event(source='resume', session=DISPATCHER))
        self.assertEqual(self.reserve(recipient, job='independent-legacy-job'), {
            **order, 'status': 'RECONCILE'})
        self.assertEqual(record.read_bytes(), saved)

        with closing(sqlite3.connect(record)) as database, database:
            database.execute('ALTER TABLE pool_events RENAME TO retained_events')
        broken = record.read_bytes()
        self.assertEqual(self.reserve(recipient, evidence='b' * 64, job='later-legacy-job'), {
            'status': 'RECONCILE'})
        self.assertEqual(record.read_bytes(), broken)

    def test_resume_guides_the_recorded_pool_roles_through_start_holds(self):
        self.plan_independent_pool_jobs([WORKER])
        record = self.project / '_boosterAI' / 'dispatcher.sqlite3'
        original = record.read_bytes()
        contexts = {}
        for session in (HOST, DISPATCHER, WORKER):
            result = self.run_entry('hook', event=self.event(source='resume', session=session))
            contexts[session] = result['hookSpecificOutput']['additionalContext']
        for session in (HOST, DISPATCHER):
            for phrase in ('historical_no_start_protected', 'historical_start_protected',
                           'historical_review_order_protected', 'pool protect-history'):
                self.assertIn(phrase, contexts[session])
        self.assertIn('pool reconcile-start', contexts[HOST])
        self.assertIn('fresh independent review in dependency order', contexts[HOST])
        for session in (DISPATCHER, WORKER):
            self.assertNotIn('pool reconcile-start', contexts[session])
        self.assertNotIn('pool protect-history', contexts[WORKER])
        self.assertEqual(record.read_bytes(), original)

    def test_pool_reconciles_original_start_receipt_and_requires_a_fresh_review(self):
        start = {**self.reserve_second_pool_start(), 'receipt': 'fco_second'}
        self.assertEqual(self.pool('observe', **start)['status'], 'STARTED')
        token = {key: start[key] for key in ('job', 'reservation', 'worker', 'turn')}
        self.assertEqual(self.pool('report', **token, evidence='second-worker-report',
                                   outcome='PASS', subagents=[])['status'], 'REPORTED')
        audit_scope = {key: start[key] for key in ('job', 'reservation', 'turn')}
        self.assertEqual(self.pool('accept', HOST, **audit_scope, auditor='original-independent-reviewer',
                                   audit_evidence='original-audit', integrated_revision='original-revision')['status'],
                         'ACCEPTED')
        record = self.project / '_boosterAI' / 'dispatcher.sqlite3'
        with closing(sqlite3.connect(record)) as database, database:
            database.execute("UPDATE pool_jobs SET receipt = 'exec-first' WHERE job = 'second'")
        original = self.pool('inspect')
        self.assertEqual(original['held_start_attributions'], ['second'])
        previous = next(row for row in original['jobs'] if row['job'] == 'second')
        request = {**start, 'previous_receipt': 'exec-first', 'previous_readback': start['readback'],
                   'attestation': 'original-start-delivery-readback'}
        request.pop('outcome')
        before = record.read_bytes()
        self.assertEqual(self.pool('reconcile-start', **request), {'status': 'RECONCILE'})
        self.assertEqual(self.pool('reconcile-start', HOST, **{**request, 'receipt': 'fco_first'}),
                         {'status': 'RECONCILE'})
        self.assertEqual(record.read_bytes(), before)
        self.assertEqual(self.pool('reconcile-start', HOST, **request),
                         {'status': 'ATTRIBUTED', 'job': 'second'})
        attributed = self.pool('inspect')
        self.assertNotIn('held_start_attributions', attributed)
        self.assertEqual(attributed['held_acceptances'], ['second'])
        self.assertEqual(next(row for row in attributed['jobs'] if row['job'] == 'second'),
                         {**previous, 'receipt': 'fco_second', 'state': 'REVIEW_REQUIRED'})
        self.assertEqual(attributed['start_history'], [{
            'job': 'second', 'previous': {'receipt': 'exec-first', 'readback': start['readback']},
            'replacement': {'receipt': 'fco_second', 'readback': start['readback']},
            'attestation': request['attestation'], 'previous_audit': 'original-audit'}])
        with closing(sqlite3.connect(record)) as database:
            self.assertEqual(database.execute('PRAGMA user_version').fetchone(), (16,))
        before = record.read_bytes()
        review = {**audit_scope, 'previous_audit': 'original-audit', 'auditor': 'fresh-independent-reviewer',
                  'audit_evidence': 'replacement-audit', 'integrated_revision': 'original-revision',
                  'readback': 'distinct-current-effect'}
        self.assertEqual(self.pool('reconcile-start', HOST, **request), {'status': 'RECONCILE'})
        self.assertEqual(self.pool('reconcile-review', HOST, **{**review, 'auditor': 'original-independent-reviewer'}),
                         {'status': 'RECONCILE'})
        self.assertEqual(self.pool('reconcile-review', HOST, **{**review, 'integrated_revision': 'other-revision'}),
                         {'status': 'RECONCILE'})
        self.assertEqual(record.read_bytes(), before)
        self.assertEqual(self.pool('reconcile-review', HOST, **review),
                         {'status': 'ACCEPTED', 'job': 'second'})
        self.assertNotIn('held_acceptances', self.pool('inspect'))
        # Model a later prerequisite re-review that holds this accepted descendant again.
        with closing(sqlite3.connect(record)) as database, database:
            database.execute("UPDATE pool_jobs SET state = 'REVIEW_REQUIRED' WHERE job = 'second'")
        later_review = {**review, 'previous_audit': 'replacement-audit', 'audit_evidence': 'later-audit',
                        'readback': 'later-current-effect', 'integrated_revision': 'later-integration-revision'}
        self.assertEqual(self.pool('reconcile-review', HOST, **later_review),
                         {'status': 'ACCEPTED', 'job': 'second'})

    def test_pool_requires_distinct_start_receipt_turn_and_readback(self):
        start = {**self.reserve_second_pool_start(), 'receipt': 'fco_second'}
        record = self.project / '_boosterAI' / 'dispatcher.sqlite3'
        before = record.read_bytes()
        for patch in ({'receipt': start['readback']}, {'receipt': start['turn']},
                      {'readback': start['turn']}):
            with self.subTest(patch=patch):
                self.assertEqual(self.pool('observe', **{**start, **patch}), {'status': 'RECONCILE'})
                self.assertEqual(record.read_bytes(), before)
        self.assertEqual(self.pool('observe', **start)['status'], 'STARTED')

    def test_pool_holds_and_reconciles_a_legacy_start_role_alias(self):
        start = {**self.reserve_second_pool_start(dependent=True), 'receipt': 'fco_second'}
        self.assertEqual(self.pool('observe', **start)['status'], 'STARTED')
        token = {key: start[key] for key in ('job', 'reservation', 'worker', 'turn')}
        self.assertEqual(self.pool('report', **token, evidence='second-result',
                                   outcome='PASS', subagents=[])['status'], 'REPORTED')
        scope = {key: start[key] for key in ('job', 'reservation', 'turn')}
        self.assertEqual(self.pool('accept', HOST, **scope, auditor='original-reviewer',
                                   audit_evidence='original-audit', integrated_revision='fixed-revision')['status'],
                         'ACCEPTED')
        record = self.project / '_boosterAI' / 'dispatcher.sqlite3'
        # Model a historical helper that accepted the same identifier in both roles.
        with closing(sqlite3.connect(record)) as database, database:
            database.execute("UPDATE pool_jobs SET receipt = ? WHERE job = 'second'", (start['readback'],))
        before = self.pool('inspect')
        self.assertEqual(before['held_start_role_aliases'], ['second'])
        self.assertEqual(before['held_start_attributions'], ['second'])
        self.assertEqual(before['held_acceptances'], ['second'])
        self.assertFalse(before['historical_start_protected'])
        self.assertEqual(self.pool('protect-history'), {'status': 'PROTECTED'})
        self.assertEqual(self.pool('inspect'), {**before, 'historical_start_protected': True})

        correction = {**start, 'previous_receipt': start['readback'], 'previous_readback': start['readback'],
                      'attestation': 'original-host-attestation'}
        correction.pop('outcome')
        protected = record.read_bytes()
        self.assertEqual(self.pool('reconcile-start', HOST, **{**correction, 'readback': start['receipt']}),
                         {'status': 'RECONCILE'})
        self.assertEqual(record.read_bytes(), protected)
        self.assertEqual(self.pool('reconcile-start', HOST, **correction),
                         {'status': 'ATTRIBUTED', 'job': 'second'})
        corrected = self.pool('inspect')
        self.assertNotIn('held_start_role_aliases', corrected)
        self.assertEqual(corrected['held_acceptances'], ['second'])
        self.assertEqual(corrected['start_history'][0]['previous'],
                         {'receipt': start['readback'], 'readback': start['readback']})
        with closing(sqlite3.connect(record)) as database:
            self.assertEqual(database.execute('PRAGMA user_version').fetchone(), (17,))
        review = {**scope, 'previous_audit': 'original-audit', 'auditor': 'fresh-reviewer',
                  'audit_evidence': 'fresh-review', 'integrated_revision': 'fixed-revision',
                  'readback': 'fresh-effect'}
        self.assertEqual(self.pool('reconcile-review', HOST, **review), {'status': 'ACCEPTED', 'job': 'second'})
        self.assertNotIn('held_acceptances', self.pool('inspect'))

    def test_pool_keeps_capacity_and_send_events_out_of_its_own_start_proof(self):
        self.plan_independent_pool_jobs([WORKER], ('first',))
        capacity_event = '10000000-0000-4000-8000-000000000009'
        send_event = '10000000-0000-4000-8000-000000000010'
        census = {'census': 'desktop-roster', 'complete': True, 'blocked_files': [],
                  'workers': {WORKER: {'state': 'idle', 'eligible': [], 'readback': 'idle-worker'}}}
        capacity = self.pool('schedule', event=capacity_event, **census)
        self.assertEqual(capacity['status'], 'CAPACITY')
        census['workers'][WORKER]['eligible'] = ['first']
        send = self.pool('schedule', event=send_event, **census)
        self.assertEqual((send['status'], send['reservation']), ('SEND_ONCE', capacity['reservation']))
        start = {'job': 'first', 'reservation': send['reservation'], 'marker': send['marker'],
                 'worker': WORKER, 'outcome': 'started', 'readback': 'original-start-readback',
                 'receipt': 'original-receipt', 'turn': TURN, 'first_action': 'original-first-action',
                 'started_at': '2026-11-25T00:00:00Z'}
        record = self.project / '_boosterAI' / 'dispatcher.sqlite3'
        opening = record.read_bytes()
        for event in (capacity_event, send_event):
            for role in ('readback', 'receipt', 'turn', 'first_action'):
                with self.subTest(event=event, role=role):
                    self.assertEqual(self.pool('observe', **{**start, role: event}), {'status': 'RECONCILE'})
                    self.assertEqual(record.read_bytes(), opening)
        self.assertEqual(self.pool('observe', **start)['status'], 'STARTED')

    def test_pool_holds_a_saved_order_event_and_repairs_only_the_disputed_receipt(self):
        start = {**self.reserve_second_pool_start(dependent=True), 'receipt': 'fco_second'}
        self.assertEqual(self.pool('observe', **start)['status'], 'STARTED')
        record = self.project / '_boosterAI' / 'dispatcher.sqlite3'
        # Model an earlier helper accepting its own send event as start evidence.
        with closing(sqlite3.connect(record)) as database, database:
            database.execute("UPDATE pool_jobs SET receipt = 'second-event', first_action = 'second-event' "
                             "WHERE job = 'second'")
        held = self.pool('inspect')
        self.assertEqual(held['held_start_order_aliases'], ['second'])
        self.assertFalse(held['historical_start_protected'])
        correction = {**start, 'previous_receipt': 'second-event', 'previous_readback': start['readback'],
                      'attestation': 'original-host-attestation'}
        correction.pop('outcome')
        before = record.read_bytes()
        self.assertEqual(self.pool('reconcile-start', HOST, **{**correction, 'first_action': 'second-event'}),
                         {'status': 'RECONCILE'})
        self.assertEqual(record.read_bytes(), before)

        with closing(sqlite3.connect(record)) as database, database:
            database.execute("UPDATE pool_jobs SET first_action = ? WHERE job = 'second'",
                             (start['first_action'],))
        self.assertEqual(self.pool('reconcile-start', HOST, **correction),
                         {'status': 'ATTRIBUTED', 'job': 'second'})
        corrected = self.pool('inspect')
        self.assertNotIn('held_start_order_aliases', corrected)
        self.assertEqual(corrected['start_history'][0]['previous']['receipt'], 'second-event')
        with closing(sqlite3.connect(record)) as database:
            self.assertEqual(database.execute('PRAGMA user_version').fetchone(), (18,))
            self.assertEqual(database.execute("SELECT event FROM pool_events WHERE job = 'second'").fetchall(),
                             [('second-event',)])

    def test_pool_keeps_pending_transport_readbacks_out_of_start_evidence(self):
        start = {**self.reserve_second_pool_start(), 'receipt': 'fco_second'}
        order = {key: start[key] for key in ('job', 'reservation', 'worker', 'queue_item')}
        alias = '10000000-0000-4000-8000-000000000009'
        self.assertEqual(self.pool('observe', **order, outcome='queued', readback=alias)['status'],
                         'RECONCILE')
        order.pop('queue_item')
        self.assertEqual(self.pool('observe', **order, outcome='error', readback='pending-error')['status'],
                         'RECONCILE')
        record = self.project / '_boosterAI' / 'dispatcher.sqlite3'
        before = record.read_bytes()
        for patch in ({'receipt': 'queued'}, {'turn': alias}, {'readback': 'pending-error'},
                      {'first_action': alias}):
            with self.subTest(patch=patch):
                self.assertEqual(self.pool('observe', **{**start, **patch}), {'status': 'RECONCILE'})
                self.assertEqual(record.read_bytes(), before)
        self.assertEqual(self.pool('observe', **start)['status'], 'STARTED')
        saved = json.loads(self.pool('inspect')['jobs'][1]['observation'])
        self.assertEqual(saved['queued']['queue_item'], start['queue_item'])
        self.assertEqual(saved['queued']['later_readbacks'], [alias])
        self.assertEqual(saved['error']['readback'], 'pending-error')

    def test_pool_reconciles_a_transport_readback_reused_as_receipt(self):
        start = {**self.reserve_second_pool_start(dependent=True), 'receipt': 'fco_second'}
        self.assertEqual(self.pool('observe', **start)['status'], 'STARTED')
        record = self.project / '_boosterAI' / 'dispatcher.sqlite3'
        # Model the prior helper accepting the pending queue readback as the receipt.
        with closing(sqlite3.connect(record)) as database, database:
            database.execute("UPDATE pool_jobs SET receipt = 'queued' WHERE job = 'second'")
        held = self.pool('inspect')
        self.assertEqual(held['held_start_transport_aliases'], ['second'])
        self.assertFalse(held['historical_start_protected'])
        correction = {**start, 'previous_receipt': 'queued', 'previous_readback': start['readback'],
                      'attestation': 'original-host-attestation'}
        correction.pop('outcome')
        opening = record.read_bytes()
        self.assertEqual(self.pool('reconcile-start', HOST, **{**correction, 'readback': 'queued'}),
                         {'status': 'RECONCILE'})
        self.assertEqual(record.read_bytes(), opening)
        self.assertEqual(self.pool('reconcile-start', HOST, **correction),
                         {'status': 'ATTRIBUTED', 'job': 'second'})
        corrected = self.pool('inspect')
        self.assertNotIn('held_start_transport_aliases', corrected)
        self.assertEqual(corrected['start_history'][0]['previous']['receipt'], 'queued')
        before = json.loads(held['jobs'][1]['observation'])
        after = json.loads(corrected['jobs'][1]['observation'])
        self.assertEqual(before, after)
        with closing(sqlite3.connect(record)) as database:
            self.assertEqual(database.execute('PRAGMA user_version').fetchone(), (19,))

    def test_pool_reconciles_only_a_disputed_start_readback_and_keeps_the_original_receipt(self):
        start = {**self.reserve_second_pool_start(), 'receipt': 'fco_second'}
        self.assertEqual(self.pool('observe', **start)['status'], 'STARTED')
        record = self.project / '_boosterAI' / 'dispatcher.sqlite3'
        with closing(sqlite3.connect(record)) as database, database:
            old, = database.execute("SELECT observation FROM pool_jobs WHERE job = 'second'").fetchone()
            observation = json.loads(old)
            observation['started']['readback'] = 'first-start'
            database.execute("UPDATE pool_jobs SET turn = ?, observation = ? WHERE job = 'second'",
                             (TURN, json.dumps(observation)))
        request = {**start, 'turn': TURN, 'previous_receipt': start['receipt'], 'previous_readback': 'first-start',
                   'attestation': 'original-start-delivery-readback'}
        request.pop('outcome')
        before = record.read_bytes()
        self.assertEqual(self.pool('reconcile-start', HOST, **request), {'status': 'RECONCILE'})
        self.assertEqual(record.read_bytes(), before)
        with closing(sqlite3.connect(record)) as database, database:
            database.execute("UPDATE pool_jobs SET turn = ? WHERE job = 'second'", (start['turn'],))
        request['turn'] = start['turn']
        self.assertEqual(self.pool('reconcile-start', HOST, **request),
                         {'status': 'ATTRIBUTED', 'job': 'second'})
        result = self.pool('inspect')
        second = next(row for row in result['jobs'] if row['job'] == 'second')
        self.assertEqual(second['receipt'], start['receipt'])
        self.assertEqual(second['state'], 'STARTED')
        self.assertEqual(json.loads(second['observation'])['started']['readback'], start['readback'])
        self.assertEqual(result['start_history'][0]['previous']['readback'], 'first-start')
        self.assertIsNone(result['start_history'][0]['previous_audit'])
        self.assertNotIn('held_start_attributions', result)

    def test_pool_terminal_event_cannot_lower_existing_start_protection(self):
        self.plan_independent_pool_jobs([WORKER, WRONG_WORKER], ('a-closed', 'b-pending', 'c-next'))
        workers = {
            WORKER: {'state': 'idle', 'eligible': ['a-closed'], 'readback': 'idle-first'},
            WRONG_WORKER: {'state': 'idle', 'eligible': ['b-pending'], 'readback': 'idle-second'}}
        census = {'census': 'desktop-roster', 'complete': True, 'blocked_files': [], 'workers': workers}
        batch = self.pool('schedule', event='original-batch', fill_ready=True, **census)
        self.assertEqual(batch['status'], 'BATCH')
        first = batch['orders'][0]
        self.assertEqual((first['job'], first['worker']), ('a-closed', WORKER))
        proof = {'job': first['job'], 'reservation': first['reservation'], 'marker': first['marker'],
                 'worker': WORKER, 'disposition': 'rejected-before-dispatch',
                 'attempt': 'original-host-attempt', 'readback': 'original-terminal'}
        self.assertEqual(self.pool('close-unstarted', HOST, **proof)['status'], 'NO_EFFECT')
        record = self.project / '_boosterAI' / 'dispatcher.sqlite3'
        # Model a marked ledger whose earlier disputed attribution was resolved externally.
        with closing(sqlite3.connect(record)) as database, database:
            self.assertEqual(database.execute('PRAGMA user_version').fetchone(), (12,))
            database.execute('PRAGMA user_version = 15')
        self.assertNotIn('held_start_attributions', self.pool('inspect'))
        workers[WORKER]['eligible'] = ['c-next']
        order = self.pool('schedule', event='original-terminal', **census)
        self.assertEqual((order['status'], order['job'], order['worker']), ('SEND_ONCE', 'c-next', WORKER))
        with closing(sqlite3.connect(record)) as database:
            self.assertEqual(database.execute('PRAGMA user_version').fetchone(), (15,))

    def test_pool_rejects_first_action_already_bound_to_another_job(self):
        start = {**self.reserve_second_pool_start(), 'receipt': 'fco_second'}
        before = self.pool('inspect')
        wrong_start = {**start, 'first_action': 'exec-first'}
        self.assertEqual(self.pool('observe', **wrong_start)['status'], 'RECONCILE')
        self.assertEqual(self.pool('inspect'), before)
        self.assertEqual(self.pool('observe', **start)['status'], 'STARTED')
        self.assertEqual(self.pool('observe', **start)['status'], 'RECONCILE')

    def test_pool_keeps_first_action_and_result_distinct_across_jobs(self):
        start = {**self.reserve_second_pool_start(), 'receipt': 'fco_second'}
        first = self.pool('inspect')['jobs'][0]
        self.assertEqual(self.pool('report', job=first['job'], reservation=first['token'],
                                   worker=WORKER, turn=TURN, outcome='PASS',
                                   evidence='first-worker-report', subagents=[])['status'], 'REPORTED')
        before = self.pool('inspect')
        record = self.project / '_boosterAI' / 'dispatcher.sqlite3'
        original = record.read_bytes()
        for item in ('fco_first', TURN, 'first-start', 'first-worker-report'):
            with self.subTest(first_action=item):
                self.assertEqual(self.pool('observe', **{**start, 'first_action': item})['status'],
                                 'RECONCILE')
                self.assertEqual(self.pool('inspect'), before)
                self.assertEqual(record.read_bytes(), original)
        self.assertEqual(self.pool('observe', **start)['status'], 'STARTED')
        report = {key: start[key] for key in ('job', 'reservation', 'worker', 'turn')}
        before = self.pool('inspect')
        original = record.read_bytes()
        for item in ('fco_first', TURN, 'first-start', 'exec-first'):
            with self.subTest(worker_report=item):
                self.assertEqual(self.pool('report', **report, outcome='PASS', evidence=item,
                                           subagents=[])['status'], 'RECONCILE')
                self.assertEqual(self.pool('inspect'), before)
                self.assertEqual(record.read_bytes(), original)
        self.assertEqual(self.pool('report', **report, outcome='PASS', evidence='second-worker-report',
                                   subagents=[])['status'], 'REPORTED')
        self.assertEqual(self.pool('observe', **start)['status'], 'RECONCILE')

    def test_pool_requires_a_first_action_distinct_from_delivery(self):
        start = {**self.reserve_second_pool_start(), 'receipt': 'fco_second'}
        token = {key: start[key] for key in ('job', 'reservation')}
        self.assertEqual(self.pool('observe', **token, outcome='error',
                                   readback='send-error')['status'], 'RECONCILE')
        before = self.pool('inspect')
        record = self.project / '_boosterAI' / 'dispatcher.sqlite3'
        original = record.read_bytes()
        for item in (start['receipt'], start['turn'], start['queue_item'], 'queued', 'send-error', start['readback']):
            wrong_start = {**start, 'first_action': item}
            self.assertEqual(self.pool('observe', **wrong_start)['status'], 'RECONCILE')
            self.assertEqual(self.pool('inspect'), before)
            self.assertEqual(record.read_bytes(), original)
        self.assertEqual(self.pool('observe', **start)['status'], 'STARTED')

    def test_pool_requires_a_worker_report_distinct_from_transport_and_start(self):
        start = {**self.reserve_second_pool_start(), 'receipt': 'fco_second'}
        self.assertEqual(self.pool('observe', **start)['status'], 'STARTED')
        report = {key: start[key] for key in ('job', 'reservation', 'worker', 'turn')}
        before = self.pool('inspect')
        record = self.project / '_boosterAI' / 'dispatcher.sqlite3'
        original = record.read_bytes()
        items = (start['receipt'], start['first_action'], start['queue_item'],
                 'queued', start['readback'], 'second-event')
        for item in items:
            self.assertEqual(self.pool('report', **report, evidence=item,
                                       outcome='PASS', subagents=[])['status'], 'RECONCILE')
            self.assertEqual(self.pool('inspect'), before)
            self.assertEqual(record.read_bytes(), original)
        self.assertEqual(self.pool('report', **report, evidence='fco_worker_result',
                                   outcome='PASS', subagents=[])['status'], 'REPORTED')

    def test_pool_accepts_a_verified_repair_without_replacing_a_failed_report(self):
        self.plan_pool_jobs([WORKER, WRONG_WORKER],
                            [('first', []), ('second', ['first']), ('unrelated', [])], 'original-plan')
        first = {'state': 'idle', 'eligible': ['first', 'second'], 'readback': 'worker-idle'}
        other = {'state': 'held', 'eligible': ['unrelated']}
        census = {'census': 'host-census', 'complete': True, 'blocked_files': [],
                  'workers': {WORKER: first, WRONG_WORKER: other}}
        initial = self.pool('schedule', event='first-event', **census)
        job = {'job': 'first', 'reservation': initial['reservation']}
        self.assertEqual(self.pool('observe', **job, worker=WORKER, turn=TURN, outcome='started',
                                   marker=initial['marker'], readback='original-start-readback',
                                   receipt='original-receipt', first_action='original-action',
                                   started_at='2026-11-25T00:00:01Z')['status'], 'STARTED')
        self.assertEqual(self.pool('report', **job, worker=WORKER, turn=TURN, evidence='failed-report',
                                   outcome='FAIL', subagents=['original-writer'])['status'], 'REPORTED')
        record = self.project / '_boosterAI' / 'dispatcher.sqlite3'
        saved = record.read_bytes()
        original = self.pool('inspect')['jobs'][0]['report']
        proof = {**job, 'turn': TURN, 'failed_report': 'failed-report', 'failed_revision': 'bad-revision',
                 'terminal_readback': 'original-terminal', 'repair_author': 'correction-writer',
                 'repair_evidence': 'correction-result',
                 'auditor': 'independent-auditor', 'audit_evidence': 'corrected-review',
                 'integrated_revision': 'corrected-revision'}
        self.assertEqual(self.pool('accept', HOST, **proof), {'status': 'RECONCILE'})
        self.assertEqual(self.pool('accept-repair', DISPATCHER, **proof), {'status': 'RECONCILE'})
        for wrong in ({'failed_revision': 'corrected-revision'}, {'failed_report': 'different-report'},
                      {'terminal_readback': 'original-receipt'}, {'repair_evidence': 'failed-report'},
                      {'repair_evidence': 'corrected-review'}, {'auditor': 'original-writer'},
                      {'auditor': 'correction-writer'}):
            self.assertEqual(self.pool('accept-repair', HOST, **{**proof, **wrong}), {'status': 'RECONCILE'})
            self.assertEqual(record.read_bytes(), saved)
        first.update(last_pool_turn=TURN, readback='original-terminal')
        self.assertEqual(self.pool('schedule', event='dependent-held', **census)['status'], 'RECONCILE')
        self.assertEqual(record.read_bytes(), saved)
        other.update(state='idle', readback='other-worker-idle')
        independent = self.pool('schedule', event='independent-event', **census)
        self.assertEqual((independent['status'], independent['job']), ('SEND_ONCE', 'unrelated'))
        token = {'job': independent['job'], 'reservation': independent['reservation']}
        self.assertEqual(self.pool('observe', **token, outcome='error', readback='foreign-send-readback')['status'],
                         'RECONCILE')
        saved = record.read_bytes()
        for role in ('terminal_readback', 'repair_evidence', 'audit_evidence'):
            self.assertEqual(self.pool('accept-repair', HOST, **{**proof, role: 'foreign-send-readback'}),
                             {'status': 'RECONCILE'})
            self.assertEqual(record.read_bytes(), saved)
        self.assertEqual(self.pool('close-unstarted', HOST, **token, worker=WRONG_WORKER,
                                   marker=independent['marker'], disposition='rejected-before-dispatch',
                                   attempt='foreign-attempt', readback='foreign-no-start')['status'], 'NO_EFFECT')
        saved = record.read_bytes()
        for role in ('terminal_readback', 'repair_evidence', 'audit_evidence'):
            self.assertEqual(self.pool('accept-repair', HOST, **{**proof, role: 'foreign-attempt'}),
                             {'status': 'RECONCILE'})
            self.assertEqual(record.read_bytes(), saved)

        self.assertEqual(self.pool('accept-repair', HOST, **proof), {'status': 'ACCEPTED', 'job': 'first'})
        repaired = self.pool('inspect')['jobs'][0]
        self.assertEqual(repaired['report'], original)
        self.assertEqual(json.loads(repaired['audit'])['repair'], {
            key: proof[key] for key in ('failed_report', 'failed_revision', 'terminal_readback',
                                        'repair_author', 'repair_evidence')})
        committed = record.read_bytes()
        self.assertEqual(self.pool('accept-repair', HOST, **proof), {'status': 'RECONCILE'})
        self.assertEqual(record.read_bytes(), committed)
        with closing(sqlite3.connect(record)) as database, database:
            self.assertEqual(database.execute('PRAGMA user_version').fetchone(), (6,))
            # Exercise a later review hold without fabricating an original worker event.
            database.execute("UPDATE pool_jobs SET state = 'REVIEW_REQUIRED' WHERE job = 'first'")
        review = {**job, 'turn': TURN, 'previous_audit': 'corrected-review',
                  'readback': 'fresh-effect-readback', 'auditor': 'later-auditor',
                  'audit_evidence': 'later-review', 'integrated_revision': 'corrected-revision'}
        self.assertEqual(self.pool('reconcile-review', HOST, **{**review, 'integrated_revision': 'unbound'}),
                         {'status': 'RECONCILE'})
        self.assertEqual(self.pool('reconcile-review', HOST, **{**review, 'auditor': 'correction-writer'}),
                         {'status': 'RECONCILE'})
        self.assertEqual(self.pool('reconcile-review', HOST, **{**review, 'readback': 'foreign-send-readback'}),
                         {'status': 'RECONCILE'})
        self.assertEqual(self.pool('reconcile-review', HOST, **review), {'status': 'ACCEPTED', 'job': 'first'})
        state = self.pool('inspect')
        self.assertEqual(json.loads(state['jobs'][0]['audit'])['repair'], json.loads(repaired['audit'])['repair'])
        self.assertEqual(state['review_history'][0]['previous_audit'], repaired['audit'])

        released = self.pool('schedule', event='dependent-release', **census)
        self.assertEqual((released['status'], released['job'], released['worker']), ('SEND_ONCE', 'second', WORKER))
        token = {'job': released['job'], 'reservation': released['reservation']}
        no_alias = record.read_bytes()
        self.assertEqual(self.pool('observe', **token, outcome='error', readback='correction-result'),
                         {'status': 'RECONCILE'})
        self.assertEqual(record.read_bytes(), no_alias)
        for readback in ('temporary-send-error', 'later-send-readback'):
            self.assertEqual(self.pool('observe', **token, outcome='error', readback=readback)['status'],
                             'RECONCILE')
        with closing(sqlite3.connect(record)) as database:
            self.assertEqual(database.execute('PRAGMA user_version').fetchone(), (6,))
        self.assertEqual(self.pool('schedule', event='dependent-release', **census),
                         {'status': 'RECONCILE', 'job': 'second'})
        later_turn = '10000000-0000-4000-8000-000000000007'
        self.assertEqual(self.pool('observe', **token, outcome='started', turn=later_turn, worker=WORKER,
                                   receipt='second-receipt', readback='second-readback', first_action='second-action',
                                   marker=released['marker'], started_at='2026-11-25T00:00:02Z')['status'], 'STARTED')
        self.assertEqual(self.pool('report', **token, worker=WORKER, turn=later_turn, evidence='second-report',
                                   outcome='PASS', subagents=[])['status'], 'REPORTED')
        self.assertEqual(self.pool('accept', HOST, **token, auditor='second-auditor',
                                   audit_evidence='second-audit', integrated_revision='second-revision')['status'],
                         'ACCEPTED')
        with closing(sqlite3.connect(record)) as database, database:
            database.execute("UPDATE pool_jobs SET state = 'REVIEW_REQUIRED' WHERE job = 'second'")
        held = record.read_bytes()
        second_review = {**token, 'turn': later_turn, 'previous_audit': 'second-audit',
                         'auditor': 'next-auditor', 'audit_evidence': 'next-audit', 'integrated_revision': 'next-revision'}
        self.assertEqual(self.pool('reconcile-review', HOST, **second_review, readback='correction-result'),
                         {'status': 'RECONCILE'})
        self.assertEqual(record.read_bytes(), held)
        self.assertEqual(self.pool('reconcile-review', HOST, **second_review, readback='second-effect-readback'),
                         {'status': 'ACCEPTED', 'job': 'second'})

    def test_pool_repair_cannot_override_a_stopped_worker(self):
        start = {**self.reserve_second_pool_start(), 'receipt': 'fco_second'}
        self.assertEqual(self.pool('observe', **start)['status'], 'STARTED')
        token = {key: start[key] for key in ('job', 'reservation', 'turn')}
        self.assertEqual(self.pool('report', **token, worker=WRONG_WORKER, evidence='stopped-report',
                                   outcome='STOPPED', subagents=[])['status'], 'REPORTED')
        record = self.project / '_boosterAI' / 'dispatcher.sqlite3'
        saved = record.read_bytes()
        self.assertEqual(self.pool('accept-repair', HOST, **token, failed_report='stopped-report',
                                   failed_revision='original-revision', terminal_readback='terminal-readback',
                                   repair_author='writer', repair_evidence='repair-result',
                                   auditor='reviewer', audit_evidence='audit',
                                   integrated_revision='corrected-revision'), {'status': 'RECONCILE'})
        self.assertEqual(record.read_bytes(), saved)

    def test_pool_rejects_report_evidence_already_bound_to_another_job(self):
        start = self.reserve_second_pool_start()
        self.assertEqual(self.pool('observe', **start, receipt='fco_second')['status'], 'STARTED')
        first = self.pool('inspect')['jobs'][0]
        report_id = 'fco_report_first'
        self.assertEqual(self.pool('report', job=first['job'], reservation=first['token'],
                                   worker=WORKER, turn=TURN, evidence=report_id,
                                   outcome='PASS', subagents=[])['status'], 'REPORTED')
        self.assertEqual(self.pool('accept', HOST, job=first['job'], reservation=first['token'],
                                   auditor='independent-first', audit_evidence='audit-first',
                                   integrated_revision='revision-first')['status'], 'ACCEPTED')

        second = {key: start[key] for key in ('job', 'reservation', 'worker', 'turn')}
        before = self.pool('inspect')
        record = self.project / '_boosterAI' / 'dispatcher.sqlite3'
        original = record.read_bytes()
        self.assertEqual(self.pool('report', **second, evidence=report_id,
                                   outcome='PASS', subagents=[])['status'], 'RECONCILE')
        self.assertEqual(self.pool('inspect'), before)
        self.assertEqual(record.read_bytes(), original)
        self.assertEqual(self.pool('report', **second, evidence='fco_report_second',
                                   outcome='PASS', subagents=[])['status'], 'REPORTED')

    def test_pool_keeps_an_audit_item_bound_to_its_reviewer_and_revision(self):
        start = self.reserve_second_pool_start()
        self.assertEqual(self.pool('observe', **start, receipt='fco_second')['status'], 'STARTED')
        first = self.pool('inspect')['jobs'][0]
        first_job = {'job': first['job'], 'reservation': first['token']}
        second_job = {key: start[key] for key in ('job', 'reservation')}
        self.assertEqual(self.pool('report', **first_job, worker=WORKER, turn=TURN,
                                   evidence='first-report', outcome='PASS', subagents=[])['status'],
                         'REPORTED')
        self.assertEqual(self.pool('report', **second_job, worker=start['worker'], turn=start['turn'],
                                   evidence='second-report', outcome='PASS', subagents=[])['status'],
                         'REPORTED')
        audit = {'auditor': 'independent-first', 'audit_evidence': 'original-audit',
                 'integrated_revision': 'revision-first'}
        self.assertEqual(self.pool('accept', HOST, **first_job, **audit)['status'], 'ACCEPTED')
        before = self.pool('inspect')
        record = self.project / '_boosterAI' / 'dispatcher.sqlite3'
        original = record.read_bytes()
        for change in ({'integrated_revision': 'revision-second'}, {'auditor': 'independent-second'}):
            with self.subTest(change=change):
                self.assertEqual(self.pool('accept', HOST, **second_job,
                                           **{**audit, **change})['status'], 'RECONCILE')
                self.assertEqual(self.pool('inspect'), before)
                self.assertEqual(record.read_bytes(), original)
        self.assertEqual(self.pool('accept', HOST, **second_job, auditor='independent-second',
                                   audit_evidence='second-audit',
                                   integrated_revision='revision-second')['status'], 'ACCEPTED')

    def test_pool_transport_evidence_cannot_release_a_dependency(self):
        self.assertEqual(self.run_entry('bind', '--thread', DISPATCHER)['status'], 'BOUND')
        cards = [
            {'id': job, 'owner': 'pool', 'contract': 'Inspect an owned fixture',
             'inputs': [], 'outputs': ['Evidence'], 'read_files': [], 'file_owners': {},
             'depends_on': prerequisites, 'acceptance': 'Fixture is verified',
             'real_test': {'target': 'fixture', 'action': 'Inspect', 'expected': 'PASS'}}
            for job, prerequisites in (('first', []), ('dependent', ['first']))
        ]
        source = {'revision': 'transport-audit', 'nodes': [
            {'id': 'slice', 'depends_on': [], 'slices': cards}]}
        self.assertEqual(self.pool('plan', HOST, source=source, workers=[WORKER])['status'], 'PLANNED')
        worker = {'state': 'idle', 'eligible': ['first', 'dependent'], 'readback': 'initial-idle'}
        snapshot = {'census': 'complete-roster', 'complete': True, 'blocked_files': [],
                    'workers': {WORKER: worker}}
        order = self.pool('schedule', event='original-send', **snapshot)
        self.assertEqual((order['status'], order['job'], order['worker']), ('SEND_ONCE', 'first', WORKER))
        token = {'job': order['job'], 'reservation': order['reservation']}
        self.assertEqual(self.pool('observe', **token, outcome='error', readback='send-error')['status'],
                         'RECONCILE')
        self.assertEqual(self.pool('observe', **token, outcome='queued', worker=WORKER,
                                   readback='queued-readback', queue_item='original-queue-item')['status'],
                         'RECONCILE')
        self.assertEqual(self.pool('observe', **token, outcome='started', worker=WORKER,
                                   readback='started-readback', queue_item='original-queue-item',
                                   marker=order['marker'], receipt='fco_first', turn=TURN,
                                   first_action='exec-first', started_at='2026-11-25T00:00:00Z')['status'],
                         'STARTED')
        self.assertEqual(self.pool('report', **token, worker=WORKER, turn=TURN, evidence='first-report',
                                   subagents=[], outcome='PASS')['status'], 'REPORTED')
        worker.update(last_pool_turn=TURN, readback='first-terminal')
        before = self.pool('inspect')
        record = self.project / '_boosterAI' / 'dispatcher.sqlite3'
        original = record.read_bytes()
        audit = {**token, 'auditor': 'independent-child', 'integrated_revision': 'checked-revision'}
        aliases = ('original-queue-item', 'queued-readback', 'started-readback', 'send-error', 'original-send')
        verdicts = [self.pool('accept', HOST, **audit, audit_evidence=item)['status'] for item in aliases]
        next_order = self.pool('schedule', event='before-real-audit', **snapshot)
        self.assertEqual((verdicts, next_order['status']),
                         (['RECONCILE'] * len(aliases), 'WAIT'))
        self.assertEqual(self.pool('inspect'), before)
        self.assertEqual(record.read_bytes(), original)

        self.assertEqual(self.pool('accept', HOST, **audit, audit_evidence='separate-verifier')['status'],
                         'ACCEPTED')
        next_order = self.pool('schedule', event='first-report', **snapshot)
        self.assertEqual((next_order['status'], next_order['job'], next_order['worker']),
                         ('SEND_ONCE', 'dependent', WORKER))
        after = record.read_bytes()
        self.assertEqual(self.pool('schedule', event='first-report', **snapshot),
                         {'status': 'RECONCILE', 'job': 'dependent'})
        self.assertEqual(record.read_bytes(), after)

    def test_pool_keeps_worker_reports_and_independent_review_distinct_across_jobs(self):
        start = {**self.reserve_second_pool_start(dependent=True), 'receipt': 'fco_second'}
        self.assertEqual(self.pool('observe', **start)['status'], 'STARTED')
        first = self.pool('inspect')['jobs'][0]
        first_order = {'job': first['job'], 'reservation': first['token']}
        second_order = {key: start[key] for key in ('job', 'reservation')}
        audit = {'auditor': 'independent-reviewer', 'integrated_revision': 'exact-revision'}

        def report(order, worker, turn, evidence):
            return self.pool('report', **order, worker=worker, turn=turn, evidence=evidence,
                             outcome='PASS', subagents=[])['status']

        self.assertEqual(report(first_order, WORKER, TURN, 'first-worker-report'), 'REPORTED')
        self.assertEqual(self.pool('accept', HOST, **first_order, **audit,
                                   audit_evidence='independent-review')['status'], 'ACCEPTED')
        record = self.project / '_boosterAI' / 'dispatcher.sqlite3'
        before = self.pool('inspect')
        original = record.read_bytes()
        self.assertEqual(report(second_order, start['worker'], start['turn'], 'independent-review'), 'RECONCILE')
        self.assertEqual(self.pool('inspect'), before)
        self.assertEqual(record.read_bytes(), original)

        self.assertEqual(report(second_order, start['worker'], start['turn'], 'second-worker-report'), 'REPORTED')
        before = self.pool('inspect')
        original = record.read_bytes()
        self.assertEqual(self.pool('accept', HOST, **second_order, **audit,
                                   audit_evidence='first-worker-report')['status'], 'RECONCILE')
        snapshot = {'census': 'desktop-roster', 'complete': True, 'blocked_files': [], 'workers': {
            worker: {'state': 'idle', 'eligible': ['dependent'], 'readback': terminal, 'last_pool_turn': turn}
            for worker, turn, terminal in ((WORKER, TURN, 'first-terminal'),
                                           (start['worker'], start['turn'], 'second-terminal'))}}
        self.assertEqual(self.pool('schedule', event='before-review', **snapshot)['status'], 'WAIT')
        self.assertEqual(self.pool('inspect'), before)
        self.assertEqual(record.read_bytes(), original)

        self.assertEqual(self.pool('accept', HOST, **second_order, **audit,
                                   audit_evidence='independent-review')['status'], 'ACCEPTED')
        release = self.pool('schedule', event='after-review', **snapshot)
        self.assertEqual((release['status'], release['job']), ('SEND_ONCE', 'dependent'))
        released = record.read_bytes()
        self.assertEqual(self.pool('schedule', event='after-review', **snapshot),
                         {'status': 'RECONCILE', 'job': 'dependent'})
        self.assertEqual(record.read_bytes(), released)

    def test_pool_holds_cross_job_transport_used_as_review(self):
        start = {**self.reserve_second_pool_start(dependent=True), 'receipt': 'fco_second'}
        self.assertEqual(self.pool('observe', **start)['status'], 'STARTED')
        token = {key: start[key] for key in ('job', 'reservation')}
        self.assertEqual(self.pool('report', **token, worker=start['worker'], turn=start['turn'],
                                   evidence='second-report', outcome='PASS', subagents=[])['status'],
                         'REPORTED')
        census = {'census': 'desktop-roster', 'complete': True, 'blocked_files': [], 'workers': {
            WORKER: {'state': 'active', 'turn': TURN, 'last_pool_turn': TURN, 'eligible': []},
            WRONG_WORKER: {'state': 'idle', 'readback': 'second-terminal',
                           'last_pool_turn': start['turn'], 'eligible': ['dependent']}}}
        audit = {**token, 'auditor': 'independent-reviewer', 'integrated_revision': 'exact-revision'}
        record = self.project / '_boosterAI' / 'dispatcher.sqlite3'
        original = record.read_bytes()
        aliases = ('fco_first', 'first-start', 'exec-first', TURN)
        self.assertEqual([self.pool('accept', HOST, **audit, audit_evidence=item)['status']
                          for item in aliases], ['RECONCILE'] * len(aliases))
        self.assertEqual(self.pool('schedule', event='before-independent-review', **census)['status'], 'WAIT')
        self.assertEqual(record.read_bytes(), original)

        # The same saved alias from an older runtime holds dependents without rewriting the ledger.
        with closing(sqlite3.connect(record)) as database, database:
            legacy = {'auditor': audit['auditor'], 'revision': audit['integrated_revision'],
                      'evidence': 'first-start'}
            database.execute("UPDATE pool_jobs SET state = 'ACCEPTED', audit = ? WHERE job = 'second'",
                             (json.dumps(legacy),))
        historical = record.read_bytes()
        self.assertEqual(self.pool('inspect')['held_acceptances'], ['second'])
        self.assertEqual(self.pool('schedule', event='after-restart-before-review', **census)['status'], 'WAIT')
        self.assertEqual(record.read_bytes(), historical)
        self.assertEqual(self.pool('reconcile-review', HOST, **token, turn=start['turn'],
                                   previous_audit='first-start', readback='second-effect-readback',
                                   auditor='fresh-child', audit_evidence='new-independent-review',
                                   integrated_revision='exact-revision')['status'], 'ACCEPTED')
        order = self.pool('schedule', event='after-independent-review', **census)
        self.assertEqual((order['status'], order['job'], order['worker']),
                         ('SEND_ONCE', 'dependent', WRONG_WORKER))
        after_order = record.read_bytes()
        self.assertEqual(self.pool('observe', job=order['job'], reservation=order['reservation'],
                                   outcome='error', readback='new-independent-review')['status'], 'RECONCILE')
        self.assertEqual(self.pool('schedule', event='after-independent-review', **census),
                         {'status': 'RECONCILE', 'job': 'dependent'})
        self.assertEqual(record.read_bytes(), after_order)

    def capacity_with_held_review(self, *, include_inflight=False):
        jobs = [('first', []), ('prior', []), ('inherited', ['prior']), ('dependent', ['inherited'])]
        if include_inflight:
            jobs.append(('inflight', ['inherited']))
        self.plan_pool_jobs([WORKER], jobs, 'historical-audit-collision')
        worker = {'state': 'idle', 'eligible': [job for job, _ in jobs], 'readback': 'initial-idle'}
        snapshot = {'census': 'desktop-roster', 'complete': True, 'blocked_files': [],
                    'workers': {WORKER: worker}}
        for number, job in enumerate(('first', 'prior', 'inherited'), 1):
            turn = f'20000000-0000-4000-8000-{number:012d}'
            order = self.pool('schedule', event='order-' + job, **snapshot)
            self.assertEqual((order['status'], order['job']), ('SEND_ONCE', job))
            token = {'job': job, 'reservation': order['reservation']}
            self.assertEqual(self.pool('observe', **token, outcome='started', worker=WORKER, turn=turn,
                                       marker=order['marker'], readback='start-' + job, receipt='receipt-' + job,
                                       first_action='action-' + job, queue_item='queue-' + job,
                                       started_at=f'2026-11-25T00:00:0{number}Z'
                                       )['status'], 'STARTED')
            self.assertEqual(self.pool('report', **token, worker=WORKER, turn=turn,
                                       evidence='report-' + job, outcome='PASS', subagents=[])['status'],
                             'REPORTED')
            self.assertEqual(self.pool('accept', HOST, **token, auditor='reviewer',
                                       audit_evidence='audit-' + job, integrated_revision='original'
                                       )['status'], 'ACCEPTED')
            worker.update(last_pool_turn=turn, readback='terminal-' + job)

        if include_inflight:
            turn = '20000000-0000-4000-8000-000000000004'
            eligible = worker['eligible']
            worker['eligible'] = ['inflight']
            order = self.pool('schedule', event='inflight-order', **snapshot)
            self.assertEqual((order['status'], order['job']), ('SEND_ONCE', 'inflight'))
            token = {'job': 'inflight', 'reservation': order['reservation']}
            self.assertEqual(self.pool('observe', **token, outcome='started', worker=WORKER, turn=turn,
                                       marker=order['marker'], readback='inflight-start', receipt='inflight-receipt',
                                       first_action='inflight-action', started_at='2026-11-25T00:00:04Z')['status'],
                             'STARTED')
            self.assertEqual(self.pool('report', **token, worker=WORKER, turn=turn,
                                       evidence='inflight-report', outcome='PASS', subagents=[])['status'],
                             'REPORTED')
            worker.update(last_pool_turn=turn, readback='inflight-terminal', eligible=eligible)

        worker.update(state='active', turn='20000000-0000-4000-8000-000000000009')
        capacity = self.pool('schedule', event='before-upgrade', **snapshot)
        self.assertEqual((capacity['status'], capacity['job']), ('CAPACITY', 'dependent'))
        self.plan_pool_jobs([WORKER], jobs + [('independent', [])], 'later-independent-card')
        worker['eligible'].append('independent')
        record = self.project / '_boosterAI' / 'dispatcher.sqlite3'
        with closing(sqlite3.connect(record)) as database, database:
            # An older release could accept a different worker's report as this audit.
            audit, = database.execute("SELECT audit FROM pool_jobs WHERE job = 'prior'").fetchone()
            legacy_audit = {**json.loads(audit), 'evidence': 'report-first'}
            database.execute("UPDATE pool_jobs SET audit = ? WHERE job = 'prior'", (json.dumps(legacy_audit),))
        return capacity, snapshot, record

    def test_pool_holds_legacy_aliased_reviews_without_rewriting_history(self):
        capacity, snapshot, record = self.capacity_with_held_review()
        worker = snapshot['workers'][WORKER]
        persisted = record.read_bytes()
        before = self.pool('inspect')
        self.assertEqual(before.get('held_acceptances'), ['inherited', 'prior'])
        self.assertEqual(record.read_bytes(), persisted)

        reservation = {'job': capacity['job'], 'reservation': capacity['reservation']}
        self.assertEqual(self.pool('claim-create', HOST, **reservation, **snapshot, create_available=True),
                         {'status': 'RECONCILE', 'job': 'dependent'})
        worker.update(state='idle')
        worker.pop('turn')
        self.assertEqual(self.pool('claim-create', DISPATCHER, **reservation, **snapshot, create_available=False),
                         {'status': 'RECONCILE', 'job': 'dependent'})
        self.assertEqual(self.pool('inspect'), before)
        self.assertEqual(record.read_bytes(), persisted)

        other = self.pool('schedule', event='different-ready-job', **snapshot)
        self.assertEqual((other['status'], other['job']), ('SEND_ONCE', 'independent'))
        after = self.pool('inspect')
        self.assertEqual(after['jobs'][:4], before['jobs'][:4])
        self.assertEqual(after['held_acceptances'], ['inherited', 'prior'])

    def test_owner_closes_exact_held_capacity_without_claiming_or_replaying_it(self):
        capacity, snapshot, record = self.capacity_with_held_review()
        reservation = {'job': capacity['job'], 'reservation': capacity['reservation']}
        closure = {**reservation, 'marker': capacity['marker'], 'event': 'before-upgrade',
                   'disposition': 'unclaimed-capacity', 'readback': 'matched-original-unclaimed'}
        original = record.read_bytes()
        self.assertEqual(self.pool('schedule', event='independent-ready', **snapshot),
                         {'status': 'RECONCILE', 'job': 'dependent'})
        self.assertEqual(self.pool('close-unstarted', **closure)['status'], 'RECONCILE')
        for wrong in ({'event': 'order-prior'}, {'event': 'independent-ready'}, {'readback': 'before-upgrade'},
                      {'marker': 'another-marker'}, {'attempt': 'real-host-attempt'},
                      {'worker': WORKER}, {'queue_item': 'original-queue-item'}):
            with self.subTest(wrong=wrong):
                self.assertEqual(self.pool('close-unstarted', HOST, **{**closure, **wrong})['status'],
                                 'RECONCILE')
                self.assertEqual(record.read_bytes(), original)

        self.assertEqual(self.pool('close-unstarted', HOST, **closure),
                         {'status': 'NO_EFFECT', 'job': 'dependent'})
        closed = self.pool('inspect')
        retired = next(job for job in closed['jobs'] if job['job'] == 'dependent')
        self.assertEqual((retired['state'], retired['token'], retired['creator'], retired['turn']),
                         ('NO_EFFECT', capacity['reservation'], None, None))
        self.assertEqual(json.loads(retired['observation'])['no_effect'],
                         {'disposition': 'unclaimed-capacity', 'event': 'before-upgrade', 'attempt': None,
                          'readback': 'matched-original-unclaimed'})
        terminal = record.read_bytes()
        self.assertEqual(self.pool('close-unstarted', HOST, **closure)['status'], 'RECONCILE')
        self.assertEqual(self.pool('schedule', event='before-upgrade', **snapshot),
                         {'status': 'RECONCILE', 'job': 'dependent'})
        self.assertEqual(self.pool('claim-create', HOST, **reservation, **snapshot, create_available=True),
                         {'status': 'RECONCILE', 'job': 'dependent'})
        self.assertEqual(record.read_bytes(), terminal)

        other = self.pool('schedule', event='independent-ready', **snapshot)
        self.assertEqual((other['status'], other['job']), ('CAPACITY', 'independent'))
        token = {'job': other['job'], 'reservation': other['reservation']}
        unrelated = {**token, 'marker': other['marker'], 'event': 'independent-ready',
                     'disposition': 'unclaimed-capacity', 'readback': 'unrelated-capacity-readback'}
        self.assertEqual(self.pool('close-unstarted', HOST, **unrelated)['status'], 'RECONCILE')
        self.assertEqual(self.pool('claim-create', HOST, **token, **snapshot, create_available=True)['status'],
                         'CREATE_ONCE')
        self.assertEqual(self.pool('close-unstarted', HOST, **unrelated)['status'], 'RECONCILE')
        self.assertEqual(self.pool('claim-create', HOST, **token, **snapshot, create_available=True)['status'],
                         'RECONCILE')
        self.assertEqual(self.pool('schedule', event='independent-ready', **snapshot),
                         {'status': 'RECONCILE', 'job': 'independent'})
        start_failure = {**token, 'marker': other['marker'], 'attempt': 'independent-create-attempt',
                         'disposition': 'rejected-before-dispatch', 'readback': 'confirmed-no-worker'}
        self.assertEqual(self.pool('close-unstarted', HOST, **start_failure)['status'], 'NO_EFFECT')
        self.assertEqual(self.pool('inspect')['held_acceptances'], closed['held_acceptances'])
        self.assertEqual(self.run_entry('hook', event=self.event(name='Interrupt', session=HOST)), {})
        stopped = record.read_bytes()
        self.assertEqual(self.pool('schedule', event='stopped-scope', **snapshot)['status'], 'STOPPED')
        self.assertEqual(self.pool('claim-create', HOST, **token, **snapshot, create_available=True)['status'],
                         'STOPPED')
        self.assertEqual(record.read_bytes(), stopped)

    def test_owner_reconciles_held_reviews_without_redispatching_accepted_jobs(self):
        capacity, snapshot, record = self.capacity_with_held_review(include_inflight=True)
        before = self.pool('inspect')
        jobs = {job['job']: job for job in before['jobs']}

        def review(job):
            saved = jobs[job]
            return {'job': job, 'reservation': saved['token'], 'turn': saved['turn'],
                    'previous_audit': json.loads(saved['audit'])['evidence'],
                    'auditor': 'fresh-reviewer', 'audit_evidence': 'new-review-' + job,
                    'integrated_revision': 'reviewed-revision', 'readback': 'original-effect-' + job}

        root = review('prior')
        descendant = review('inherited')
        original = record.read_bytes()
        with closing(sqlite3.connect(record.as_uri() + '?mode=ro', uri=True)) as database:
            self.assertEqual(database.execute('PRAGMA user_version').fetchone(), (2,))
        self.assertEqual(self.pool('accept', HOST, **root)['status'], 'RECONCILE')
        self.assertEqual(self.pool('reconcile-review', **root)['status'], 'RECONCILE')
        for invalid in ({'previous_audit': 'unrelated'}, {'turn': jobs['first']['turn']},
                        {'auditor': WORKER}, {'audit_evidence': 'audit-first'},
                        {'audit_evidence': 'report-first'}, {'readback': root['audit_evidence']},
                        {'readback': jobs['prior']['receipt']}, {'readback': jobs['prior']['first_action']},
                        {'readback': 'start-prior'}, {'readback': 'queue-prior'},
                        {'readback': 'order-prior'},
                        {'readback': jobs['first']['receipt']}, {'readback': jobs['first']['first_action']},
                        {'readback': jobs['first']['turn']}, {'readback': 'start-first'},
                        {'readback': 'queue-first'}, {'readback': 'report-inherited'}):
            with self.subTest(invalid=invalid):
                self.assertEqual(self.pool('reconcile-review', HOST, **{**root, **invalid})['status'],
                                 'RECONCILE')
                self.assertEqual(record.read_bytes(), original)
        self.assertEqual(self.pool('reconcile-review', HOST, **descendant)['status'], 'RECONCILE')
        self.assertEqual(record.read_bytes(), original)

        self.assertEqual(self.pool('reconcile-review', HOST, **root), {'status': 'ACCEPTED', 'job': 'prior'})
        with closing(sqlite3.connect(record.as_uri() + '?mode=ro', uri=True)) as database:
            self.assertEqual(database.execute('PRAGMA user_version').fetchone(), (4,))
        self.assertEqual(self.run_entry('status')['pool_owner'], HOST)
        ancestor_fixed = self.pool('inspect')
        self.assertEqual(ancestor_fixed['held_acceptances'], ['inherited'])
        self.assertEqual(ancestor_fixed['jobs'][0], jobs['first'])
        self.assertEqual(ancestor_fixed['jobs'][1],
                         {**jobs['prior'], 'audit': ancestor_fixed['jobs'][1]['audit']})
        self.assertEqual(ancestor_fixed['jobs'][2], {**jobs['inherited'], 'state': 'REVIEW_REQUIRED'})
        self.assertEqual(ancestor_fixed['review_history'], [
            {'job': 'prior', 'previous_audit': jobs['prior']['audit'],
             'replacement': root['audit_evidence'], 'readback': root['readback']}])
        claim = {'job': capacity['job'], 'reservation': capacity['reservation']}
        guarded = record.read_bytes()
        self.assertEqual(self.pool('reconcile-review', HOST, **root)['status'], 'RECONCILE')
        self.assertEqual(self.pool('claim-create', HOST, **claim, **snapshot, create_available=True)['status'],
                         'RECONCILE')
        inflight = {'job': 'inflight', 'reservation': jobs['inflight']['token'], 'auditor': 'fresh-reviewer',
                    'audit_evidence': 'inflight-current-review', 'integrated_revision': 'reviewed-revision'}
        self.assertEqual(self.pool('accept', HOST, **inflight)['status'], 'RECONCILE')
        self.assertEqual(record.read_bytes(), guarded)

        self.assertEqual(self.pool('reconcile-review', HOST, **descendant),
                         {'status': 'ACCEPTED', 'job': 'inherited'})
        resumed = self.pool('inspect')
        self.assertNotIn('held_acceptances', resumed)
        self.assertEqual(resumed['jobs'][2], {**jobs['inherited'], 'audit': resumed['jobs'][2]['audit']})
        self.assertEqual(resumed['review_history'][1],
                         {'job': 'inherited', 'previous_audit': jobs['inherited']['audit'],
                          'replacement': descendant['audit_evidence'], 'readback': descendant['readback']})
        self.assertEqual(self.pool('accept', HOST, **inflight)['status'], 'ACCEPTED')
        self.assertEqual(self.reserve()['status'], 'RECONCILE')
        self.assertEqual(self.pool('claim-create', HOST, **claim, **snapshot, create_available=True)['status'],
                         'CREATE_ONCE')
        self.assertEqual(self.pool('claim-create', HOST, **claim, **snapshot, create_available=True)['status'],
                         'RECONCILE')
        self.assertEqual(self.run_entry('hook', event=self.event(name='Interrupt', session=WORKER)), {})
        self.assertEqual(self.pool('inspect')['workers'], [{'thread': WORKER, 'stopped': 1}])
        self.assertEqual(self.run_entry('hook', event=self.event(name='Interrupt', session=HOST)), {})
        self.assertEqual(self.pool('schedule', event='after-stop', **snapshot)['status'], 'STOPPED')

    def test_pool_holds_saved_review_that_reused_its_own_order_for_effects(self):
        capacity, snapshot, record = self.capacity_with_held_review()
        before = self.pool('inspect')
        jobs = {row['job']: row for row in before['jobs']}
        prior = jobs['prior']
        review = {'job': 'prior', 'reservation': prior['token'], 'turn': prior['turn'],
                  'previous_audit': 'report-first', 'auditor': 'separate-reviewer',
                  'audit_evidence': 'replacement-audit', 'integrated_revision': 'original',
                  'readback': 'separate-effect'}
        self.assertEqual(self.pool('reconcile-review', HOST, **review)['status'], 'ACCEPTED')
        with closing(sqlite3.connect(record)) as database, database:
            # Before this guard the ordinary review entry stored the original order as readback.
            database.execute("UPDATE pool_review_history SET readback = ? WHERE job = ?",
                             ('order-prior', 'prior'))
        persisted = record.read_bytes()
        held = self.pool('inspect')
        self.assertEqual(held['held_review_order_aliases'], ['prior'])
        self.assertFalse(held['historical_review_order_protected'])
        self.assertEqual(held['held_acceptances'], ['inherited', 'prior'])
        self.assertEqual(record.read_bytes(), persisted)

        self.assertEqual(self.pool('protect-history', HOST), {'status': 'PROTECTED'})
        self.assertEqual(self.pool('inspect'), {**held, 'historical_review_order_protected': True})
        with closing(sqlite3.connect(record.as_uri() + '?mode=ro', uri=True)) as database:
            self.assertEqual(database.execute('PRAGMA user_version').fetchone(), (21,))
        protected = record.read_bytes()
        reservation = {'job': 'dependent', 'reservation': capacity['reservation']}
        self.assertEqual(self.pool('claim-create', HOST, **reservation, **snapshot,
                                   create_available=True)['status'], 'RECONCILE')
        self.assertEqual(record.read_bytes(), protected)
        review.update(previous_audit='replacement-audit', audit_evidence='current-audit',
                      auditor='current-reviewer')
        self.assertEqual(self.pool('reconcile-review', HOST, **{**review, 'readback': 'order-prior'}),
                         {'status': 'RECONCILE'})
        self.assertEqual(record.read_bytes(), protected)
        review['readback'] = 'current-effect'
        self.assertEqual(self.pool('reconcile-review', HOST, **review),
                         {'status': 'ACCEPTED', 'job': 'prior'})

        fixed = self.pool('inspect')
        self.assertNotIn('held_review_order_aliases', fixed)
        self.assertEqual(fixed['held_acceptances'], ['inherited'])
        self.assertEqual(fixed['review_history'][:-1], held['review_history'])
        self.assertEqual(fixed['review_history'][-1]['readback'], 'current-effect')
        self.assertEqual(self.pool('claim-create', HOST, **reservation, **snapshot,
                                   create_available=True)['status'], 'RECONCILE')

    def test_pool_holds_a_legacy_reconciliation_that_reused_start_evidence(self):
        capacity, snapshot, record = self.capacity_with_held_review()
        prior = self.pool('inspect')['jobs'][1]
        review = {'job': 'prior', 'reservation': prior['token'], 'turn': prior['turn'],
                  'previous_audit': json.loads(prior['audit'])['evidence'],
                  'auditor': 'first-owner-reviewer', 'audit_evidence': 'replacement-review',
                  'integrated_revision': 'replacement-revision', 'readback': 'original-effect'}
        self.assertEqual(self.pool('reconcile-review', HOST, **review)['status'], 'ACCEPTED')
        with closing(sqlite3.connect(record)) as database, database:
            # Schema 3 accepted the original start action as an effect readback.
            database.execute("UPDATE pool_review_history SET readback = ? WHERE job = 'prior'",
                             (prior['first_action'],))
            database.execute('PRAGMA user_version = 3')
        original = record.read_bytes()
        held = self.pool('inspect')
        self.assertEqual(held['held_acceptances'], ['inherited', 'prior'])
        self.assertEqual(self.pool('claim-create', HOST, job=capacity['job'],
                                   reservation=capacity['reservation'], **snapshot, create_available=True)['status'],
                         'RECONCILE')
        self.assertEqual(record.read_bytes(), original)
        idle_worker = {**snapshot['workers'][WORKER], 'state': 'idle', 'readback': 'verified-idle-during-hold'}
        idle = {**snapshot, 'workers': {WORKER: idle_worker}}
        unrelated = self.pool('schedule', event='independent-during-held-repair', **idle)
        self.assertEqual((unrelated['status'], unrelated['job']), ('SEND_ONCE', 'independent'))
        for readback in ('unrelated-error', 'unrelated-error-recheck'):
            self.assertEqual(self.pool('observe', job=unrelated['job'], reservation=unrelated['reservation'],
                                       outcome='error', readback=readback)['status'], 'RECONCILE')
        repair = {**review, 'previous_audit': review['audit_evidence'], 'audit_evidence': 'second-review',
                  'readback': 'confirmed-original-effect'}
        self.assertEqual(self.pool('reconcile-review', HOST, **repair), {'status': 'ACCEPTED', 'job': 'prior'})
        repaired = self.pool('inspect')
        self.assertEqual(repaired['held_acceptances'], ['inherited'])
        self.assertEqual(repaired['jobs'][1], {**held['jobs'][1], 'audit': repaired['jobs'][1]['audit']})
        self.assertEqual(repaired['review_history'][0], held['review_history'][0])
        self.assertEqual(repaired['review_history'][1]['readback'], repair['readback'])
        with closing(sqlite3.connect(record.as_uri() + '?mode=ro', uri=True)) as database:
            self.assertEqual(database.execute('PRAGMA user_version').fetchone(), (5,))

    def test_pool_holds_legacy_reconciliation_using_another_jobs_readback(self):
        capacity, snapshot, record = self.capacity_with_held_review()
        prior = self.pool('inspect')['jobs'][1]
        review = {'job': 'prior', 'reservation': prior['token'], 'turn': prior['turn'],
                  'previous_audit': json.loads(prior['audit'])['evidence'], 'auditor': 'prior-reviewer',
                  'audit_evidence': 'replacement-review', 'integrated_revision': 'target-revision',
                  'readback': 'distinct-previous-effect'}
        self.assertEqual(self.pool('reconcile-review', HOST, **review)['status'], 'ACCEPTED')
        with closing(sqlite3.connect(record)) as database, database:
            # The previous helper accepted a different job's host readback here.
            database.execute("UPDATE pool_review_history SET readback = 'start-first' WHERE job = 'prior'")
        original = record.read_bytes()
        held = self.pool('inspect')
        self.assertEqual(held['held_acceptances'], ['inherited', 'prior'])
        claim = {'job': capacity['job'], 'reservation': capacity['reservation']}
        self.assertEqual(self.pool('claim-create', HOST, **claim, **snapshot, create_available=True),
                         {'status': 'RECONCILE', 'job': 'dependent'})
        self.assertEqual(record.read_bytes(), original)

        repair = {**review, 'previous_audit': review['audit_evidence'], 'audit_evidence': 'new-review',
                  'auditor': 'independent-repair-reviewer', 'readback': 'verified-original-effect'}
        self.assertEqual(self.pool('reconcile-review', HOST, **repair), {'status': 'ACCEPTED', 'job': 'prior'})
        repaired = self.pool('inspect')
        self.assertEqual(repaired['held_acceptances'], ['inherited'])
        self.assertEqual(repaired['jobs'][0], held['jobs'][0])
        self.assertEqual(repaired['jobs'][1], {**held['jobs'][1], 'audit': repaired['jobs'][1]['audit']})
        self.assertEqual(repaired['review_history'][0], held['review_history'][0])
        repaired_bytes = record.read_bytes()
        self.assertEqual(self.pool('reconcile-review', HOST, **repair)['status'], 'RECONCILE')
        self.assertEqual(record.read_bytes(), repaired_bytes)

    def test_pool_protects_accepted_effect_readback_from_later_transport(self):
        _, snapshot, record = self.capacity_with_held_review()
        prior = self.pool('inspect')['jobs'][1]
        effect = '30000000-0000-4000-8000-000000000009'
        review = {'job': 'prior', 'reservation': prior['token'], 'turn': prior['turn'],
                  'previous_audit': json.loads(prior['audit'])['evidence'], 'auditor': 'fresh-reviewer',
                  'readback': effect, 'audit_evidence': 'verified-replacement-audit',
                  'integrated_revision': 'verified-revision'}
        self.assertEqual(self.pool('reconcile-review', HOST, **review)['status'], 'ACCEPTED')
        worker = snapshot['workers'][WORKER]
        worker.update(state='idle', eligible=['independent'], readback='idle-after-review')
        independent = self.pool('schedule', event='independent-event', **snapshot)
        self.assertEqual((independent['status'], independent['job']), ('SEND_ONCE', 'independent'))
        order = {'job': 'independent', 'reservation': independent['reservation']}
        started = {**order, 'worker': WORKER, 'marker': independent['marker'], 'outcome': 'started',
                   'readback': 'original-start-check', 'receipt': 'original-delivery',
                   'turn': '30000000-0000-4000-8000-000000000010',
                   'first_action': 'original-work', 'started_at': '2026-11-25T00:00:10Z'}
        closure = {**order, 'worker': WORKER, 'marker': independent['marker'], 'readback': 'no-start-check',
                   'attempt': 'original-attempt', 'disposition': 'rejected-before-dispatch'}
        initial = self.pool('inspect')
        self.assertEqual(initial['held_acceptances'], ['inherited'])
        original = record.read_bytes()
        for operation, actor, request in (
                ('observe', DISPATCHER, {**order, 'outcome': 'error', 'readback': effect}),
                ('observe', DISPATCHER, {**order, 'worker': WORKER, 'outcome': 'queued',
                                         'readback': 'original-queue-check', 'queue_item': effect}),
                ('observe', DISPATCHER, {**started, 'receipt': effect}),
                ('observe', DISPATCHER, {**started, 'turn': effect}),
                ('close-unstarted', HOST, {**closure, 'readback': effect}),
                ('close-unstarted', HOST, {**closure, 'attempt': effect})):
            self.assertEqual(self.pool(operation, actor, **request)['status'], 'RECONCILE')
            self.assertEqual(record.read_bytes(), original)
        self.assertEqual(self.pool('inspect'), initial)

        self.assertEqual(self.pool('observe', **order, outcome='error', readback='real-error-check')['status'],
                         'RECONCILE')
        observed = self.pool('inspect')
        self.assertEqual(observed['held_acceptances'], ['inherited'])
        self.assertEqual(self.pool('close-unstarted', HOST, **closure)['status'], 'NO_EFFECT')
        terminal = record.read_bytes()
        self.assertEqual(self.pool('close-unstarted', HOST, **closure)['status'], 'RECONCILE')
        self.assertEqual(record.read_bytes(), terminal)
        self.assertEqual(self.pool('inspect')['held_acceptances'], ['inherited'])

    def test_pool_observes_original_queue_with_a_legacy_audit_alias(self):
        _, snapshot, record = self.capacity_with_held_review()
        self.plan_pool_jobs([WORKER, WRONG_WORKER], [
            ('first', []), ('prior', []), ('inherited', ['prior']), ('dependent', ['inherited']),
            ('independent', []), ('other', [])], 'add-one-worker-and-job')
        worker = snapshot['workers'][WORKER]
        worker.update(state='idle', eligible=['independent'], readback='original-idle')
        snapshot['workers'][WRONG_WORKER] = {'state': 'idle', 'eligible': ['other'], 'readback': 'other-idle'}
        independent = self.pool('schedule', event='independent-order', **snapshot)
        self.assertEqual((independent['status'], independent['job']), ('SEND_ONCE', 'independent'))
        order = {'job': 'independent', 'reservation': independent['reservation'], 'worker': WORKER}
        self.assertEqual(self.pool('observe', **order, outcome='queued', readback='original-queue-check',
                                   queue_item='original-queue-item')['status'], 'RECONCILE')
        prior = self.pool('inspect')['jobs'][1]
        self.assertEqual(self.pool('reconcile-review', HOST, job='prior', reservation=prior['token'],
                                   turn=prior['turn'], previous_audit=json.loads(prior['audit'])['evidence'],
                                   auditor='fresh-reviewer', readback='distinct-original-effect',
                                   audit_evidence='new-review', integrated_revision='verified-revision')['status'],
                         'ACCEPTED')
        with closing(sqlite3.connect(record)) as database, database:
            # Earlier releases could attach a previously recorded queue item to a repair review.
            database.execute("UPDATE pool_review_history SET readback = 'original-queue-item' WHERE job = 'prior'")
        other = self.pool('schedule', event='other-order', **snapshot)
        self.assertEqual((other['status'], other['job'], other['worker']), ('SEND_ONCE', 'other', WRONG_WORKER))
        other_order = {'job': 'other', 'reservation': other['reservation']}
        held = self.pool('inspect')
        self.assertEqual(held['held_acceptances'], ['inherited', 'prior'])
        original = record.read_bytes()
        self.assertEqual(self.pool('observe', **other_order, outcome='error', readback='original-queue-item')['status'],
                         'RECONCILE')
        self.assertEqual(record.read_bytes(), original)
        self.assertEqual(self.pool('observe', **other_order, worker=WRONG_WORKER, outcome='queued',
                                   queue_item='original-queue-item', readback='other-queue-check')['status'],
                         'RECONCILE')
        self.assertEqual(record.read_bytes(), original)
        self.assertEqual(self.pool('observe', **other_order, worker=WRONG_WORKER, outcome='started',
                                   marker=other['marker'], receipt='original-queue-item',
                                   turn='30000000-0000-4000-8000-000000000011',
                                   first_action='other-work', readback='other-start-check',
                                   started_at='2026-11-25T00:00:11Z')['status'], 'RECONCILE')
        self.assertEqual(record.read_bytes(), original)
        start = {**order, 'outcome': 'started', 'marker': independent['marker'], 'readback': 'original-start-check',
                 'queue_item': 'original-queue-item', 'receipt': 'original-delivery',
                 'turn': '30000000-0000-4000-8000-000000000010',
                 'first_action': 'original-work', 'started_at': '2026-11-25T00:00:10Z'}
        self.assertEqual(self.pool('observe', **{**start, 'receipt': 'original-queue-item'})['status'],
                         'RECONCILE')
        self.assertEqual(record.read_bytes(), original)
        self.assertEqual(self.pool('observe', **start)['status'], 'STARTED')
        saved = self.pool('inspect')
        self.assertEqual(saved['held_acceptances'], held['held_acceptances'])
        self.assertEqual(saved['review_history'], held['review_history'])
        after = record.read_bytes()
        self.assertEqual(self.pool('observe', **start)['status'], 'RECONCILE')
        self.assertEqual(record.read_bytes(), after)

    def test_pool_requires_latest_started_turn_before_reusing_worker(self):
        self.plan_independent_pool_jobs([WORKER])
        earlier = '10000000-0000-4000-8000-000000000007'
        worker = {'state': 'idle', 'eligible': ['first', 'second'], 'readback': 'idle-prior-to-first'}
        snapshot = {'census': 'prior-desktop-roster', 'complete': True, 'blocked_files': [],
                    'workers': {WORKER: worker}}
        first = self.pool('schedule', event='initial-job', **snapshot)
        self.assertEqual((first['status'], first['job']), ('SEND_ONCE', 'first'))
        token = {'job': first['job'], 'reservation': first['reservation']}
        start = {**token, 'outcome': 'started', 'worker': WORKER, 'marker': first['marker'],
                 'readback': 'turn-started', 'receipt': 'fco_first', 'turn': TURN, 'first_action': 'exec-first'}
        waiting = self.pool('inspect')
        for invalid in ('2026-02-30T00:00:00Z', '2026-11-25T00:00:00+00:00',
                        '\u0662\u0660\u0662\u0666-11-25T00:00:00Z'):
            with self.subTest(started_at=invalid):
                self.assertEqual(self.pool('observe', **start, started_at=invalid)['status'], 'RECONCILE')
                self.assertEqual(self.pool('inspect'), waiting)
        timestamp = '2026-11-25T00:00:00.1Z'
        self.assertEqual(self.pool('observe', **start, started_at=timestamp)['status'], 'STARTED')
        self.assertEqual(self.pool('inspect')['jobs'][0]['started_at'], timestamp)
        self.assertEqual(self.pool('report', **token, outcome='PASS', worker=WORKER, turn=TURN,
                                   evidence='first-body-reported', subagents=[])['status'], 'REPORTED')
        # An existing pool without explicit worker-turn heads uses its stored UTC timestamp.
        path = self.project / '_boosterAI' / 'dispatcher.sqlite3'
        with closing(sqlite3.connect(path)) as database, database:
            database.execute('DROP TABLE pool_worker_turns')
        before = self.pool('inspect')
        self.assertEqual(self.pool('schedule', event='next-job', **snapshot)['status'], 'RECONCILE')
        worker.update(state='idle', last_pool_turn=earlier)
        self.assertEqual(self.pool('schedule', event='next-job', **snapshot)['status'], 'RECONCILE')
        worker.update(state='active', turn=earlier)
        self.assertEqual(self.pool('schedule', event='next-job', **snapshot)['status'], 'RECONCILE')
        self.assertEqual(self.pool('inspect'), before)

        snapshot['census'] = 'matched-desktop-roster'
        worker.update(state='idle', last_pool_turn=TURN, readback='terminal-for-first-turn')
        second = self.pool('schedule', event='next-job', **snapshot)
        self.assertEqual((second['status'], second['job'], second['worker']), ('SEND_ONCE', 'second', WORKER))

    def test_pool_reuses_worker_when_two_started_turns_share_host_timestamp(self):
        self.plan_independent_pool_jobs([WORKER], ('first', 'second', 'third'))
        earlier = '10000000-0000-4000-8000-000000000007'
        worker = {'state': 'idle', 'eligible': ['first', 'second', 'third'], 'readback': 'initial-idle'}
        snapshot = {'census': 'desktop-roster', 'complete': True, 'blocked_files': [],
                    'workers': {WORKER: worker}}
        for job, turn in (('first', earlier), ('second', TURN)):
            order = self.pool('schedule', event=f'event-{job}', **snapshot)
            self.assertEqual((order['status'], order['job'], order['worker']), ('SEND_ONCE', job, WORKER))
            token = {'job': job, 'reservation': order['reservation']}
            start = {**token, 'outcome': 'started', 'worker': WORKER, 'marker': order['marker'],
                     'readback': f'start-{job}', 'receipt': f'fco_{job}', 'turn': turn,
                     'first_action': f'exec-{job}'}
            if job == 'second':
                ledger = self.project / '_boosterAI' / 'dispatcher.sqlite3'
                original = ledger.read_bytes()
                self.assertEqual(self.pool('observe', **start, started_at='2026-11-24T23:59:59.999999Z'),
                                 {'status': 'RECONCILE'})
                self.assertEqual(ledger.read_bytes(), original)
            self.assertEqual(self.pool('observe', **start, started_at='2026-11-25T00:00:00Z')['status'],
                             'STARTED')
            self.assertEqual(self.pool('report', **token, outcome='PASS', worker=WORKER, turn=turn,
                                       evidence=f'report-{job}', subagents=[])['status'], 'REPORTED')
            worker.update(last_pool_turn=turn, readback=f'terminal-{job}')

        before = self.pool('inspect')
        worker.update(last_pool_turn=earlier, readback='outdated-terminal')
        self.assertEqual(self.pool('schedule', event='third-job', **snapshot),
                         {'status': 'RECONCILE', 'job': 'third'})
        self.assertEqual(self.pool('inspect'), before)

        worker.update(last_pool_turn=TURN, readback='latest-terminal')
        third = self.pool('schedule', event='third-job', **snapshot)
        self.assertEqual((third['status'], third['job'], third.get('worker')), ('SEND_ONCE', 'third', WORKER))
        self.assertEqual(self.pool('schedule', event='third-job', **snapshot),
                         {'status': 'RECONCILE', 'job': 'third'})

    def test_pool_holds_historical_worker_head_older_than_a_recorded_start(self):
        first_turn = '10000000-0000-4000-8000-000000000007'
        self.plan_independent_pool_jobs([WORKER, WRONG_WORKER], ('first', 'second', 'third'))
        worker = {'state': 'idle', 'eligible': ['first', 'second', 'third'], 'readback': 'initial-idle'}
        peer = {'state': 'held', 'eligible': []}
        snapshot = {'census': 'desktop-roster', 'complete': True, 'blocked_files': [],
                    'workers': {WORKER: worker, WRONG_WORKER: peer}}
        for job, turn, stamp in (('first', first_turn, '2026-11-25T00:00:00.200Z'),
                                 ('second', TURN, '2026-11-25T00:00:00.201Z')):
            order = self.pool('schedule', event=f'event-{job}', **snapshot)
            self.assertEqual((order['status'], order['job'], order['worker']), ('SEND_ONCE', job, WORKER))
            token = {'job': job, 'reservation': order['reservation']}
            self.assertEqual(self.pool('observe', **token, outcome='started', worker=WORKER,
                                       marker=order['marker'], readback=f'start-{job}',
                                       receipt=f'fco_{job}', turn=turn, first_action=f'exec-{job}',
                                       started_at=stamp)['status'], 'STARTED')
            self.assertEqual(self.pool('report', **token, outcome='PASS', worker=WORKER, turn=turn,
                                       evidence=f'report-{job}', subagents=[])['status'], 'REPORTED')
            worker.update(last_pool_turn=turn, readback=f'terminal-{job}')

        record = self.project / '_boosterAI' / 'dispatcher.sqlite3'
        with closing(sqlite3.connect(record)) as database, database:
            # Model an older helper that advanced the head despite a decreasing timestamp.
            database.execute("UPDATE pool_jobs SET started_at = ? WHERE job = 'second'",
                             ('2026-11-25T00:00:00.199999Z',))
        original = record.read_bytes()
        for turn in (TURN, first_turn):
            with self.subTest(last_pool_turn=turn):
                worker['last_pool_turn'] = turn
                self.assertEqual(self.pool('schedule', event='next-job', **snapshot),
                                 {'status': 'RECONCILE', 'job': 'third'})
                self.assertEqual(record.read_bytes(), original)

        peer.update(state='idle', eligible=['third'], readback='independent-idle')
        order = self.pool('schedule', event='next-job', **snapshot)
        self.assertEqual((order['status'], order['job'], order['worker']), ('SEND_ONCE', 'third', WRONG_WORKER))
        with closing(sqlite3.connect(record)) as database:
            self.assertEqual(database.execute('SELECT turn FROM pool_worker_turns WHERE worker = ?',
                                              (WORKER,)).fetchone(), (TURN,))
            self.assertEqual(database.execute("SELECT started_at FROM pool_jobs WHERE job = 'second'").fetchone(),
                             ('2026-11-25T00:00:00.199999Z',))

    def test_pool_holds_conflicting_active_turn_before_reserving_or_claiming_growth(self):
        older = '10000000-0000-4000-8000-000000000007'
        unrelated = '10000000-0000-4000-8000-000000000008'
        independent = '10000000-0000-4000-8000-000000000009'
        self.plan_independent_pool_jobs([WORKER, WRONG_WORKER, independent],
                                        ('first', 'second', 'third', 'unrelated-job'))
        worker = {'state': 'idle', 'eligible': ['first', 'second', 'third'], 'readback': 'initial-idle'}
        peer = {'state': 'held', 'eligible': []}
        independent_worker = {'state': 'held', 'eligible': ['unrelated-job']}
        snapshot = {'census': 'desktop-roster', 'complete': True, 'blocked_files': [],
                    'workers': {WORKER: worker, WRONG_WORKER: peer, independent: independent_worker}}
        for index, (job, turn) in enumerate((('first', older), ('second', TURN))):
            order = self.pool('schedule', event=f'initial-job-{index}', **snapshot)
            self.assertEqual((order['status'], order['job'], order['worker']), ('SEND_ONCE', job, WORKER))
            token = {'job': job, 'reservation': order['reservation']}
            self.assertEqual(self.pool('observe', **token, outcome='started', worker=WORKER,
                                       marker=order['marker'], readback=f'turn-started-{index}',
                                       receipt=f'fco_{index}', turn=turn, first_action=f'exec-{index}',
                                       started_at=f'2026-11-25T00:00:0{index}Z')['status'], 'STARTED')
            self.assertEqual(self.pool('report', **token, outcome='PASS', worker=WORKER, turn=turn,
                                       evidence=f'worker-report-{index}', subagents=[])['status'], 'REPORTED')
            worker.update(last_pool_turn=turn, readback=f'terminal-{index}')

        record = self.project / '_boosterAI' / 'dispatcher.sqlite3'
        queued = record.read_bytes()
        worker.update(state='active', turn=older)
        self.assertEqual(self.pool('schedule', event='next-job', **snapshot),
                         {'status': 'RECONCILE', 'job': 'third'})
        self.assertEqual(record.read_bytes(), queued)

        worker['turn'] = unrelated
        peer.update(state='active', turn=unrelated, eligible=['third'])
        snapshot['census'] = 'duplicate-unrecorded-active-turn'
        self.assertEqual(self.pool('schedule', event='next-job', **snapshot),
                         {'status': 'RECONCILE', 'job': 'third'})
        self.assertEqual(record.read_bytes(), queued)

        peer.update(state='held', eligible=[])
        snapshot['census'] = 'non-pool-turn-census'
        growth = self.pool('schedule', event='next-job', **snapshot)
        self.assertEqual((growth['status'], growth['job']), ('CAPACITY', 'third'))
        pending = record.read_bytes()
        claim = {'job': growth['job'], 'reservation': growth['reservation'], 'create_available': True}
        worker['turn'] = older
        snapshot['census'] = 'older-active-turn-census'
        self.assertEqual(self.pool('claim-create', HOST, **claim, **snapshot),
                         {'status': 'RECONCILE', 'job': 'third'})
        self.assertEqual(record.read_bytes(), pending)

        worker['turn'] = unrelated
        peer.update(state='active', turn=TURN, eligible=['third'])
        snapshot['census'] = 'cross-worker-turn-census'
        self.assertEqual(self.pool('claim-create', HOST, **claim, **snapshot),
                         {'status': 'RECONCILE', 'job': 'third'})
        self.assertEqual(record.read_bytes(), pending)

        peer.update(state='active', turn=unrelated, eligible=['third'])
        snapshot['census'] = 'duplicate-unrecorded-turn-before-create'
        self.assertEqual(self.pool('claim-create', HOST, **claim, **snapshot),
                         {'status': 'RECONCILE', 'job': 'third'})
        self.assertEqual(record.read_bytes(), pending)

        independent_worker.update(state='idle', readback='independent-idle')
        order = self.pool('schedule', event='independent-event', **snapshot)
        self.assertEqual((order['status'], order['job'], order['worker']),
                         ('SEND_ONCE', 'unrelated-job', independent))
        saved = next(item for item in self.pool('inspect')['jobs'] if item['job'] == 'third')
        self.assertEqual((saved['state'], saved['token'], saved['creator']),
                         ('CAPACITY', growth['reservation'], None))

        worker['turn'] = older
        peer.update(state='idle', readback='peer-idle')
        snapshot['census'] = 'eligible-peer-census'
        self.assertEqual(self.pool('claim-create', HOST, **claim, **snapshot)['status'], 'USE_EXISTING')
        order = self.pool('claim-create', DISPATCHER, **claim, **snapshot)
        self.assertEqual((order['status'], order['worker'], order['reservation']),
                         ('SEND_ONCE', WRONG_WORKER, growth['reservation']))
        self.assertEqual(self.pool('schedule', event='next-job', **snapshot)['status'], 'RECONCILE')

    def test_pool_reports_unresolved_send_instead_of_waiting_on_an_empty_queue(self):
        self.plan_independent_pool_jobs([WORKER], ('only',))
        snapshot = {'census': 'original-census', 'complete': True, 'blocked_files': [],
                    'workers': {WORKER: {'state': 'idle', 'eligible': ['only'],
                                         'readback': 'idle-before-send'}}}
        order = self.pool('schedule', event='original-event', **snapshot)
        self.assertEqual((order['status'], order['job'], order['worker']),
                         ('SEND_ONCE', 'only', WORKER))
        reservation = {'job': order['job'], 'reservation': order['reservation']}
        self.assertEqual(self.pool('observe', **reservation, outcome='queued', worker=WORKER,
                                   queue_item='original-queue-item', readback='queue-receipt')['status'],
                         'RECONCILE')
        record = self.project / '_boosterAI' / 'dispatcher.sqlite3'
        pending = record.read_bytes()
        self.run_entry('hook', event=self.event(source='resume', session=DISPATCHER))
        self.assertEqual(self.pool('schedule', event='fresh-resume-event', **snapshot),
                         {'status': 'RECONCILE', 'job': 'only'})
        self.assertEqual(record.read_bytes(), pending)
        self.assertEqual(self.pool('close-unstarted', HOST, **reservation, worker=WORKER,
                                   marker=order['marker'], disposition='canceled-before-delivery',
                                   queue_item='original-queue-item', attempt='original-send-attempt',
                                   readback='verified-cancellation')['status'], 'NO_EFFECT')
        self.assertEqual(self.pool('schedule', event='resolved-queue-event', **snapshot),
                         {'status': 'WAIT'})

    def test_pool_reports_an_unclaimed_capacity_reservation_on_a_fresh_event(self):
        self.plan_independent_pool_jobs([], ('only',))
        snapshot = {'census': 'complete-census', 'complete': True,
                    'blocked_files': [], 'workers': {}}
        order = self.pool('schedule', event='original-event', **snapshot)
        self.assertEqual((order['status'], order['job']), ('CAPACITY', 'only'))
        record = self.project / '_boosterAI' / 'dispatcher.sqlite3'
        pending = record.read_bytes()
        self.assertEqual(self.pool('schedule', event='fresh-resume-event', **snapshot),
                         {'status': 'RECONCILE', 'job': 'only'})
        self.assertEqual(record.read_bytes(), pending)
        claimed = self.pool('claim-create', HOST, job=order['job'], reservation=order['reservation'],
                            create_available=True, **snapshot)
        self.assertEqual((claimed['status'], claimed['marker'], claimed['reservation']),
                         ('CREATE_ONCE', order['marker'], order['reservation']))

    def test_pool_reconciles_pending_send_before_unclaimed_capacity(self):
        self.plan_independent_pool_jobs([WORKER, WRONG_WORKER])
        first = {'state': 'active', 'eligible': ['first'], 'turn': TURN}
        peer = {'state': 'active', 'eligible': ['second'], 'turn': PROJECT}
        snapshot = {'census': 'complete-census', 'complete': True, 'blocked_files': [],
                    'workers': {WORKER: first, WRONG_WORKER: peer}}
        capacity = self.pool('schedule', event='first-reservation', **snapshot)
        self.assertEqual((capacity['status'], capacity['job']), ('CAPACITY', 'first'))

        peer.pop('turn')
        peer.update(state='idle', readback='peer-terminal')
        order = self.pool('schedule', event='independent-send', **snapshot)
        self.assertEqual((order['status'], order['job'], order['worker']),
                         ('SEND_ONCE', 'second', WRONG_WORKER))
        send = {'job': order['job'], 'reservation': order['reservation']}
        self.assertEqual(self.pool('observe', **send, outcome='queued', worker=WRONG_WORKER,
                                   queue_item='original-queue-item', readback='queue-receipt')['status'],
                         'RECONCILE')

        record = self.project / '_boosterAI' / 'dispatcher.sqlite3'
        pending = record.read_bytes()
        self.run_entry('hook', event=self.event(source='resume', session=DISPATCHER))
        self.assertEqual(self.pool('schedule', event='fresh-resume', **snapshot),
                         {'status': 'RECONCILE', 'job': 'second'})
        self.assertEqual(record.read_bytes(), pending)
        self.assertEqual(self.pool('schedule', event='first-reservation', **snapshot),
                         {'status': 'RECONCILE', 'job': 'first'})
        self.assertEqual(record.read_bytes(), pending)

        self.assertEqual(self.pool('close-unstarted', HOST, **send, worker=WRONG_WORKER,
                                   marker=order['marker'], disposition='canceled-before-delivery',
                                   queue_item='original-queue-item', attempt='original-send-attempt',
                                   readback='verified-cancellation')['status'], 'NO_EFFECT')
        self.assertEqual(self.pool('schedule', event='send-settled', **snapshot),
                         {'status': 'RECONCILE', 'job': 'first'})
        self.assertEqual(self.pool('inspect')['jobs'][0]['token'], capacity['reservation'])

    def test_pool_growth_reuse_and_both_ambiguous_delivery_outcomes(self):
        def desktop_id(number):
            return f'30000000-0000-4000-8000-{number:012d}'

        def job(number):
            return f'work-{number}'

        def card(number):
            return {'id': job(number), 'owner': 'local-pool', 'contract': f'Work on component {number}',
                    'inputs': [], 'outputs': [f'Accepted component {number}'], 'read_files': [],
                    'file_owners': {f'component-{number}.py': 'local-pool'},
                    'depends_on': [job(6)] if number == 7 else [], 'acceptance': 'Fixed test passes',
                    'real_test': {'target': 'owned fixture', 'action': 'Run scoped check', 'expected': 'PASS'}}

        def request_snapshot(event):
            return {'event': event, 'complete': True, 'census': 'desktop-list-001',
                    'blocked_files': [], 'workers': observations}

        def context(order):
            return {'job': order['job'], 'reservation': order['reservation']}

        def started(order, worker, number, first_action=None, **details):
            return self.pool('observe', **context(order), outcome='started', worker=worker,
                             marker=order['marker'], readback=f'actual-turn-read-{number}',
                             receipt=f'fco_{number}', turn=desktop_id(20 + number),
                             first_action=first_action or f'exec-{number}',
                             started_at='2026-11-25T00:00:00Z', **details)

        self.assertEqual(self.run_entry('bind', '--thread', DISPATCHER)['status'], 'BOUND')
        workers = [desktop_id(number) for number in range(1, 6)]
        observations = {worker: {'eligible': [job(n) for n in range(1, 8)], 'state': 'idle',
                                 'readback': f'idle-{i}'} for i, worker in enumerate(workers)}
        source = {'revision': 'test-revision', 'nodes': [
            {'id': 'test-pool', 'depends_on': [], 'slices': [card(n) for n in range(1, 8)]}]}
        self.assertEqual(self.pool('plan', HOST, source=source, workers=workers)['status'], 'PLANNED')
        for number, worker in enumerate(workers, start=1):
            order = self.pool('schedule', **request_snapshot(f'origin-{number}'))
            self.assertEqual((order['status'], order['job'], order['worker']),
                             ('SEND_ONCE', job(number), worker))
            self.assertEqual(started(order, worker, number)['status'], 'STARTED')
            observations[worker].update(state='active', turn=desktop_id(20 + number),
                                        last_pool_turn=desktop_id(20 + number))

        expansion = self.pool('schedule', **request_snapshot('origin-6'))
        self.assertEqual((expansion['status'], expansion['job']), ('CAPACITY', job(6)))
        self.assertEqual(self.pool('schedule', **request_snapshot('origin-6'))['status'], 'RECONCILE')
        with ThreadPoolExecutor(max_workers=2) as callers:
            claims = list(callers.map(lambda actor: self.pool(
                'claim-create', actor, **context(expansion), **request_snapshot('capacity-read'),
                create_available=True), (HOST, DISPATCHER)))
        self.assertCountEqual([claim['status'] for claim in claims], ['CREATE_ONCE', 'RECONCILE'])
        self.assertEqual(self.pool('observe', **context(expansion), outcome='error',
                                   readback='create-error-6')['status'], 'RECONCILE')
        self.assertEqual(self.pool('observe', **context(expansion), outcome='error',
                                   readback='create-error-6-recheck')['status'], 'RECONCILE')
        self.assertEqual(self.pool('claim-create', **context(expansion),
                                   **request_snapshot('after-error'), create_available=True)['status'],
                         'RECONCILE')
        record = self.project / '_boosterAI' / 'dispatcher.sqlite3'
        unresolved = record.read_bytes()
        self.assertEqual(self.pool('close-unstarted', HOST, **context(expansion), marker=expansion['marker'],
                                   disposition='rejected-before-dispatch', attempt='same-create-attempt',
                                   readback='create-error-6')['status'], 'RECONCILE')
        self.assertEqual(self.pool('close-unstarted', HOST, **context(expansion), marker=expansion['marker'],
                                   disposition='rejected-before-dispatch', attempt='same-create-attempt',
                                   readback='create-error-6-recheck')['status'], 'RECONCILE')
        self.assertEqual(self.pool('schedule', **request_snapshot('no-new-dependency')),
                         {'status': 'RECONCILE', 'job': job(6)})
        self.assertEqual(record.read_bytes(), unresolved)

        sixth = desktop_id(6)
        self.assertEqual(self.pool('plan', HOST, source=source, workers=[*workers, sixth])['status'],
                         'RECONCILE')
        # The transport reported an error. The host later finds the original start.
        self.assertEqual(started(expansion, sixth, 6, first_action='create-error-6-recheck')['status'], 'RECONCILE')
        self.assertEqual(record.read_bytes(), unresolved)
        self.assertEqual(started(expansion, sixth, 6)['status'], 'STARTED')
        self.assertEqual(started(expansion, sixth, 6)['status'], 'RECONCILE')
        self.assertEqual(self.pool('report', **context(expansion), worker=sixth,
                                   turn=desktop_id(26), evidence='create-error-6-recheck', outcome='PASS',
                                   subagents=[])['status'], 'RECONCILE')
        self.assertEqual(self.pool('report', **context(expansion), worker=sixth,
                                   turn=desktop_id(26), evidence='original-result-6', outcome='PASS',
                                   subagents=['worker-child-6'])['status'], 'REPORTED')
        audit = dict(audit_evidence='independent-check-6', integrated_revision='integrated-rev-6')
        self.assertEqual(self.pool('accept', HOST, **context(expansion), auditor='worker-child-6',
                                   **audit)['status'], 'RECONCILE')
        observations[sixth] = {'eligible': [job(7)], 'state': 'idle', 'readback': 'terminal-of-six',
                               'last_pool_turn': desktop_id(26)}
        before_audit = self.pool('inspect')
        unaccepted = record.read_bytes()
        for author_evidence in ('original-result-6', 'fco_6', 'exec-6', 'create-error-6-recheck'):
            with self.subTest(author_evidence=author_evidence):
                reused_audit = {**audit, 'audit_evidence': author_evidence}
                self.assertEqual(self.pool('accept', HOST, **context(expansion),
                                           auditor='independent-child-6', **reused_audit)['status'], 'RECONCILE')
                self.assertEqual(self.pool('inspect'), before_audit)
                self.assertEqual(record.read_bytes(), unaccepted)
        self.assertEqual(self.pool('schedule', **request_snapshot('before-independent-audit')), {'status': 'WAIT'})
        self.assertEqual(record.read_bytes(), unaccepted)
        self.assertEqual(self.pool('accept', HOST, **context(expansion), auditor='independent-child-6',
                                   **audit)['status'], 'ACCEPTED')
        reuse = self.pool('schedule', **request_snapshot('origin-7'))
        self.assertEqual((reuse['status'], reuse['job'], reuse['worker']), ('SEND_ONCE', job(7), sixth))
        queued = dict(outcome='queued', worker=sixth, queue_item='queued-item-7', readback='queue-read-7')
        self.assertEqual(self.pool('observe', **context(reuse), **queued)['status'], 'RECONCILE')
        later_queue_read = {**queued, 'readback': 'queue-read-7-recheck'}
        self.assertEqual(self.pool('observe', **context(reuse), **later_queue_read)['status'], 'RECONCILE')
        before = self.pool('inspect')
        self.assertEqual(before['jobs'][-1]['state'], 'SEND')
        self.assertIsNone(before['jobs'][-1]['turn'])
        unresolved = record.read_bytes()
        self.assertEqual(self.pool('observe', **context(reuse), **later_queue_read)['status'], 'RECONCILE')
        self.assertEqual(record.read_bytes(), unresolved)
        for readback in (queued['readback'], queued['queue_item'], later_queue_read['readback']):
            with self.subTest(readback=readback):
                self.assertEqual(self.pool('close-unstarted', HOST, **context(reuse), marker=reuse['marker'],
                                           worker=sixth, disposition='canceled-before-delivery',
                                           attempt='same-send-attempt', queue_item=queued['queue_item'],
                                           readback=readback)['status'], 'RECONCILE')
                self.assertEqual(record.read_bytes(), unresolved)
        self.assertEqual(self.pool('schedule', **request_snapshot('origin-7'))['status'], 'RECONCILE')
        self.assertEqual(self.pool('claim-create', **context(reuse), **request_snapshot('late-read'),
                                   create_available=True)['status'], 'RECONCILE')
        self.assertEqual(self.pool('inspect'), before)
        self.assertEqual(started(reuse, sixth, 7, queue_item='another-item')['status'], 'RECONCILE')
        self.assertEqual(started(reuse, sixth, 7, first_action=later_queue_read['readback'],
                                 queue_item=queued['queue_item'])['status'], 'RECONCILE')
        self.assertEqual(record.read_bytes(), unresolved)
        self.assertEqual(started(reuse, sixth, 7, queue_item='queued-item-7')['status'], 'STARTED')
        jobs = self.pool('inspect')['jobs']
        self.assertEqual(sum(bool(item['creator']) for item in jobs), 1)
        self.assertEqual(len({item['worker'] for item in jobs}), 6)
        self.assertEqual(set(json.loads(jobs[5]['observation'])), {'error', 'started'})
        self.assertEqual(set(json.loads(jobs[6]['observation'])), {'queued', 'started'})
        self.assertEqual(json.loads(jobs[5]['observation'])['error'],
                         {'readback': 'create-error-6', 'later_readbacks': ['create-error-6-recheck']})
        self.assertEqual(json.loads(jobs[6]['observation'])['queued'],
                         {'readback': 'queue-read-7', 'queue_item': 'queued-item-7',
                          'later_readbacks': ['queue-read-7-recheck']})
        self.assertEqual(self.run_entry('hook', event=self.event(name='Interrupt', session=sixth)), {})
        self.assertEqual(self.pool('inspect')['workers'][-1], {'thread': sixth, 'stopped': 1})
        self.assertEqual(self.pool('report', **context(reuse), worker=sixth,
                                   turn=desktop_id(27), evidence='late-result-7', outcome='PASS',
                                   subagents=[])['status'], 'REPORTED')
        self.assertEqual(self.pool('accept', HOST, **context(reuse), auditor='independent-child-7',
                                   **audit)['status'], 'RECONCILE')
        self.assertEqual(self.run_entry('hook', event=self.event(name='Interrupt', session=HOST)), {})
        self.assertEqual(self.run_entry('hook', event=self.event(source='resume')), {})
        self.assertEqual(self.pool('schedule', **request_snapshot('after-stop'))['status'], 'STOPPED')

    def test_owner_capacity_recheck_yields_to_idle_worker_without_create_tool(self):
        self.assertEqual(self.run_entry('bind', '--thread', DISPATCHER)['status'], 'BOUND')
        source = {'revision': 'split-route', 'nodes': [{'id': 'slice', 'depends_on': [], 'slices': [{
            'id': 'work', 'owner': 'pool', 'contract': 'Inspect the owned fixture',
            'inputs': [], 'outputs': ['Evidence'], 'read_files': [], 'file_owners': {},
            'depends_on': [], 'acceptance': 'Fixture is verified',
            'real_test': {'target': 'owned fixture', 'action': 'Inspect', 'expected': 'PASS'}}]}]}
        self.assertEqual(self.pool('plan', HOST, source=source, workers=[WORKER])['status'], 'PLANNED')
        snapshot = {'event': 'initial-event', 'census': 'actual-list-1', 'complete': True,
                    'blocked_files': [],
                    'workers': {WORKER: {'eligible': ['work'], 'state': 'active', 'turn': TURN}}}
        capacity = self.pool('schedule', **snapshot)
        self.assertEqual(capacity['status'], 'CAPACITY')
        claim = {'job': 'work', 'reservation': capacity['reservation'], **snapshot}
        self.assertEqual(self.pool('claim-create', **claim, create_available=False)['status'], 'RECONCILE')
        snapshot['workers'][WORKER].update(state='idle', readback='terminal-readback')
        self.assertEqual(self.pool('claim-create', HOST, **claim, create_available=True)['status'],
                         'USE_EXISTING')
        send = self.pool('claim-create', **claim, create_available=False)
        self.assertEqual((send['status'], send['worker']), ('SEND_ONCE', WORKER))
        self.assertEqual(self.pool('claim-create', HOST, **claim, create_available=True)['status'],
                         'RECONCILE')

    def test_pool_skips_external_path_conflicts_and_reuses_any_suitable_idle_worker(self):
        def card(number, path):
            return {'id': f'work-{number}', 'owner': 'pool', 'contract': 'Verify owned source',
                    'inputs': [], 'outputs': ['Evidence'], 'read_files': [], 'file_owners': {path: 'pool'},
                    'depends_on': [], 'acceptance': 'Check passes',
                    'real_test': {'target': 'test fixture', 'action': 'Inspect', 'expected': 'PASS'}}

        self.assertEqual(self.run_entry('bind', '--thread', DISPATCHER)['status'], 'BOUND')
        source = {'revision': 'conflict-route', 'nodes': [{'id': 'slices', 'depends_on': [], 'slices': [
            card(1, 'src/one.py'), card(2, 'two.py'), card(3, 'three.py')]}]}
        self.assertEqual(self.pool('plan', HOST, source=source, workers=[WORKER, WRONG_WORKER])['status'],
                         'PLANNED')
        order = self.pool('schedule', event='ready-work', census='actual-roster', complete=True,
                          blocked_files=['SRC'], workers={
                              WORKER: {'eligible': ['work-1', 'work-3'], 'state': 'idle', 'readback': 'idle-1'},
                              WRONG_WORKER: {'eligible': ['work-2'], 'state': 'active', 'turn': TURN}})
        self.assertEqual((order['status'], order['job'], order['worker']),
                         ('SEND_ONCE', 'work-3', WORKER))

    def test_pool_reuses_idle_worker_for_reserved_capacity_before_later_jobs(self):
        self.plan_independent_pool_jobs([WORKER])
        worker = {'state': 'active', 'eligible': ['first', 'second'], 'turn': TURN}
        snapshot = {'census': 'busy-roster', 'complete': True, 'blocked_files': [],
                    'workers': {WORKER: worker}}
        capacity = self.pool('schedule', event='capacity-event', **snapshot)
        self.assertEqual((capacity['status'], capacity['job']), ('CAPACITY', 'first'))
        token = {'job': capacity['job'], 'reservation': capacity['reservation']}

        snapshot['census'] = 'idle-roster'
        worker.update(state='idle', readback='terminal-before-first-send')
        order = self.pool('schedule', event='idle-event', **snapshot)
        self.assertEqual((order['status'], order['job'], order.get('worker')),
                         ('SEND_ONCE', 'first', WORKER))
        self.assertEqual((order['reservation'], order['marker']),
                         (capacity['reservation'], capacity['marker']))
        self.assertEqual(self.pool('claim-create', HOST, **token, **snapshot, create_available=True),
                         {'status': 'RECONCILE', 'job': 'first'})
        for event in ('capacity-event', 'idle-event'):
            self.assertEqual(self.pool('schedule', event=event, **snapshot),
                             {'status': 'RECONCILE', 'job': 'first'})

        actual = '10000000-0000-4000-8000-000000000007'
        self.assertEqual(self.pool('observe', **token, outcome='started', worker=WORKER,
                                   marker=order['marker'], readback='original-start', receipt='fco_first',
                                   turn=actual, first_action='exec-first',
                                   started_at='2026-11-25T00:00:00Z')['status'], 'STARTED')
        self.assertEqual(self.pool('report', **token, outcome='PASS', worker=WORKER, turn=actual,
                                   evidence='original-report', subagents=[])['status'], 'REPORTED')
        worker.update(last_pool_turn=actual, readback='first-terminal')
        later = self.pool('schedule', event='second-event', **snapshot)
        self.assertEqual((later['status'], later['job'], later['worker']), ('SEND_ONCE', 'second', WORKER))

    def test_pool_preserves_earlier_ready_work_and_an_existing_creation_claim(self):
        self.plan_independent_pool_jobs([WORKER, WRONG_WORKER], ('first', 'second', 'third'))
        worker = {'state': 'unknown', 'eligible': ['first']}
        peer = {'state': 'active', 'eligible': ['second', 'third'], 'turn': TURN}
        snapshot = {'census': 'busy-roster', 'complete': True, 'blocked_files': [],
                    'workers': {WORKER: worker, WRONG_WORKER: peer}}
        capacity = self.pool('schedule', event='reserve-second', **snapshot)
        self.assertEqual((capacity['status'], capacity['job']), ('CAPACITY', 'second'))
        reserved = {'job': capacity['job'], 'reservation': capacity['reservation']}

        worker.update(state='idle', readback='terminal-before-first', eligible=['first', 'second', 'third'])
        first = self.pool('schedule', event='earlier-ready', **snapshot)
        self.assertEqual((first['status'], first['job'], first['worker']), ('SEND_ONCE', 'first', WORKER))
        token = {'job': first['job'], 'reservation': first['reservation']}
        actual = '10000000-0000-4000-8000-000000000007'
        self.assertEqual(self.pool('observe', **token, outcome='started', worker=WORKER,
                                   marker=first['marker'], readback='original-start', receipt='fco_first',
                                   turn=actual, first_action='exec-first',
                                   started_at='2026-11-25T00:00:00Z')['status'], 'STARTED')
        worker.update(state='active', turn=actual, last_pool_turn=actual)
        claim = self.pool('claim-create', HOST, **reserved, **snapshot, create_available=True)
        self.assertEqual((claim['status'], claim['reservation']), ('CREATE_ONCE', capacity['reservation']))
        self.assertEqual(self.pool('observe', **reserved, outcome='error',
                                   readback='uncertain-create')['status'], 'RECONCILE')

        self.assertEqual(self.pool('report', **token, outcome='PASS', worker=WORKER, turn=actual,
                                   evidence='original-report', subagents=[])['status'], 'REPORTED')
        worker.update(state='idle', readback='first-terminal')
        third = self.pool('schedule', event='unrelated-ready', **snapshot)
        self.assertEqual((third['status'], third['job'], third['worker']), ('SEND_ONCE', 'third', WORKER))
        second = self.pool('inspect')['jobs'][1]
        self.assertEqual((second['state'], second['creator'], second['token']),
                         ('CREATE', HOST, capacity['reservation']))
        self.assertEqual(self.pool('claim-create', HOST, **reserved, **snapshot, create_available=True),
                         {'status': 'RECONCILE', 'job': 'second'})

    def test_pool_preserves_worker_interrupt_before_creation_readback(self):
        self.assertEqual(self.run_entry('bind', '--thread', DISPATCHER)['status'], 'BOUND')
        source = {'revision': 'early-stop', 'nodes': [{'id': 'slice', 'depends_on': [], 'slices': [{
            'id': 'first', 'owner': 'pool', 'contract': 'Inspect owned fixture',
            'inputs': [], 'outputs': ['Evidence'], 'read_files': [], 'file_owners': {},
            'depends_on': [], 'acceptance': 'Fixture is verified',
            'real_test': {'target': 'fixture', 'action': 'Inspect', 'expected': 'PASS'}}]}]}
        self.assertEqual(self.pool('plan', HOST, source=source, workers=[])['status'], 'PLANNED')
        snapshot = {'event': 'new-job', 'census': 'exact-empty-roster', 'complete': True,
                    'blocked_files': [], 'workers': {}}
        order = self.pool('schedule', **snapshot)
        claim = {'job': order['job'], 'reservation': order['reservation']}
        created = self.pool('claim-create', HOST, **claim, **snapshot, create_available=True)
        self.assertEqual(created['status'], 'CREATE_ONCE')
        for session in (WRONG_WORKER, WORKER):
            self.assertEqual(self.run_entry('hook', event=self.event(name='Interrupt', session=session)), {})
        self.assertEqual(self.pool('observe', **claim, outcome='started', worker=WORKER,
                                   marker=created['marker'], receipt='fco_early', readback='late-read',
                                   turn=TURN, first_action='exec-early', started_at='2026-11-25T00:00:00Z')['status'],
                         'STARTED')
        self.assertEqual(self.pool('inspect')['workers'], [{'thread': WORKER, 'stopped': 1}])
        self.assertEqual(self.pool('report', **claim, worker=WORKER, turn=TURN, evidence='late-pass',
                                   outcome='PASS', subagents=[])['status'], 'REPORTED')
        self.assertEqual(self.pool('accept', HOST, **claim, auditor='audit-early', audit_evidence='report-early',
                                   integrated_revision='early-revision')['status'], 'RECONCILE')
