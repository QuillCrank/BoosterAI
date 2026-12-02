"""Bridge the installed plugin's lifecycle and the host's local task tools."""

import argparse
from contextlib import closing
from decimal import Decimal, InvalidOperation, MAX_EMAX, MIN_ETINY
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
import time
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parent))
import claim_guard_8d31f72a as claim_guard
import codex_quota_c8e13a62 as codex_quota
import dispatcher_pool_69b43ed2 as dispatcher_pool
import harness_state_2fc47a91 as harness_state
import project_tools


STATE = '_boosterAI/dispatcher.sqlite3'
APPLICATION_ID = 0x42534450
THREAD_ID = re.compile(r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}')
IDENTITY = re.compile(r'[A-Za-z0-9_.:-]{1,160}')
DIGEST = re.compile(r'[0-9a-f]{64}')
EVENT_LIMIT = 64 * 1024
POOL_LIMIT = 1024 * 1024


def harness_stopped(project):
    """Observe the existing STOP record without starting or modifying Harness."""
    state, _, _ = harness_state._read_snapshot(project)
    if state is None:
        return False
    stopped, tasks = state.get('stopped'), state.get('tasks')
    if type(stopped) is not bool or not isinstance(tasks, dict):
        raise ValueError('invalid harness STOP state')
    if any(not isinstance(task, dict) for task in tasks.values()):
        raise ValueError('invalid harness task state')
    return stopped or any(task.get('status') in ('STOP_REQUESTED', 'STOPPED')
                          or task.get('stop_requested_at') is not None
                          for task in tasks.values())


def state_path(project):
    """Validate the durable database and SQLite's neighboring recovery paths."""
    path = project_tools.safe(project, STATE)
    for name in (STATE, STATE + '-journal', STATE + '-wal', STATE + '-shm'):
        file = project_tools.safe(project, name)
        if file.exists() and (not file.is_file() or name.endswith(('-wal', '-shm'))):
            raise ValueError('invalid dispatcher record path')
    if path.exists():
        with path.open('rb') as stream:
            header = stream.read(20)
        # A read-only SQLite connection can create sidecars for a WAL-mode file.
        if not header.startswith(b'SQLite format 3\0') or header[18:20] != b'\x01\x01':
            raise ValueError('dispatcher record requires rollback journaling')
    return path


def connect(path, *, write=False):
    """Open only this project's local receipt database."""
    mode = 'rw' if write else 'ro'
    return sqlite3.connect(path.as_uri() + '?mode=' + mode, uri=True, timeout=1)


def schema(connection, *, project_id=None):
    """Initialize an exclusively created database or validate its version."""
    if project_id is not None:
        connection.execute(f'PRAGMA application_id = {APPLICATION_ID}')
        connection.execute('PRAGMA user_version = 1')
        connection.execute('CREATE TABLE dispatcher (singleton INTEGER PRIMARY KEY CHECK (singleton = 1), '
                           'project TEXT NOT NULL, thread TEXT, pending TEXT, stopped INTEGER NOT NULL)')
        connection.execute('INSERT INTO dispatcher VALUES (1, ?, NULL, NULL, 0)', (project_id,))
        connection.execute('CREATE TABLE orders (report TEXT PRIMARY KEY, recipient TEXT NOT NULL, '
                           'evidence TEXT NOT NULL)')
    supported = (1, 2, 3, dispatcher_pool.REVIEW_SCHEMA, dispatcher_pool.TRANSPORT_HISTORY_SCHEMA,
                 dispatcher_pool.REPAIR_ACCEPTANCE_SCHEMA, dispatcher_pool.NO_EFFECT_ACCEPTANCE_SCHEMA,
                 dispatcher_pool.LEGACY_ORDER_BINDINGS_SCHEMA, dispatcher_pool.HISTORICAL_NO_START_SCHEMA,
                 dispatcher_pool.OWN_EVENT_NO_START_SCHEMA, dispatcher_pool.ATTEMPT_PROVENANCE_SCHEMA,
                 dispatcher_pool.READY_BATCH_SCHEMA, dispatcher_pool.CROSS_EVENT_ATTEMPT_SCHEMA,
                 dispatcher_pool.TERMINAL_TRIGGER_SCHEMA, dispatcher_pool.START_ATTRIBUTION_SCHEMA,
                 dispatcher_pool.START_RECONCILIATION_SCHEMA, dispatcher_pool.START_ROLE_SCHEMA,
                 dispatcher_pool.START_ORDER_SCHEMA, dispatcher_pool.START_TRANSPORT_SCHEMA,
                 dispatcher_pool.RESULT_ORDER_SCHEMA, dispatcher_pool.REVIEW_READBACK_ORDER_SCHEMA,
                 dispatcher_pool.NATIVE_STOP_OFFER_SCHEMA)
    if (connection.execute('PRAGMA application_id').fetchone() != (APPLICATION_ID,)
            or connection.execute('PRAGMA user_version').fetchone()[0] not in supported):
        raise ValueError('unrecognized dispatcher record')


def binding(connection):
    """Read the current stable task binding and any unresolved bootstrap."""
    project_id, thread, pending, stopped = connection.execute(
        'SELECT project, thread, pending, stopped FROM dispatcher WHERE singleton = 1').fetchone()
    if (not THREAD_ID.fullmatch(project_id) or (thread is not None and not THREAD_ID.fullmatch(thread))
            or (pending is not None and not THREAD_ID.fullmatch(pending))
            or stopped not in (0, 1) or (thread and pending)):
        raise ValueError('invalid dispatcher binding')
    return project_id, thread, pending, bool(stopped)


def status(project):
    """Read startup state without creating a directory or a receipt."""
    path = state_path(project)
    project_id, thread, pending, stopped = None, None, None, False
    pool_owner = None
    if path.exists():
        with closing(connect(path)) as database:
            schema(database)
            project_id, thread, pending, stopped = binding(database)
            if database.execute('PRAGMA user_version').fetchone() != (1,):
                pool_owner, = database.execute('SELECT owner FROM pool_owner').fetchone()
    result = {'status': 'STOPPED' if stopped or harness_stopped(project) else 'READY',
              'project': project_id, 'thread': thread, 'creation_pending': pending}
    if pool_owner is not None:
        result['pool_owner'] = pool_owner
    return result


def initialize_record(project, path, project_id):
    """Publish a fully initialized database under the existing cooperative guard."""
    project_tools.workspace(project)
    with claim_guard.claim(project, 'booster-dispatcher-initialize', [STATE]):
        if path.exists():
            return
        scratch = project_tools.safe(project, '_temp-files')
        scratch.mkdir(exist_ok=True)
        stage = project_tools.safe(scratch, 'dispatcher-init-' + uuid.uuid4().hex)
        stage.mkdir()
        staged = stage / 'state.sqlite3'
        try:
            with staged.open('xb'):
                pass
            with closing(connect(staged, write=True)) as database, database:
                database.execute('BEGIN IMMEDIATE')
                schema(database, project_id=project_id)
            if state_path(project).exists():
                raise ValueError('dispatcher record changed during initialization')
            os.replace(staged, path)
        finally:
            if staged.exists():
                project_tools.safe(stage, staged.name).unlink()
            stage.rmdir()


def apply_action(database, thread, pending, action, values):
    """Make one reservation or binding decision inside a write transaction."""
    if action == 'reserve-create':
        if thread or pending:
            return {'status': 'EXISTING' if thread else 'RECONCILE', 'thread': thread,
                    'creation_pending': pending}
        database.execute('UPDATE dispatcher SET pending = ? WHERE singleton = 1', (values.startup_thread,))
        return {'status': 'RESERVED'}
    if action == 'bind':
        if (thread and thread != values.thread) or (pending and pending != values.startup_thread):
            return {'status': 'CONFLICT', 'thread': thread}
        database.execute('UPDATE dispatcher SET thread = ?, pending = NULL WHERE singleton = 1', (values.thread,))
        return {'status': 'BOUND', 'thread': values.thread}
    if action == 'stop':
        database.execute('UPDATE dispatcher SET stopped = 1 WHERE singleton = 1')
        return {'status': 'STOPPED', 'thread': thread}
    if thread != values.dispatcher or thread == values.recipient:
        return {'status': 'CONFLICT', 'thread': thread}
    if database.execute('PRAGMA user_version').fetchone() != (1,) and (
            database.execute('SELECT thread FROM pool_workers WHERE thread = ?', (values.recipient,)).fetchone()
            or database.execute('SELECT job FROM pool_jobs WHERE job = ?', (values.job,)).fetchone()):
        return {'status': 'RECONCILE'}
    key = dispatcher_pool.legacy_order_key(values.job, values.sender, values.turn)
    orders = dispatcher_pool.legacy_order_jobs(database)
    same_job = [report for report, job in orders.items() if job == values.job]
    if key in orders or len(same_job) == 1:
        original = key if key in orders else same_job[0]
        saved, = database.execute('SELECT recipient FROM orders WHERE report = ?', (original,)).fetchone()
        return {'status': 'RECONCILE', 'report': original, 'recipient': saved}
    if same_job or None in orders.values():
        return {'status': 'RECONCILE'}
    if values.evidence in (dispatcher_pool.terminal_trigger_proofs(database, include_events=True)
                           | dispatcher_pool.retained_start_evidence(database, include_replaced=False)):
        return {'status': 'RECONCILE'}
    database.execute('INSERT INTO orders VALUES (?, ?, ?)', (key, values.recipient, values.evidence))
    dispatcher_pool.bind_legacy_job(database, key, values.job)
    dispatcher_pool.protect_historical_holds(database)
    return {'status': 'RESERVED', 'report': key, 'recipient': values.recipient}


def mutate(project, action, values=None, *, interrupting_thread=None):
    """Commit one local decision before the caller attempts an external effect."""
    path = state_path(project)
    if not path.exists() and (action == 'reserve-order' or interrupting_thread):
        return {'status': 'UNBOUND'}
    if action != 'stop' and harness_stopped(project):
        return {'status': 'STOPPED'}
    if not path.exists():
        initialize_record(project, path, values.project)
    with closing(connect(path, write=True)) as database, database:
        database.execute('BEGIN IMMEDIATE')
        schema(database)
        project_id, thread, pending, stopped = binding(database)
        if values is not None and project_id != values.project:
            return {'status': 'CONFLICT'}
        if interrupting_thread and interrupting_thread != thread and not pending:
            if database.execute('PRAGMA user_version').fetchone() == (1,):
                return {'status': 'UNRELATED'}
            owner, = database.execute('SELECT owner FROM pool_owner').fetchone()
            if interrupting_thread != owner:
                return dispatcher_pool.interrupt_peer(database, interrupting_thread)
        if action != 'stop' and (stopped or harness_stopped(project)):
            return {'status': 'STOPPED', 'thread': thread}
        return apply_action(database, thread, pending, action, values)


def manage_pool(project, values, raw):
    """Read or change only the existing project binding's pool in SQLite."""
    if len(raw) > POOL_LIMIT:
        raise ValueError('oversized pool request')
    request = (json.loads(raw, object_pairs_hook=harness_state._object,
                          parse_constant=harness_state._invalid_constant) if raw else {})
    if not isinstance(request, dict):
        raise ValueError('invalid pool request')
    path = state_path(project)
    if not path.exists():
        return {'status': 'UNBOUND'}
    inspect = values.operation == 'inspect'
    with closing(connect(path, write=not inspect)) as database, database:
        database.execute('BEGIN' if inspect else 'BEGIN IMMEDIATE')
        schema(database)
        project_id, thread, pending, stopped = binding(database)
        if project_id != values.project or not thread or pending:
            return {'status': 'CONFLICT'}
        if (values.operation not in ('inspect', 'observe', 'close-unstarted', 'report')
                and (stopped or harness_stopped(project))):
            return {'status': 'STOPPED'}
        selected = values.operation == 'schedule-selected'
        opening_version = database.execute('PRAGMA user_version').fetchone() if selected else None
        result = dispatcher_pool.run(database, thread, values.actor, values.operation, request)
        if values.operation not in ('inspect', 'protect-history'):
            dispatcher_pool.protect_historical_holds(database)
        if selected and database.execute('PRAGMA user_version').fetchone() != opening_version:
            # Raise inside the transaction so reservations and migrations roll back together.
            raise ValueError('selected scheduling cannot change the Dispatcher schema')
        return result


def parse_quota_float(token):
    """Parse a decimal within the exact range shared by both Decimal backends."""
    number = Decimal(token)
    # The pure-Python backend does not enforce the C backend's exponent limits.
    if (not number.is_finite() or number.adjusted() > MAX_EMAX
            or number.as_tuple().exponent < MIN_ETINY):
        raise ValueError('invalid quota observation')
    return number


def quota_check(project, raw):
    """Read the project STOP state before evaluating a host-supplied quota observation."""
    if status(project)['status'] == 'STOPPED':
        return {'status': 'STOPPED'}
    if len(raw) > EVENT_LIMIT:
        raise ValueError('oversized quota observation')
    try:
        request = json.loads(raw, object_pairs_hook=harness_state._object,
                             parse_float=parse_quota_float,
                             parse_constant=harness_state._invalid_constant)
    except InvalidOperation as error:
        raise ValueError('invalid quota observation') from error
    return {'status': codex_quota.decide(request, now=int(time.time()))}


def startup_context(current, session):
    """Describe only the applicable role and actions for the authorized host."""
    script = json.dumps(Path(__file__).resolve().as_posix(), ensure_ascii=False)
    common = (f'Use this packaged helper from the confirmed project root via Python -I -S -B {script}. '
              'Apply the Codex quota checkpoint in the host adapter before new work, reservation, '
              'or dispatch and at a safe step boundary. Use quota-check with a fresh authorized '
              'host read. Weekly takes priority; QUOTA_UNKNOWN alone does not stop work or '
              'keep a quota-only checkpoint idle. '
              'Route reset candidates only to the verified account-wide executor. A project task may signal.')
    protection = (' Inspect the recorded pool on resume. If historical_no_start_protected, '
                  'historical_start_protected, historical_result_order_protected or '
                  'historical_review_order_protected is false, '
                  'use pool protect-history before any external effect.')
    if current['thread'] == session:
        pool = (' For owner-approved pool work use the pool command and the host adapter. '
                'On resume reconcile outstanding attempts against the same Desktop task '
                f'history before scheduling.{protection}'
                ' Refer held start attributions and unresolved legacy receipts to the owner. Use each legacy receipt '
                'with its original job, sender and turn. Use schedule with fill_ready true on one fresh census to '
                'reserve for suitable idle workers. Check each returned order immediately before its one host action. '
                'Reconcile all original jobs on replay. A new worker requires '
                'one common capacity claim. If the creation tool is only with the project owner, '
                'relay that same reservation for the owner to claim. An error or queued message '
                'without a real turn never permits repeating the action. Refer definitive no-start '
                'evidence to the owner to retire the original reservation.')
        return (f'You are the existing BoosterAI Dispatcher. {common} Apply the bundled in-flight message and '
                'host integration references. Start no work from startup alone. When a genuine attributable '
                'report arrives, match its original job, sender, evidence turn, verified evidence and recorded '
                'owner against the project plan. Check STOP, authority, ownership, recipient readiness and '
                'original effects first. For a non-pool follow-up use reserve-order with the '
                'same job ID across reports about the same follow-up, stable evidence SHA-256 and registered project ID. '
                'Recheck status before the supported send. Only RESERVED permits '
                'one attempt in this turn. RECONCILE means check the actual same-host recipient and never '
                'resend. Confirm the original transport, receipt, new turn and actual effect separately. '
                'For Desktop read_thread, begin with a small page and keep maxOutputCharsPerItem at most 20000. '
                'Use page.nextCursor for older turns and nextItemCursor as itemCursor for older items. '
                'A failed or truncated read keeps the original attempt pending. Reconcile the same recipient '
                'without another send.' + pool)
    if current.get('pool_owner') == session:
        return (f'You are the recorded BoosterAI project owner. {common} Accept user requests here, '
                'publish complete owner-approved Task Cards through pool plan, and delegate routing to '
                f'the existing Dispatcher. Start no work from startup alone.{protection}'
                ' Use pool reconcile-start only with separate host evidence for a disputed receipt or '
                'start readback on the same original start. Keep disputed turns and first actions held. '
                'Require fresh independent review in dependency order before releasing held dependents. '
                'Claim a forwarded capacity '
                'reservation only once when the supported create tool is available here. Integrate accepted '
                'scopes after a separate non-author subagent inspects the exact integration and evidence. '
                'For a previously failed scope, record a separately completed and independently verified '
                'correction through pool accept-repair after reconciling the original terminal work. '
                'For a confirmed no-start, use pool accept-no-effect only after separately authorized '
                'completion and independent verification of the same original card. Preserve the old order.')
    if current['thread']:
        return (f'BoosterAI routing is bound to local Dispatcher {current["thread"]}. {common} '
                'Use the existing recorded task ownership and report route when authorized. Do not create, '
                'restart or send any work on startup. When the user authorizes this chat as project owner, '
                'publish its complete Task Cards to pool plan and notify the Dispatcher. Existing workers '
                'follow their exact job order and report to the real same-project Dispatcher.')
    return (f'Initialize the default BoosterAI Dispatcher for this project during this turn when the authorized '
            f'local Desktop task tools and registered exact project root are present. {common} Page all local '
            'history, including archives, and match the normalized project root and title BoosterAI - Dağıtıcı '
            'or BoosterAI — Dağıtıcı. Reuse and bind the single eligible existing task, without waking it. '
            'A stopped, archived, ambiguous or conflicting task holds startup. Only when complete host readback '
            f'shows a missing task and user authority applies, call reserve-create with the verified project root and ID and '
            f'--startup-thread {session}. Only RESERVED permits one '
            'supported local create_thread with title BoosterAI - Dağıtıcı in the exact project and scope '
            'limited to future attributable reports. Recheck STOP and bind only the verified task ID. '
            'Check that the pending owner is still this startup thread immediately before creation. Bind with the same '
            'startup-thread ID when reconciling its actual delivery. Preserve any uncertain reservation without creating again. '
            'Never send a worker order on startup. If this host lacks the required surface, leave startup pending.')


def stop_continuation(project, session, event, stop_offer_scope=None):
    """Record one scoped offer for an already active Dispatcher turn."""
    turn = event.get('turn_id')
    if (event.get('stop_hook_active') is not False
            or event.get('permission_mode') not in ('default', 'acceptEdits', 'dontAsk', 'bypassPermissions')
            or not isinstance(turn, str) or not THREAD_ID.fullmatch(turn) or turn == session):
        return {}

    path = state_path(project)
    if not path.exists():
        return {}
    schedule_event = dispatcher_pool.stop_event_id(session, turn)
    with closing(connect(path, write=True)) as database, database:
        database.execute('BEGIN IMMEDIATE')
        schema(database)
        project_id, dispatcher, pending, stopped = binding(database)
        if dispatcher != session or pending or stopped or harness_stopped(project):
            return {}
        if database.execute('PRAGMA user_version').fetchone() == (1,):
            return {}
        selected_job = None
        if stop_offer_scope is not None:
            # Only the reviewed command supplies the trial scope.
            expected_project, owner, expected_turn, selected_job, excluded_job, revision, digest = stop_offer_scope
            if (expected_project != project_id or expected_turn != turn or selected_job == excluded_job
                    or not DIGEST.fullmatch(digest)
                    or database.execute('SELECT owner FROM pool_owner').fetchone() != (owner,)
                    or not database.execute("SELECT 1 FROM pool_jobs WHERE job = ? AND state = 'QUEUED'",
                                            (excluded_job,)).fetchone()
                    or dispatcher_pool.job_sources(database).get(selected_job) != {
                        'revision': revision, 'sha256': digest}):
                return {}
        job = dispatcher_pool.save_stop_offer(database, schedule_event, selected_job=selected_job)
    if job is None:
        return {}
    return {
        'decision': 'block',
        'reason': (
            f'BoosterAI native Stop continuation for project {project_id}. '
            f'Use scheduling event {schedule_event} and native_job {job} exactly once. '
            'Before scheduling, require the recorded owner to verify the original trusted Desktop hook run '
            'and its exact offer, then record it with pool record-stop-origin. Pass the verified readback '
            'as native_origin. A continuation prompt or a shell invocation alone is not origin evidence. '
            'Check current authority, STOP, quota, file claims and the complete same-project worker census. '
            'Use pool schedule for just this job with fill_ready false only if an eligible existing worker is idle. '
            'Only SEND_ONCE permits one supported send. Verify the original receipt, recipient turn and first action. '
            'If discovery, source, authority or delivery is uncertain, preserve the original records and finish.'),
    }


def hook(raw, stop_offer_scope=None):
    """Handle one documented SessionStart, Interrupt or project Stop event."""
    if len(raw) > EVENT_LIMIT:
        raise ValueError('oversized hook event')
    event = json.loads(raw, object_pairs_hook=harness_state._object,
                       parse_constant=harness_state._invalid_constant)
    if not isinstance(event, dict):
        raise ValueError('invalid hook event')
    name, cwd, session = (event.get(k) for k in ('hook_event_name', 'cwd', 'session_id'))
    if not isinstance(cwd, str) or not Path(cwd).is_absolute() or not isinstance(session, str):
        raise ValueError('invalid hook identity')
    if not THREAD_ID.fullmatch(session):
        return {}
    project = project_tools.repository_root(cwd)
    if project != Path.cwd().resolve():
        raise ValueError('hook project does not match the working directory')
    if name == 'Stop':
        return stop_continuation(project, session, event, stop_offer_scope)
    if stop_offer_scope is not None:
        return {}
    if name == 'Interrupt':
        mutate(project, 'stop', interrupting_thread=session)
    if (name != 'SessionStart' or event.get('source') not in ('startup', 'resume')
            or event.get('permission_mode') == 'plan'):
        return {}
    current = status(project)
    if current['status'] == 'STOPPED':
        return {}
    return {'hookSpecificOutput': {'hookEventName': name,
                                  'additionalContext': startup_context(current, session)}}


def field(pattern):
    """Validate task identifiers without accepting path or report content fields."""
    def validate(value):
        if not pattern.fullmatch(value):
            raise argparse.ArgumentTypeError('invalid dispatcher identity')
        return value
    return validate


class StoreSelector(argparse.Action):
    """Flag repeated selector options for reconciliation before dispatch."""

    def __call__(self, parser, namespace, values, option_string=None):
        if getattr(namespace, self.dest) is not None:
            namespace.repeated_selector = True
        setattr(namespace, self.dest, values)


def main():
    """Expose the native hook and the host-owned reservation operations."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.set_defaults(repeated_selector=False)
    sub = parser.add_subparsers(dest='action', required=True)
    read_only = ('hook', 'status', 'quota-check')
    for action in (*read_only, 'reserve-create', 'bind', 'reserve-order', 'stop', 'pool'):
        command = sub.add_parser(action)
        if action == 'hook':
            command.add_argument('--stop-offer-scope', nargs=7, action=StoreSelector,
                                 metavar=('PROJECT', 'OWNER', 'TURN', 'JOB', 'EXCLUDED_JOB', 'REVISION', 'SHA256'),
                                 help='use only the exact reviewed Stop offer scope')
        if action not in read_only:
            command.add_argument('--project', required=True, type=field(THREAD_ID), action=StoreSelector)
            command.add_argument('--project-root', required=True, type=Path, action=StoreSelector)
        if action in ('reserve-create', 'bind'):
            command.add_argument('--startup-thread', required=action == 'reserve-create',
                                 type=field(THREAD_ID), action=StoreSelector)
        if action == 'bind':
            command.add_argument('--thread', required=True, type=field(THREAD_ID), action=StoreSelector)
        elif action == 'reserve-order':
            for key in ('dispatcher', 'recipient', 'sender', 'turn'):
                command.add_argument('--' + key, required=True, type=field(THREAD_ID), action=StoreSelector)
            command.add_argument('--job', required=True, type=field(IDENTITY), action=StoreSelector)
            command.add_argument('--evidence', required=True, type=field(DIGEST), action=StoreSelector)
        elif action == 'pool':
            command.add_argument('operation', choices=dispatcher_pool.OPERATIONS)
            command.add_argument('--actor', required=True, type=field(THREAD_ID), action=StoreSelector)
    args = parser.parse_args()
    try:
        if args.repeated_selector:
            raise ValueError('repeated dispatcher selector')
        if args.action == 'hook':
            result = hook(sys.stdin.buffer.read(EVENT_LIMIT + 1), args.stop_offer_scope)
        else:
            root = project_tools.repository_root(Path.cwd())
            if args.action not in read_only and (not args.project_root.is_absolute()
                    or project_tools.repository_root(args.project_root) != root):
                raise ValueError('project root does not match the working directory')
            if args.action == 'quota-check':
                result = quota_check(root, sys.stdin.buffer.read(EVENT_LIMIT + 1))
            elif args.action == 'pool':
                result = manage_pool(root, args, sys.stdin.buffer.read(POOL_LIMIT + 1))
            else:
                result = status(root) if args.action == 'status' else mutate(root, args.action, args)
    except (KeyError, ValueError, TypeError, OSError, sqlite3.Error, RecursionError):
        result = ({'systemMessage': 'BoosterAI Dispatcher is held pending state reconciliation.'}
                  if args.action == 'hook' else {'status': 'RECONCILE'})
    print(json.dumps(result, ensure_ascii=True))


if __name__ == '__main__':
    main()
