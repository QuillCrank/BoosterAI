"""Match one independent negative finding to a current harness run, read-only.

Run with ``python -I -S -B`` and this file, passing ``--root``, ``--source``,
``--task``, ``--run-id``, ``--session-id`` and ``--turn-id`` from the caller's
intended target. Pass each selector exactly once. Stdin is one bounded UTF-8
JSON finding with exactly:
``format`` (boosterai-harness-review-finding-v1), ``source``, ``task``,
``run_id``, ``reviewed_revision``, ``verdict`` (FAILED or NOT_VERIFIED),
``finding_id``, ``finding_sha256`` and ``recipient`` (session_id and turn_id).

Exit 0 returns MATCH and the correlated finding. Exit 1 returns NO_MATCH
for unavailable or ineligible observations; exit 2 means invalid input.
Malformed target selectors are rejected before reading the finding from stdin.
The caller owns the workspace context, validates the finding's origin and
digest against the actual evidence, and authenticates the recipient and any
host STOP or refusal before delivery. This program issues no authority and
does not enqueue, acknowledge, replay, or mark acceptance.

The selected plan must match the run's recorded plan digest. A previously
attempted run needs complete recorded history for this correlation, even
when the harness can still read a legacy record without that history.
"""

import argparse
import datetime as dt
import importlib.util
import json
from pathlib import Path
import re
import sys


def _load_harness():
    """Reuse the fixed sibling harness, including in isolated CLI mode."""
    path = Path(__file__).resolve().with_name('harness_5b7e9c31.py')
    spec = importlib.util.spec_from_file_location('booster_review_harness', path)
    module = importlib.util.module_from_spec(spec)
    previous = sys.dont_write_bytecode
    sys.dont_write_bytecode = True
    try:
        spec.loader.exec_module(module)
    finally:
        sys.dont_write_bytecode = previous
    return module


_H = _load_harness()
_FINDING_FORMAT = 'boosterai-harness-review-finding-v1'
_RESULT_FORMAT = 'boosterai-harness-review-match-v1'
_FIELDS = {'format', 'source', 'task', 'run_id', 'reviewed_revision', 'verdict',
           'finding_id', 'finding_sha256', 'recipient'}
_RECIPIENT_FIELDS = {'session_id', 'turn_id'}
_RUN_ID = re.compile(r'[0-9a-f]{32}')
_SHA256 = re.compile(r'[0-9a-f]{64}')
_MAX_FINDING_BYTES = 16 * 1024
_TERMINAL_STATUSES = frozenset(('STOPPED', 'DENIED', 'FAILED', 'STALE', 'VERIFIED',
                                'NOT_RUN', 'WAITING_PREREQUISITE'))
_NEGATIVE_COUNTS = ('failures', 'errors', 'skipped', 'expected_failures', 'unexpected_successes')
_REPORT_COUNTS = ('tests_run', *_NEGATIVE_COUNTS)
_REPORT_FIELDS = {'format', 'case', 'success', 'access_denied', *_REPORT_COUNTS}
_ATTEMPT_FIELDS = {'case', 'report', 'outcome', 'started_at', 'ended_at', 'revision',
                   'elapsed_seconds', 'observed_files_after', 'external_effects_authenticated',
                   'reconciliation_required', 'returncode'}
_EFFECT_REVIEW_FIELDS = {'observed_at', 'changed_paths', 'observed_files', 'host_review_declared',
                         'external_effects_authenticated'}


class _Rejected(Exception):
    """Carry a fixed reason code without echoing paths or finding data."""


class _ReviewArgumentParser(argparse.ArgumentParser):
    """Keep caller-supplied selector values out of parser diagnostics."""

    def error(self, _message):
        """Report usage and a fixed diagnostic with argparse's usual exit status."""
        super().error('invalid arguments')


def _require(condition, reason):
    if not condition:
        raise _Rejected(reason)


def _text(value, limit=512):
    return (isinstance(value, str) and 0 < len(value) <= limit
            and value == value.strip() and value.isprintable())


def _hex(pattern, value):
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def _require_context(source, task, run_id, session_id, turn_id):
    """Reject malformed caller selectors without reading stdin or the workspace."""
    _require(_text(source, 4096) and _text(task) and _hex(_RUN_ID, run_id)
             and _text(session_id) and _text(turn_id), 'INVALID_CONTEXT')
    try:
        _H._CORE._relative(source)
    except ValueError:
        raise _Rejected('INVALID_CONTEXT') from None


def _binding(source, task, run_id, session_id, turn_id, finding):
    """Validate and copy the finding, comparing it to separate target selectors."""
    _require_context(source, task, run_id, session_id, turn_id)
    _require(type(finding) is dict, 'INVALID_FINDING')
    finding = finding.copy()
    _require(finding.keys() == _FIELDS, 'INVALID_FINDING')
    recipient = finding['recipient']
    _require(type(recipient) is dict, 'INVALID_FINDING')
    recipient = recipient.copy()
    _require(finding['format'] == _FINDING_FORMAT
             and _text(finding['source'], 4096) and _text(finding['task'])
             and _hex(_RUN_ID, finding['run_id'])
             and _hex(_SHA256, finding['reviewed_revision'])
             and finding['verdict'] in ('FAILED', 'NOT_VERIFIED')
             and _text(finding['finding_id']) and _hex(_SHA256, finding['finding_sha256'])
             and recipient.keys() == _RECIPIENT_FIELDS
             and all(_text(value) for value in recipient.values()), 'INVALID_FINDING')
    _require((finding['source'], finding['task'], finding['run_id']) == (source, task, run_id)
             and recipient == {'session_id': session_id, 'turn_id': turn_id},
             'FINDING_CONTEXT_MISMATCH')
    finding['recipient'] = recipient
    return finding


def _timestamp(value):
    """Return a timezone-aware recorded time, or None for incomplete metadata."""
    if not isinstance(value, str):
        return None
    try:
        recorded = dt.datetime.fromisoformat(value)
    except ValueError:
        return None
    return recorded if recorded.tzinfo is not None else None


def _within_elapsed(item):
    """Require an unexpired run, using the harness's wall-clock budget."""
    limit = item.get('max_elapsed_seconds')
    started = _timestamp(item.get('started_at'))
    _require(type(limit) is int and 1 <= limit <= 604800 and started is not None,
             'RUN_BUDGET_INVALID')
    elapsed = (dt.datetime.now(dt.timezone.utc) - started).total_seconds()
    _require(0 <= elapsed < limit, 'RUN_EXPIRED')


def _attempt_record(record, case):
    """Require the recorded identity and timing of a completed runner attempt."""
    if not isinstance(record, dict) or record.keys() != _ATTEMPT_FIELDS:
        return False
    elapsed = record['elapsed_seconds']
    started = _timestamp(record['started_at'])
    ended = _timestamp(record['ended_at'])
    return (isinstance(case, str) and _H._CASE.fullmatch(case) is not None and record['case'] == case
            and _hex(_SHA256, record['revision']) and started is not None and ended is not None
            and started <= ended and type(record['returncode']) is int
            and type(elapsed) in (int, float) and 0 <= elapsed < float('inf')
            and record['external_effects_authenticated'] is False)


def _runner_report(report, case):
    """Check a stored harness runner report in memory without reading scratch."""
    return (isinstance(report, dict) and report.keys() == _REPORT_FIELDS
            and report['format'] == 'boosterai-harness-unittest-v1' and report['case'] == case
            and type(report['success']) is bool and type(report['access_denied']) is bool
            and all(type(report[name]) is int and 0 <= report[name] <= 10000 for name in _REPORT_COUNTS))


def _resolved_attempt(record, case):
    """Require complete historical evidence consistent with a resolved outcome."""
    if not _attempt_record(record, case) or record.get('outcome') not in ('FAILED', 'VERIFIED', 'STALE'):
        return False
    failed = record['outcome'] == 'FAILED'
    report = record['report']
    if (not _runner_report(report, case) or report['access_denied']
            or record['returncode'] != int(failed) or report['success'] is failed
            or record['reconciliation_required'] is not failed
            or not isinstance(record['observed_files_after'], dict)):
        return False
    negative = any(report[name] for name in _NEGATIVE_COUNTS)
    return (report['tests_run'] > 0 and negative) if failed else (report['tests_run'] == 1 and not negative)


def _serial_slot_clear(item):
    """A terminal denial may coexist only when its recorded effects are known."""
    status = item.get('status')
    if status not in _TERMINAL_STATUSES:
        return False
    denial = item.get('access_denial')
    if status != 'DENIED':
        return denial is None
    if denial is not None:
        return (isinstance(denial, dict) and denial.get('retry_prohibited') is True
                and denial.get('child_outcome_unknown') is False and denial.get('stop_outcome_unknown') is False)
    # A child that exited with a recorded denial can have no host denial marker.
    case, record = item.get('case'), item.get('verification')
    if (not _attempt_record(record, case) or record['outcome'] != 'DENIED'
            or record['reconciliation_required'] is not True or record['observed_files_after'] is not None):
        return False
    report = record['report']
    return ((record['returncode'] == 77 and report is None)
            or (record['returncode'] == 1 and _runner_report(report, case)
                and report['access_denied'] and not report['success']))


def _declared_effect_review(review):
    """Recognize the completed host declaration shape written by reconcile."""
    if not isinstance(review, dict) or review.keys() != _EFFECT_REVIEW_FIELDS:
        return False
    paths, files = review['changed_paths'], review['observed_files']
    return (review['host_review_declared'] is True and review['external_effects_authenticated'] is False
            and _timestamp(review['observed_at']) is not None and isinstance(files, dict)
            and isinstance(paths, list) and all(isinstance(name, str) and name in files for name in paths)
            and paths == sorted(set(paths)))


def _active_run(data, task, run_id):
    """Select an eligible ACTIVE run without claiming it or opening its scratch."""
    tasks = data['tasks']
    _require(not _H._project_stopped(data), 'PROJECT_STOPPED')
    try:
        item = _H._item(data, task, run_id)
    except ValueError:
        raise _Rejected('RUN_MISMATCH') from None
    _require(item.get('access_denial') is None and item.get('status') != 'DENIED', 'ACCESS_DENIED')
    _require(item.get('status') == 'ACTIVE', 'RUN_NOT_ACTIVE')
    _require(all(_serial_slot_clear(other) for name, other in tasks.items() if name != task),
             'OTHER_RUN_UNRESOLVED')
    cleanup = item.get('cleanup')
    _require(item.get('scratch') is None and (cleanup is None or (
        isinstance(cleanup, dict) and cleanup.get('status') == 'CLEANED'
        and cleanup.get('retry_prohibited') is False)), 'RUN_UNRECONCILED')

    attempts, maximum = item.get('attempts'), item.get('max_attempts')
    _require(type(attempts) is int and type(maximum) is int and 0 <= attempts < maximum <= 10,
             'RUN_BUDGET_INVALID_OR_EXHAUSTED')
    _within_elapsed(item)
    verification = item.get('verification')
    review = item.get('effect_review')
    _require(review is None or _declared_effect_review(review), 'RUN_UNRECONCILED')
    history = item.get('attempt_history', [])
    case = item.get('case')
    _require(isinstance(history, list) and len(history) == attempts
             and all(_resolved_attempt(entry, case) for entry in history), 'RUN_UNRECONCILED')
    if attempts == 0:
        _require(_H._unattempted_record(item) and item.get('retry_requires_change') is False,
                 'RUN_UNRECONCILED')
    else:
        # An explicitly reconciled failed attempt may have been made ACTIVE
        # again. Its old failure can still be relevant to the current review;
        # this observation never satisfies the harness's separate retry gate.
        _require(cleanup is not None and history[-1] == verification
                 and verification['outcome'] == 'FAILED'
                 and review is not None and item.get('retry_requires_change') is True
                 and item.get('failed_files') == verification['observed_files_after']
                 and _H._failed_snapshots(item) is not None
                 and _timestamp(review['observed_at']) >= _timestamp(verification['ended_at']),
                 'RUN_UNRECONCILED')
    return item


def _observe(root, source, tasks, task, item, expected_raw_sha256):
    """Observe the exact run revision and the raw digest of the plan used."""
    bundle, cards, raw_sha256 = _H._source_snapshot(root, source)
    _require(raw_sha256 == expected_raw_sha256, 'SNAPSHOT_CHANGED')
    plan_hash = bundle['source_sha256']
    _require(item.get('source_sha256') == plan_hash, 'PLAN_MISMATCH')
    card = cards.get(task)
    _require(card is not None and item.get('card_sha256') == _H._digest(card), 'CARD_MISMATCH')
    test, case = item.get('test'), item.get('case')
    _require(isinstance(test, str) and isinstance(case, str) and _H._CASE.fullmatch(case),
             'INVALID_TEST_CONTRACT')
    try:
        _H._require_test_path(test)
    except ValueError:
        raise _Rejected('INVALID_TEST_CONTRACT') from None
    files = _H._snapshot(root, card, test)
    _require(files[test] is not None, 'TEST_MISSING')
    tools = _H._tool_snapshot()
    if item['attempts'] > 0:
        _require(files.keys() == item['failed_files'].keys() and tools.keys() == item['failed_tools'].keys(),
                 'RUN_UNRECONCILED')
    context = {'results': {}, 'tools': tools}
    _require(all(_H._fresh(root, tasks, cards, dep, context=context) for dep in card['depends_on']),
             'PREREQUISITE_STALE')
    return _H._revision(card, files, case, tools), raw_sha256


def _source_hash(root, source):
    """Hash the harness source within the plan byte budget."""
    path, exists = _H._CORE._path(root, source)
    _require(exists and path.stat().st_size <= _H._MAX_SOURCE, 'SOURCE_MISSING_OR_TOO_LARGE')
    digest = _H._CORE._read_hash(root, source, max_bytes=_H._MAX_SOURCE)
    _require(digest is not None, 'SOURCE_MISSING_OR_TOO_LARGE')
    return digest


def _result(status, **fields):
    return {'format': _RESULT_FORMAT, 'status': status, **fields,
            'host_identity_verified': False, 'delivery_authorized': False}


def match_finding(root, source, *, task, run_id, session_id, turn_id, finding):
    """Compare a negative finding with an existing run at its current revision.

    Match exact caller-selected target claims; never derive host identity from
    a card owner or from the finding. The plan parses must agree with the
    surrounding raw hashes. The state is checked by bytes and identity. This
    observation is non-atomic and acquires no claim. A caller must recheck before use.
    """
    try:
        binding = _binding(source, task, run_id, session_id, turn_id, finding)
        root = _H._CORE._root(root)
        state, raw, identity = _H._STATE._read_snapshot(root)
        _require(state is not None, 'STATE_MISSING')
        data = _H._data(state, source)
        item = _active_run(data, task, run_id)
        raw_before = _source_hash(root, source)
        observed, raw_observed = _observe(root, source, data['tasks'], task, item, raw_before)
        _require(observed == binding['reviewed_revision'], 'REVISION_MISMATCH')
        current, raw_current = _observe(root, source, data['tasks'], task, item, raw_observed)
        _require(current == observed and _source_hash(root, source) == raw_current, 'SNAPSHOT_CHANGED')
        _, current_raw, current_identity = _H._STATE._read_snapshot(root)
        _require((current_raw, current_identity) == (raw, identity), 'SNAPSHOT_CHANGED')
        _within_elapsed(item)
        return _result('MATCH', binding=binding)
    except _Rejected as error:
        return _result('NO_MATCH', reason=str(error))
    except PermissionError:
        return _result('NO_MATCH', reason='READ_DENIED')
    except (OSError, ValueError, TypeError, KeyError, OverflowError, RecursionError):
        return _result('NO_MATCH', reason='INVALID_OR_UNAVAILABLE_SNAPSHOT')


def main(argv=None):
    parser = _ReviewArgumentParser(description=__doc__.splitlines()[0], allow_abbrev=False)
    for name in ('root', 'source', 'task', 'run-id', 'session-id', 'turn-id'):
        parser.add_argument('--' + name, action='append', required=True)
    selectors = vars(parser.parse_args(argv))
    try:
        _require(all(len(values) == 1 and values[0].strip() for values in selectors.values()),
                 'INVALID_CONTEXT')
        context = {name: values[0] for name, values in selectors.items()}
        _require_context(context['source'], context['task'], context['run_id'],
                         context['session_id'], context['turn_id'])
        raw = sys.stdin.buffer.read(_MAX_FINDING_BYTES + 1)
        if len(raw) > _MAX_FINDING_BYTES:
            raise ValueError('finding too large')
        finding = json.loads(raw.decode('utf-8'), object_pairs_hook=_H._STATE._object,
                             parse_constant=_H._STATE._invalid_constant)
    except _Rejected as error:
        result = _result('NO_MATCH', reason=str(error))
    except (ValueError, OSError, RecursionError):
        result = _result('NO_MATCH', reason='INVALID_FINDING')
    else:
        result = match_finding(**context, finding=finding)
    print(json.dumps(result, ensure_ascii=True))
    if result['status'] == 'MATCH':
        return 0
    return 2 if result['reason'] in {'INVALID_CONTEXT', 'INVALID_FINDING'} else 1


if __name__ == '__main__':
    raise SystemExit(main())
