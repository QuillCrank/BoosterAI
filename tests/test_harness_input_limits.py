"""Validate harness API budgets before any ownership or state-file effects."""
from contextlib import nullcontext
import importlib.util
import io
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location('harness_input_limits', ROOT / 'scripts/harness_5b7e9c31.py')
harness = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(harness)


class InputLimits(unittest.TestCase):
    """Booleans must not silently become one-attempt or one-second budgets."""

    def test_boolean_limits_fail_before_workspace_effects(self):
        """Call the actual public API with each boolean budget and forbid locking."""
        for field in ('attempts', 'timeout', 'max_elapsed'):
            for value in (True, False):
                with self.subTest(field=field, value=value):
                    values = dict(attempts=2, timeout=60, max_elapsed=3600)
                    values[field] = value
                    with patch.object(harness._STATE, 'locked', side_effect=AssertionError('unexpected workspace effect')) as lock:
                        with self.assertRaises(ValueError):
                            harness.start(ROOT, 'unused.json', 'unused', 'unused.py',
                                          'Example.test_case', **values)
                        lock.assert_not_called()

    def test_conflicting_cli_budgets_do_not_register(self):
        """Refuse unequal repeats in either order before dispatch."""
        argv = ['--root', '.', '--source', 'plan.json', 'start', '--task', 'item',
                '--test', 'acceptance.py', '--case', 'Checks.test_sample']
        for option in ('--max-attempts', '--timeout', '--max-elapsed'):
            for first, second in (('1', '2'), ('2', '1')):
                with self.subTest(option=option, first=first):
                    stderr = io.StringIO()
                    with (patch.object(harness, 'start', return_value={'status': 'ACTIVE'}) as start,
                          patch.object(sys, 'stdout', io.StringIO()),
                          patch.object(sys, 'stderr', stderr),
                          self.assertRaises(SystemExit) as exit_status):
                        harness.main([*argv, option, first, option, second])
                    start.assert_not_called()
                    self.assertEqual(exit_status.exception.code, 2)
                    self.assertTrue(stderr.getvalue().splitlines()[-1].endswith(
                        f': error: conflicting {option} values'))

    def test_ordinary_cli_budgets_keep_dispatch_values(self):
        """Preserve defaults, single overrides and numerically equal repeats."""
        argv = ['--root', '.', '--source', 'plan.json', 'start', '--task', 'item',
                '--test', 'acceptance.py', '--case', 'Checks.test_sample']
        options = ['--max-attempts', '2', '--timeout', '30', '--max-elapsed', '1800']
        equal = ['--max-attempts=02', '--timeout=030', '--max-elapsed=01800']
        for extra, budgets in (([], (3, 60, 3600)),
                               (options, (2, 30, 1800)),
                               (options + equal, (2, 30, 1800))):
            with self.subTest(extra=extra):
                with (patch.object(harness, 'start', return_value={'status': 'ACTIVE'}) as start,
                      patch.object(sys, 'stdout', io.StringIO())):
                    self.assertEqual(harness.main([*argv, *extra]), 0)
                start.assert_called_once_with('.', 'plan.json', 'item', 'acceptance.py',
                                              'Checks.test_sample', *budgets)


class IntegerBoundaries(unittest.TestCase):
    """Check allowed bounds without running any workspace or test operation."""

    def test_integer_boundaries_reach_workspace_gate(self):
        """Valid minimum and maximum integers pass validation up to the claim gate."""
        class ReachedGate(Exception):
            pass
        for field, maximum in (('attempts', 10), ('timeout', 600), ('max_elapsed', 604800)):
            for value in (1, maximum):
                with self.subTest(field=field, value=value):
                    values = dict(attempts=2, timeout=60, max_elapsed=3600)
                    values[field] = value
                    with patch.object(harness._STATE, 'locked', side_effect=ReachedGate) as lock:
                        with self.assertRaises(ReachedGate):
                            harness.start(ROOT, 'unused.json', 'unused', 'unused.py',
                                          'Example.test_case', **values)
                        lock.assert_called_once_with(ROOT)

    def test_invalid_limits_fail_before_workspace_effects(self):
        """Out-of-range and non-integer limits must not acquire claims or write state."""
        for field, maximum in (('attempts', 10), ('timeout', 600), ('max_elapsed', 604800)):
            for value in (0, -1, maximum + 1, 1.0, '1', None):
                with self.subTest(field=field, value=value):
                    values = dict(attempts=2, timeout=60, max_elapsed=3600)
                    values[field] = value
                    with patch.object(harness._STATE, 'locked', side_effect=AssertionError('unexpected workspace effect')) as lock:
                        with self.assertRaises(ValueError):
                            harness.start(ROOT, 'unused.json', 'unused', 'unused.py',
                                          'Example.test_case', **values)
                        lock.assert_not_called()


class TestPathContract(unittest.TestCase):
    def test_requires_exact_python_suffix(self):
        for path in ('tests/example.py', 'tests.v1/example.case.py'):
            with self.subTest(path=path):
                harness._require_test_path(path)

        for path in ('tests/example', 'tests/example.md', 'tests/example.PY'):
            with self.subTest(path=path):
                with self.assertRaisesRegex(ValueError, 'test must be a project Python file'):
                    harness._require_test_path(path)

        with self.assertRaisesRegex(ValueError, 'noncanonical path'):
            harness._require_test_path('tests/../example.md')
        with self.assertRaisesRegex(ValueError, 'outside protected partials directories'):
            harness._require_test_path('_boosterAI/_partials/example.md')


class SelectedAcceptancePresence(unittest.TestCase):
    def test_start_rejects_missing_test_before_observing_tools(self):
        """Refuse an absent selected test before a tool read or a new state record."""
        cards = {'task': {'depends_on': []}}
        test = 'missing.py'
        with patch.object(harness._STATE, 'locked', return_value=nullcontext(ROOT)), \
             patch.object(harness._STATE, 'read', return_value=(None, None)), \
             patch.object(harness._STATE, 'write') as write, \
             patch.object(harness, '_source', return_value=({}, cards)), \
             patch.object(harness, '_snapshot', return_value={test: None}), \
             patch.object(harness, '_tool_snapshot', side_effect=AssertionError('unexpected tool read')) as tools:
            with self.assertRaisesRegex(ValueError, '^explicit acceptance test is missing$'):
                harness.start(ROOT, 'plan.json', 'task', test, 'Checks.test_input', 1, 10)

        tools.assert_not_called()
        write.assert_not_called()


    def test_missing_registered_test_stops_before_observing_tools(self):
        """Preserve the active registration when its selected test is absent."""
        test, case = 'missing.py', 'Checks.test_input'
        card = {'file_owners': {}, 'depends_on': []}
        item = {'status': 'ACTIVE', 'run_id': 'run', 'card_sha256': harness._digest(card),
                'test': test, 'case': case, 'attempts': 0, 'max_attempts': 1,
                'timeout_seconds': 10, 'started_at': harness._now()}
        data = {'format': harness._STATE.FORMAT, 'source': 'plan.json', 'tasks': {'task': item}, 'stopped': False}
        before = harness._STATE._encoded(data)
        with patch.object(harness._CORE, '_root', return_value=ROOT), \
             patch.object(harness._STATE, 'locked', return_value=nullcontext(ROOT)), \
             patch.object(harness._STATE, 'read', return_value=(data, before)), \
             patch.object(harness._STATE, 'write') as write, \
             patch.object(harness, '_source', return_value=({}, {'task': card})), \
             patch.object(harness, '_snapshot', return_value={test: None}), \
             patch.object(harness, '_tool_snapshot', side_effect=AssertionError('unexpected tool read')) as tools, \
             patch.object(harness._TOOLS, 'scratch_directory', side_effect=AssertionError('unexpected scratch')) as scratch:
            with self.assertRaisesRegex(ValueError, '^acceptance test is missing$'):
                harness.verify(ROOT, 'plan.json', 'task', 'run', test, case)

        self.assertEqual(harness._STATE._encoded(data), before)
        tools.assert_not_called()
        scratch.assert_not_called()
        write.assert_not_called()



if __name__ == '__main__':
    unittest.main()
