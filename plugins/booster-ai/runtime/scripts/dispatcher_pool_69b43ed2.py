"""Reserve local Desktop task effects for the existing project Dispatcher."""

from collections import Counter
from datetime import datetime
import hashlib
import json
import re
import sqlite3

import task_cards_a61e2c97 as task_cards


THREAD = re.compile(r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}')
REFERENCE = re.compile(r'[A-Za-z0-9_.:-]{1,160}')
STOP_HOOK_RUN = re.compile(r'stop:(?:0|[1-9][0-9]{0,18}):(?=\S)[^\x00-\x1f\x7f-\x9f\ud800-\udfff]+')
STOP_HOOK_DEFINITION = re.compile(r'sha256:[0-9a-f]{64}')
STOP_OCCURRENCE_PREFIX = 'codex-stop-occurrence:'
UTC = re.compile(r'\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?Z', re.ASCII)
OPERATIONS = ('plan', 'inspect', 'protect-history', 'schedule', 'schedule-selected',
              'claim-create', 'observe', 'close-unstarted',
              'report', 'accept', 'accept-repair', 'accept-no-effect', 'reconcile-review', 'reconcile-trigger',
              'reconcile-start', 'record-stop-origin')
REVIEW_SCHEMA = 4
TRANSPORT_HISTORY_SCHEMA = 5
REPAIR_ACCEPTANCE_SCHEMA = 6
NO_EFFECT_ACCEPTANCE_SCHEMA = 7
LEGACY_ORDER_BINDINGS_SCHEMA = 8
HISTORICAL_NO_START_SCHEMA = 9
OWN_EVENT_NO_START_SCHEMA = 10
ATTEMPT_PROVENANCE_SCHEMA = 11
READY_BATCH_SCHEMA = 12
CROSS_EVENT_ATTEMPT_SCHEMA = 13
TERMINAL_TRIGGER_SCHEMA = 14
START_ATTRIBUTION_SCHEMA = 15
START_RECONCILIATION_SCHEMA = 16
START_ROLE_SCHEMA = 17
START_ORDER_SCHEMA = 18
START_TRANSPORT_SCHEMA = 19
RESULT_ORDER_SCHEMA = 20
REVIEW_READBACK_ORDER_SCHEMA = 21
NATIVE_STOP_OFFER_SCHEMA = 22


def require(condition):
    if not condition:
        raise ValueError('invalid or conflicting Dispatcher pool evidence')


def identity(value, pattern=REFERENCE):
    require(isinstance(value, str) and pattern.fullmatch(value))
    return value


def parse_started_at(value):
    """Parse the validated UTC wire timestamp on all supported runtimes."""
    stamp = identity(value, UTC)
    fmt = '%Y-%m-%dT%H:%M:%S.%f%z' if '.' in stamp else '%Y-%m-%dT%H:%M:%S%z'
    return datetime.strptime(stamp, fmt)


def encode(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False)


def legacy_order_key(job, sender, turn):
    """Derive the unchanged receipt key from the original legacy order identity."""
    original = [identity(job), identity(sender, THREAD), identity(turn, THREAD)]
    return hashlib.sha256(encode(original).encode('ascii')).hexdigest()


def legacy_order_jobs(database):
    """Read the original receipt keys and any proven job bindings."""
    if not database.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' "
                            "AND name = 'pool_legacy_orders'").fetchone():
        return dict.fromkeys(report for report, in database.execute('SELECT report FROM orders'))
    return dict(database.execute('SELECT orders.report, binding.job FROM orders '
                                 'LEFT JOIN pool_legacy_orders AS binding USING (report)'))


def legacy_order_proofs(database):
    """Keep earlier order reservations and owner readbacks attributable to their original roles."""
    proofs = {evidence for evidence, in database.execute('SELECT evidence FROM orders')}
    proofs.update(readback for readback, in database.execute(
        'SELECT legacy_readback FROM pool_owner WHERE legacy_readback IS NOT NULL'))
    if database.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' "
                        "AND name = 'pool_legacy_orders'").fetchone():
        proofs.update(readback for readback, in database.execute(
            'SELECT readback FROM pool_legacy_orders WHERE readback IS NOT NULL'))
    return proofs


def inspect_legacy_orders(database, jobs=()):
    """Expose unresolved keys and overlapping jobs to the recorded pool roles."""
    legacy = legacy_order_jobs(database)
    unresolved = sorted(report for report, job in legacy.items() if job is None)
    conflicts = sorted(set(legacy.values()).intersection(jobs))
    result = {}
    if unresolved:
        result['legacy_orders_unresolved'] = unresolved
    if conflicts:
        result['legacy_job_conflicts'] = conflicts
    return result


def bind_legacy_job(database, report, job, readback=None):
    """Save job attribution in the same transaction as its legacy receipt or reconciliation."""
    database.execute('CREATE TABLE IF NOT EXISTS pool_legacy_orders '
                     '(report TEXT PRIMARY KEY, job TEXT NOT NULL, readback TEXT)')
    database.execute('INSERT INTO pool_legacy_orders VALUES (?, ?, ?)', (report, job, readback))
    version = database.execute('PRAGMA user_version').fetchone()[0]
    if 1 < version < LEGACY_ORDER_BINDINGS_SCHEMA:
        database.execute(f'PRAGMA user_version = {LEGACY_ORDER_BINDINGS_SCHEMA}')


def reconcile_legacy_orders(database, request):
    """Require complete original attribution before enabling pool scheduling."""
    saved = legacy_order_jobs(database)
    supplied = request.get('legacy_orders', [])
    require(isinstance(supplied, list))
    for order in supplied:
        require(isinstance(order, dict) and set(order) == {'job', 'sender', 'turn'})
        report = legacy_order_key(order['job'], order['sender'], order['turn'])
        job = order['job']
        require(report in saved and saved[report] in (None, job))
        if saved[report] is None:
            readback = identity(request['legacy_readback'])
            require(readback not in terminal_trigger_proofs(database, include_events=True)
                    | retained_start_evidence(database, include_replaced=False))
            bind_legacy_job(database, report, job, readback)
            saved[report] = job
    require(None not in saved.values())
    if saved and database.execute('PRAGMA user_version').fetchone()[0] < LEGACY_ORDER_BINDINGS_SCHEMA:
        database.execute(f'PRAGMA user_version = {LEGACY_ORDER_BINDINGS_SCHEMA}')


def initialize(database, owner, legacy_readback):
    """Extend the existing binding and receipt database in its write transaction."""
    database.execute('CREATE TABLE pool_owner (owner TEXT NOT NULL, legacy_readback TEXT)')
    database.execute('INSERT INTO pool_owner VALUES (?, ?)', (owner, legacy_readback))
    database.execute('CREATE TABLE pool_workers (thread TEXT NOT NULL UNIQUE, stopped INTEGER NOT NULL DEFAULT 0)')
    database.execute('CREATE TABLE pool_jobs (job TEXT NOT NULL UNIQUE, card TEXT NOT NULL, '
                     "state TEXT NOT NULL DEFAULT 'QUEUED', worker TEXT, creator TEXT, "
                     'token TEXT UNIQUE, receipt TEXT, turn TEXT, first_action TEXT, started_at TEXT, '
                     'observation TEXT, report TEXT, audit TEXT)')
    database.execute('CREATE TABLE pool_events (event TEXT PRIMARY KEY, job TEXT NOT NULL)')
    database.execute('PRAGMA user_version = 2')


def save_plan(database, actor, dispatcher, request):
    """Append owner-approved cards and known workers without rescoping earlier work."""
    require(actor != dispatcher)
    bundle = task_cards.generate_cards(request['source'])
    reconcile_legacy_orders(database, request)
    workers = request['workers']
    require(isinstance(workers, list))
    waiting = database.execute("SELECT job FROM pool_jobs WHERE state = 'CREATE'").fetchone()
    for worker in workers:
        identity(worker, THREAD)
        require(worker not in (actor, dispatcher))
        if waiting:
            require(database.execute('SELECT thread FROM pool_workers WHERE thread = ?', (worker,)).fetchone())
        database.execute('INSERT INTO pool_workers (thread) VALUES (?) ON CONFLICT DO NOTHING', (worker,))
    cards = {card['id']: encode(card) for card in bundle['cards']}
    for job, saved in database.execute('SELECT job, card FROM pool_jobs'):
        require(cards.get(job) == saved)
    database.execute('CREATE TABLE IF NOT EXISTS pool_job_sources '
                     '(job TEXT PRIMARY KEY, revision TEXT NOT NULL, sha256 TEXT NOT NULL)')
    for job, card in cards.items():
        identity(job)
        inserted = database.execute('INSERT INTO pool_jobs (job, card) VALUES (?, ?) ON CONFLICT DO NOTHING',
                                    (job, card))
        if inserted.rowcount == 1:
            database.execute('INSERT INTO pool_job_sources VALUES (?, ?, ?)',
                             (job, bundle['source_revision'], bundle['source_sha256']))
    return {'status': 'PLANNED', 'plan': bundle['source_sha256'], 'jobs': list(cards)}


def job_sources(database):
    """Read original plan bindings without assigning them to pre-upgrade jobs."""
    exists = database.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' "
                              "AND name = 'pool_job_sources'").fetchone()
    if not exists:
        return {}
    return {job: {'revision': revision, 'sha256': sha256}
            for job, revision, sha256 in database.execute('SELECT job, revision, sha256 FROM pool_job_sources')}


def pool_turn_history(database):
    """Return the latest turn per worker and all recorded pool turn IDs."""
    latest = {}
    invalid = set()
    recorded = set()
    for worker, turn, stamp in database.execute(
        'SELECT worker, turn, started_at FROM pool_jobs WHERE turn IS NOT NULL'
    ):
        recorded.add(turn)
        try:
            started = parse_started_at(stamp)
        except ValueError:
            invalid.add(worker)
            continue
        previous = latest.get(worker)
        if previous is None or started > previous[0]:
            latest[worker] = (started, turn)
        elif started == previous[0]:
            latest[worker] = (started, None)
    latest_turns = {worker: None if worker in invalid else latest[worker][1]
                    for worker in latest.keys() | invalid}
    if database.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' "
                        "AND name = 'pool_worker_turns'").fetchone():
        heads = database.execute(
            'SELECT head.worker, job.turn, job.started_at FROM pool_worker_turns AS head '
            'LEFT JOIN pool_jobs AS job ON job.worker = head.worker AND job.turn = head.turn')
        for worker, turn, stamp in heads:
            # A saved head breaks timestamp ties. Older conflicting heads hold the worker.
            matches_latest = (turn is not None and worker not in invalid
                              and parse_started_at(stamp) == latest[worker][0])
            latest_turns[worker] = turn if matches_latest else None
    return latest_turns, recorded


def candidates(database, request, job, history):
    """Check a complete same-project Desktop census and find available workers."""
    latest, recorded = history
    identity(request['census'])
    actual = request['workers']
    known = dict(database.execute('SELECT thread, stopped FROM pool_workers ORDER BY rowid'))
    require(request['complete'] is True and isinstance(actual, dict) and set(actual) == set(known))
    active_turns = Counter(observation.get('turn') for observation in actual.values()
                           if observation['state'] == 'active' and isinstance(observation.get('turn'), str))
    claimed = {row[0] for row in database.execute(
        "SELECT worker FROM pool_jobs WHERE state IN ('SEND', 'CREATE', 'STARTED')")}
    idle = []
    unknown = False
    for worker in known:
        observation = actual[worker]
        require(isinstance(observation['eligible'], list))
        state = observation['state']
        require(state in ('idle', 'active', 'held', 'unknown'))
        if job not in observation['eligible'] or known[worker]:
            continue
        latest_turn = latest.get(worker)
        if worker in latest and (latest_turn is None or observation.get('last_pool_turn') != latest_turn):
            unknown = True
            continue
        if state == 'active':
            active_turn = identity(observation['turn'], THREAD)
            if active_turns[active_turn] > 1 or (active_turn in recorded and active_turn != latest_turn):
                unknown = True
        elif state == 'idle' and worker not in claimed:
            identity(observation['readback'])
            idle.append(worker)
        else:
            unknown = True
    return idle, unknown


def blocked_paths(request):
    """Normalize file claims from the authoritative non-pool work inventory."""
    files = request['blocked_files']
    require(isinstance(files, list))
    return {task_cards._key(task_cards._CORE._relative(path)) for path in files}


def conflicts(card, blocked):
    """Hold intersecting claims including aliases of parent and descendant paths."""
    paths = {task_cards._key(path) for path in (*card['read_files'], *card['file_owners'])}
    return any(path == claim or path.startswith(claim + '/') or claim.startswith(path + '/')
               for path in paths for claim in blocked)


def review_dependents(rows, roots):
    """Find the reviewed jobs depending on the given roots, including the roots."""
    affected = set(roots)
    if not affected:
        return affected
    dependents = {}
    for job, raw, _, _ in rows:
        for prerequisite in json.loads(raw)['depends_on']:
            dependents.setdefault(prerequisite, []).append(job)
    pending = list(affected)
    while pending:
        for job in dependents.get(pending.pop(), ()):
            if job not in affected:
                affected.add(job)
                pending.append(job)
    return affected


def review_rows(database):
    return database.execute(
        "SELECT job, card, state, audit FROM pool_jobs WHERE state IN ('ACCEPTED', 'REVIEW_REQUIRED')").fetchall()


def held_acceptances(database, *, no_start_holds=None, start_holds=None):
    """Find conflicting and outstanding reviews and their reviewed dependents."""
    if no_start_holds is None:
        readback_holds, attempt_holds, _ = historical_no_start_holds(database)
        no_start_holds = readback_holds | attempt_holds
    if start_holds is None:
        start_holds, *_ = historical_start_holds(database)
    reviews = review_rows(database)
    work = recorded_work_evidence(database)
    history = review_history(database)
    non_review = work | {entry['readback'] for entry in history}
    conflicting = {(entry['job'], entry['replacement']) for entry in history if entry['readback'] in work}
    disputed = (no_start_holds | start_holds | historical_result_order_holds(database)
                | historical_review_order_holds(database))
    roots = {job for job, _, state, audit in reviews
             if state == 'REVIEW_REQUIRED' or job in disputed}
    for job, _, _, audit in reviews:
        if audit is not None:
            evidence = json.loads(audit)['evidence']
            if evidence in non_review or (job, evidence) in conflicting:
                roots.add(job)
    return review_dependents(reviews, roots)


def ready_cards(database, request):
    """Yield queued cards and unclaimed capacity in order if their prerequisites still pass."""
    legacy_jobs = set(legacy_order_jobs(database).values())
    require(None not in legacy_jobs)
    rows = list(database.execute('SELECT job, card, state, token FROM pool_jobs ORDER BY rowid'))
    accepted = {job for job, _, state, _ in rows if state == 'ACCEPTED'} - held_acceptances(database)
    blocked = blocked_paths(request)
    for job, raw, state, token in rows:
        if state in ('QUEUED', 'CAPACITY') and job not in legacy_jobs:
            card = json.loads(raw)
            if set(card['depends_on']) <= accepted and not conflicts(card, blocked):
                yield job, card, state, token


def stop_event_id(dispatcher, turn):
    """Bind an event key to one exact original Dispatcher turn."""
    require(dispatcher != turn)
    return f'codex-stop:{identity(dispatcher, THREAD)}:{identity(turn, THREAD)}'


def stop_ready_job(database, *, selected_job=None):
    """Find a source-bound queued job for which a registered worker could be available."""
    worker = database.execute(
        'SELECT 1 FROM pool_workers AS w WHERE stopped = 0 AND NOT EXISTS ('
        "SELECT 1 FROM pool_jobs AS j WHERE j.worker = w.thread AND j.state IN ('SEND', 'CREATE', 'STARTED'))"
    ).fetchone()
    if not worker:
        return None
    sources = job_sources(database)
    return next((identity(job) for job, _, state, _ in ready_cards(database, {'blocked_files': []})
                 if state == 'QUEUED' and job in sources
                 and (selected_job is None or job == selected_job)), None)


def stop_offer(database, event):
    """Read the immutable job and any independently recorded native origin."""
    if database.execute('PRAGMA user_version').fetchone()[0] < NATIVE_STOP_OFFER_SCHEMA:
        return None
    return database.execute('SELECT job, hook_run, readback FROM pool_stop_offers WHERE event = ?',
                            (event,)).fetchone()


def save_stop_offer(database, event, *, selected_job=None):
    """Bind the first offer even if the host later waits or transport never starts."""
    if stop_offer(database, event) is not None or database.execute(
            'SELECT 1 FROM pool_events WHERE event = ?', (event,)).fetchone():
        return None
    job = stop_ready_job(database, selected_job=selected_job)
    if job is None:
        return None
    if database.execute('PRAGMA user_version').fetchone()[0] < NATIVE_STOP_OFFER_SCHEMA:
        enable_event_batches(database)
        database.execute('CREATE TABLE pool_stop_offers (event TEXT NOT NULL PRIMARY KEY, job TEXT NOT NULL, '
                         'hook_run TEXT UNIQUE, readback TEXT UNIQUE, '
                         'CHECK ((hook_run IS NULL) = (readback IS NULL)))')
        database.execute(f'PRAGMA user_version = {NATIVE_STOP_OFFER_SCHEMA}')
    database.execute('INSERT INTO pool_stop_offers (event, job) VALUES (?, ?)', (event, job))
    return job


def record_stop_origin(database, dispatcher, request):
    """Bind an independently verified Desktop hook occurrence to its persisted offer.

    The registered owner must check the original trusted same-Desktop hook
    lifecycle or a supported equivalent for this session, turn, event and job.
    The owner binds the raw run ID and the exact project hook definition hash
    to that event and supplies a distinct original readback reference.
    Copied prompts, reconstructed payloads and scheduler events do not qualify.
    The CLI records that attribution; it cannot authenticate Desktop input.
    """
    require(set(request) == {'event', 'job', 'session', 'turn', 'hook_run', 'hook_definition', 'readback'})
    event, job = identity(request['event']), identity(request['job'])
    session, turn = identity(request['session'], THREAD), identity(request['turn'], THREAD)
    require(session == dispatcher and event == stop_event_id(session, turn))
    hook_run = identity(request['hook_run'], STOP_HOOK_RUN)
    definition = identity(request['hook_definition'], STOP_HOOK_DEFINITION)
    readback = identity(request['readback'])
    require(not readback.startswith(STOP_OCCURRENCE_PREFIX)
            and readback not in {event, job, session, turn, hook_run, definition})
    offered = stop_offer(database, event)
    if offered is None or tuple(offered) != (job, None, None):
        return {'status': 'RECONCILE'}
    # A raw run ID names a definition and can recur on another turn.
    # The existing hook_run column stores the derived local occurrence key.
    bound = encode([event, job, hook_run, definition]).encode('ascii')
    occurrence = STOP_OCCURRENCE_PREFIX + hashlib.sha256(bound).hexdigest()
    require_unused_proof(database, occurrence, readback)
    require(not database.execute('SELECT 1 FROM pool_stop_offers '
                                 'WHERE hook_run IN (?, ?) OR readback IN (?, ?)',
                                 (occurrence, readback, occurrence, readback)).fetchone())
    database.execute('UPDATE pool_stop_offers SET hook_run = ?, readback = ? WHERE event = ?',
                     (occurrence, readback, event))
    return {'status': 'ORIGIN_RECORDED', 'event': event, 'job': job}


def work_order(job, token, card, *, source=None):
    """Carry the stable marker and original plan binding to the worker."""
    order = {
        'job': job, 'reservation': token, 'marker': f'BoosterAI pool {job} {token}',
        'card': card,
        'instructions': ('Work only on the assigned contract and declared files. Use distinct child '
                         'agents for independent research, development or review when applicable. '
                         'Keep their parent turn and agent IDs separate from this Desktop task. '
                         'Report original command, result, revision and effects to the Dispatcher '
                         'in this turn. Release the task after delivery and await another work order.'),
    }
    if source is not None:
        order['source'] = source
        order['instructions'] += ' Verify the approved source revision and Task Cards digest before work.'
    return order


def assign(database, job, worker):
    database.execute("UPDATE pool_jobs SET state = 'SEND', worker = ? WHERE job = ?", (worker, job))


def pending_interrupts(database):
    """Keep early interrupts associated with the unresolved creation only."""
    database.execute('CREATE TABLE IF NOT EXISTS pool_interrupts (token TEXT, worker TEXT, '
                     'PRIMARY KEY (token, worker))')


def interrupt_peer(database, worker):
    """Record a known worker STOP or a possible STOP before creation readback."""
    result = database.execute('UPDATE pool_workers SET stopped = 1 WHERE thread = ?', (worker,))
    if result.rowcount:
        return {'status': 'STOPPED'}
    pending = database.execute("SELECT token FROM pool_jobs WHERE state = 'CREATE'").fetchone()
    if not pending:
        return {'status': 'UNRELATED'}
    pending_interrupts(database)
    database.execute('INSERT INTO pool_interrupts VALUES (?, ?) ON CONFLICT DO NOTHING', (pending[0], worker))
    return {'status': 'RECONCILE'}


def enable_event_batches(database):
    """Allow one original event to bind several jobs without losing earlier reservations."""
    if database.execute('PRAGMA user_version').fetchone()[0] >= READY_BATCH_SCHEMA:
        return
    database.execute('CREATE TABLE pool_event_batch (event TEXT NOT NULL, job TEXT NOT NULL, '
                     'PRIMARY KEY (event, job))')
    database.execute('INSERT INTO pool_event_batch SELECT event, job FROM pool_events ORDER BY rowid')
    database.execute('DROP TABLE pool_events')
    database.execute('ALTER TABLE pool_event_batch RENAME TO pool_events')
    database.execute(f'PRAGMA user_version = {READY_BATCH_SCHEMA}')


def terminal_triggers(database):
    """Read the closure source and optional owner chronology proof of each event."""
    if not database.execute("SELECT 1 FROM sqlite_master WHERE name = 'pool_terminal_triggers'").fetchone():
        return {}
    return {event: (job, proof) for event, job, proof in database.execute(
        'SELECT event, job, proof FROM pool_terminal_triggers ORDER BY rowid')}


def terminal_trigger_proofs(database, *, include_events=False):
    triggers = terminal_triggers(database)
    proofs = {proof for _, proof in triggers.values() if proof is not None}
    return proofs | triggers.keys() if include_events else proofs


def save_terminal_trigger(database, event, job, proof=None):
    """Bind the terminal source before its event can be replayed or borrowed."""
    enable_event_batches(database)
    database.execute('CREATE TABLE IF NOT EXISTS pool_terminal_triggers ('
                     'event TEXT NOT NULL PRIMARY KEY, job TEXT NOT NULL, proof TEXT UNIQUE)')
    database.execute('INSERT INTO pool_terminal_triggers VALUES (?, ?, ?)', (event, job, proof))
    if database.execute('PRAGMA user_version').fetchone()[0] < TERMINAL_TRIGGER_SCHEMA:
        database.execute(f'PRAGMA user_version = {TERMINAL_TRIGGER_SCHEMA}')


def terminal_sources(database, event):
    return [job for job, raw in database.execute(
        'SELECT job, observation FROM pool_jobs WHERE observation IS NOT NULL')
        if json.loads(raw).get('no_effect', {}).get('readback') == event]


def reserve_next(database, request, event, *, additional=False, native_job=None,
                 selected_job=None):
    """Find and reserve the next eligible order using the existing scheduling rules."""
    capacity = database.execute(
        "SELECT job FROM pool_jobs WHERE state IN ('CAPACITY', 'CREATE')").fetchone()
    growth = None
    held = None
    worker = None
    history = pool_turn_history(database)
    for job, card, state, token in ready_cards(database, request):
        if selected_job is not None and (job != selected_job or state != 'QUEUED'):
            continue
        if native_job is not None and (job != native_job or state != 'QUEUED'):
            continue
        idle, unknown = candidates(database, request, job, history)
        if idle:
            worker = idle[0]
            break
        if selected_job is not None or native_job is not None or state == 'CAPACITY':
            continue
        if growth is None and not unknown and not capacity:
            growth = job, card
        if held is None:
            held = job
    else:
        if selected_job is not None or native_job is not None:
            return {'status': 'WAIT'}
        if growth is None:
            pending = database.execute(
                "SELECT job FROM pool_jobs WHERE state IN ('CREATE', 'SEND', 'CAPACITY') "
                "ORDER BY CASE state WHEN 'CREATE' THEN 0 WHEN 'SEND' THEN 1 ELSE 2 END, rowid LIMIT 1"
            ).fetchone()
            if pending:
                return {'status': 'RECONCILE', 'job': pending[0]}
            if held is not None:
                return {'status': 'RECONCILE', 'job': held}
            return {'status': 'WAIT'}
        job, card = growth
        state = 'QUEUED'
    if state == 'QUEUED':
        token = hashlib.sha256(encode([job, card]).encode('utf-8')).hexdigest()
        database.execute("UPDATE pool_jobs SET state = 'CAPACITY', token = ? WHERE job = ?", (token, job))
    require(token is not None)
    if additional:
        enable_event_batches(database)
    database.execute('INSERT INTO pool_events VALUES (?, ?)', (event, job))
    order = work_order(job, token, card, source=job_sources(database).get(job))
    if worker:
        assign(database, job, worker)
        return {'status': 'SEND_ONCE', 'worker': worker, **order}
    return {'status': 'CAPACITY', **order}


def schedule(database, request, dispatcher, *, selected_job=None):
    """Reserve once per event or fill the eligible idle workers on one authenticated census."""
    event = identity(request['event'])
    fill_ready = request.get('fill_ready', False)
    require(type(fill_ready) is bool)
    native_job = None
    if event.casefold().startswith('codex-stop:'):
        parts = event.split(':')
        require(len(parts) == 3 and event == stop_event_id(dispatcher, parts[2]) and not fill_ready)
        native_job = identity(request['native_job'])
    else:
        require('native_job' not in request and 'native_origin' not in request)
    previous = [job for job, in database.execute(
        'SELECT job FROM pool_events WHERE event = ? ORDER BY rowid', (event,))]
    if previous:
        if fill_ready or len(previous) > 1:
            return {'status': 'RECONCILE', 'jobs': previous}
        return {'status': 'RECONCILE', 'job': previous[0]}
    require(event not in recorded_completion_evidence(database) | recorded_no_start_attempts(database)
            | terminal_trigger_proofs(database) | retained_start_evidence(database, include_replaced=False))
    sources = terminal_sources(database, event)
    if sources:
        readbacks, attempts, _ = historical_no_start_holds(database)
        require(len(sources) == 1 and sources[0] not in readbacks | attempts)
        require(event not in legacy_order_proofs(database))
    if native_job is not None:
        offered = stop_offer(database, event)
        if (offered is None or offered[0] != native_job or offered[2] is None
                or offered[2] != identity(request['native_origin'])):
            return {'status': 'RECONCILE'}
    order = reserve_next(database, request, event, native_job=native_job, selected_job=selected_job)
    if order['status'] not in ('SEND_ONCE', 'CAPACITY'):
        return order
    if sources:
        save_terminal_trigger(database, event, sources[0])
    if not fill_ready:
        return order
    orders = [order]
    while order['status'] == 'SEND_ONCE':
        order = reserve_next(database, request, event, additional=True, selected_job=selected_job)
        if order['status'] in ('SEND_ONCE', 'CAPACITY'):
            orders.append(order)
    return {'status': 'BATCH', 'orders': orders}


def claim_create(database, actor, dispatcher, row, request):
    """Give at most one actor the creation attempt, with another live idle check."""
    job, token, state = row['job'], row['token'], row['state']
    if state != 'CAPACITY' or not any(name == job for name, _, _, _ in ready_cards(database, request)):
        return {'status': 'RECONCILE', 'job': job}
    idle, unknown = candidates(database, request, job, pool_turn_history(database))
    card = json.loads(row['card'])
    order = work_order(job, token, card, source=job_sources(database).get(job))
    if idle:
        if actor != dispatcher:
            return {'status': 'USE_EXISTING', 'job': job}
        assign(database, job, idle[0])
        return {'status': 'SEND_ONCE', 'worker': idle[0], **order}
    if unknown:
        return {'status': 'RECONCILE', 'job': job}
    require(request['create_available'] is True)
    database.execute("UPDATE pool_jobs SET state = 'CREATE', creator = ? WHERE job = ?", (actor, job))
    return {'status': 'CREATE_ONCE', 'title': f'BoosterAI - Pool {token[:16]}', **order}


def own_order_events(database, job):
    """Read the events that reserved capacity or a send for this job."""
    return {event for event, in database.execute('SELECT event FROM pool_events WHERE job = ?', (job,))}


def historical_result_order_holds(database):
    """Find saved reports or reviews that reuse their own earlier order event."""
    held = set()
    rows = database.execute(
        'SELECT job.job, job.report, job.audit, event.event FROM pool_jobs AS job '
        'JOIN pool_events AS event ON event.job = job.job '
        'WHERE job.report IS NOT NULL OR job.audit IS NOT NULL')
    for job, report, audit, event in rows:
        if any(raw is not None and json.loads(raw)['evidence'] == event for raw in (report, audit)):
            held.add(job)
    return held


def historical_review_order_holds(database):
    """Hold a current reconciled review that borrowed its own job's order as effect readback."""
    exists = database.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'pool_review_history'").fetchone()
    if not exists:
        return set()
    rows = database.execute(
        'SELECT job.job, job.audit, history.replacement FROM pool_review_history AS history '
        'JOIN pool_events AS event ON event.job = history.job AND event.event = history.readback '
        'JOIN pool_jobs AS job ON job.job = history.job WHERE job.audit IS NOT NULL')
    return {job for job, audit, replacement in rows if json.loads(audit)['evidence'] == replacement}


def require_queue_item_owner(database, row, queue_item):
    """Hold a queue item already recorded for another job on this same task."""
    observations = database.execute(
        'SELECT observation FROM pool_jobs WHERE worker = ? AND job != ? AND observation IS NOT NULL',
        (row['worker'], row['job']))
    for raw, in observations:
        recorded = json.loads(raw)
        require(all(recorded.get(outcome, {}).get('queue_item') != queue_item
                    for outcome in ('queued', 'started')))


def observe(database, row, owner, dispatcher, request):
    """Hold ambiguous transport and bind only a matching actual turn and its effects."""
    job = row['job']
    if row['state'] not in ('SEND', 'CREATE'):
        return {'status': 'RECONCILE', 'job': job}
    evidence = identity(request['readback'])
    accepted_proofs, review_readbacks = reserved_review_evidence(database)
    attempts = recorded_no_start_attempts(database)
    reserved = accepted_proofs | review_readbacks | attempts | recorded_no_start_readbacks(database)
    foreign = {item for other, *_, items in start_evidence_rows(database) if other != job for item in items}
    bound = reserved | foreign
    require(evidence not in bound)
    outcome = request['outcome']
    require(outcome in ('error', 'queued', 'started'))
    observation = {'readback': evidence}
    previous = json.loads(row['observation']) if row['observation'] else {}
    if outcome == 'queued' or (outcome == 'started' and ('queued' in previous or 'queue_item' in request)):
        require(row['state'] == 'SEND' and request['worker'] == row['worker'])
        queue_item = identity(request['queue_item'])
        if 'queued' in previous:
            # A borrowed queue item remains tied to its original reservation and role.
            require(previous['queued']['queue_item'] == queue_item and queue_item not in accepted_proofs | attempts)
        else:
            require(queue_item not in reserved)
        require_queue_item_owner(database, row, queue_item)
        observation['queue_item'] = queue_item
    if outcome != 'started':
        saved = previous.get(outcome)
        if saved is None:
            previous[outcome] = observation
        else:
            later = saved.setdefault('later_readbacks', [])
            if evidence == saved['readback'] or evidence in later:
                return {'status': 'RECONCILE', 'job': job}
            later.append(evidence)
            if database.execute('PRAGMA user_version').fetchone()[0] < TRANSPORT_HISTORY_SCHEMA:
                database.execute(f'PRAGMA user_version = {TRANSPORT_HISTORY_SCHEMA}')
        database.execute('UPDATE pool_jobs SET observation = ? WHERE job = ?', (encode(previous), job))
        return {'status': 'RECONCILE', 'job': job}
    worker = identity(request['worker'], THREAD)
    require(worker not in (owner, dispatcher))
    known = database.execute('SELECT thread FROM pool_workers WHERE thread = ?', (worker,)).fetchone()
    require(not known if row['state'] == 'CREATE' else worker == row['worker'] and known)
    require(request['marker'] == work_order(job, row['token'], json.loads(row['card']))['marker'])
    receipt = identity(request['receipt'])
    turn = identity(request['turn'], THREAD)
    first = identity(request['first_action'])
    require(len({receipt, turn, evidence}) == 3 and not {receipt, turn} & bound)
    require(first not in (receipt, turn, evidence, observation.get('queue_item')))
    pending = pending_transport_readbacks(previous) | own_order_events(database, job)
    require(not {receipt, turn, evidence, first} & pending)
    require_unused_proof(database, first)
    started = request['started_at']
    started_time = parse_started_at(started)
    prior_starts = database.execute(
        'SELECT started_at FROM pool_jobs WHERE worker = ? AND turn IS NOT NULL', (worker,))
    require(all(parse_started_at(stamp) <= started_time for stamp, in prior_starts))
    require(not database.execute('SELECT 1 FROM pool_jobs WHERE turn = ? OR receipt = ?',
                                 (turn, receipt)).fetchone())
    if not known:
        pending_interrupts(database)
        held = database.execute('SELECT worker FROM pool_interrupts WHERE token = ? AND worker = ?',
                                (row['token'], worker)).fetchone()
        database.execute('INSERT INTO pool_workers (thread, stopped) VALUES (?, ?)', (worker, bool(held)))
        database.execute('DELETE FROM pool_interrupts WHERE token = ?', (row['token'],))
    previous['started'] = observation
    database.execute("UPDATE pool_jobs SET state = 'STARTED', worker = ?, receipt = ?, turn = ?, "
                     'first_action = ?, started_at = ?, observation = ? WHERE job = ?',
                     (worker, receipt, turn, first, started, encode(previous), job))
    # A worker's starts are serialized by its reservation. Host timestamps can tie.
    database.execute('CREATE TABLE IF NOT EXISTS pool_worker_turns '
                     '(worker TEXT NOT NULL PRIMARY KEY, turn TEXT NOT NULL)')
    database.execute('INSERT INTO pool_worker_turns VALUES (?, ?) '
                     'ON CONFLICT(worker) DO UPDATE SET turn = excluded.turn', (worker, turn))
    return {'status': 'STARTED', 'job': job, 'worker': worker, 'turn': turn}


def unclaimed_capacity_evidence(database, row, card, request):
    """Bind retirement to a held prerequisite or known legacy order for the same job."""
    require(all(row[field] is None for field in (
        'worker', 'creator', 'receipt', 'first_action', 'started_at', 'observation', 'report', 'audit')))
    require(request['disposition'] == 'unclaimed-capacity')
    require('attempt' not in request and 'queue_item' not in request)
    event = identity(request['event'])
    events = database.execute('SELECT event FROM pool_events WHERE job = ?', (row['job'],)).fetchall()
    require(len(events) == 1 and events[0][0] == event)
    require(set(card['depends_on']) & held_acceptances(database)
            or row['job'] in legacy_order_jobs(database).values())
    return {'disposition': 'unclaimed-capacity', 'event': event, 'attempt': None,
            'readback': identity(request['readback'])}


def unstarted_attempt_evidence(database, row, observations, request):
    """Validate the original no-start outcome for a claimed create or send."""
    disposition = request['disposition']
    if 'queued' in observations:
        require(disposition == 'canceled-before-delivery' and
                request['queue_item'] == observations['queued']['queue_item'])
        require_queue_item_owner(database, row, request['queue_item'])
    else:
        require(disposition == 'rejected-before-dispatch' and 'queue_item' not in request)
    attempt = identity(request['attempt'])
    require(attempt not in recorded_work_evidence(database, exclude_job=row['job']))
    return {'disposition': disposition, 'attempt': attempt, 'readback': identity(request['readback'])}


def close_unstarted(database, row, request):
    """Retire the original reservation after the owner verifies definitive no-start evidence."""
    require(row['state'] in ('CAPACITY', 'SEND', 'CREATE') and row['turn'] is None)
    require(request.get('worker') == row['worker'])
    card = json.loads(row['card'])
    require(request['marker'] == work_order(row['job'], row['token'], card)['marker'])
    observations = json.loads(row['observation']) if row['observation'] else {}
    if row['state'] == 'CAPACITY':
        evidence = unclaimed_capacity_evidence(database, row, card, request)
    else:
        evidence = unstarted_attempt_evidence(database, row, observations, request)
    readback = evidence['readback']
    require(readback not in recorded_work_evidence(database))
    require(not database.execute('SELECT 1 FROM pool_events WHERE event IN (?, ?)',
                                 (readback, evidence['attempt'])).fetchone())
    accepted_proofs, review_readbacks = reserved_review_evidence(database)
    require(not {readback, evidence['attempt']} & (accepted_proofs | review_readbacks))
    observations['no_effect'] = evidence
    database.execute("UPDATE pool_jobs SET state = 'NO_EFFECT', observation = ? WHERE job = ?",
                     (encode(observations), row['job']))
    if row['state'] == 'CREATE':
        pending_interrupts(database)
        database.execute('DELETE FROM pool_interrupts WHERE token = ?', (row['token'],))
    return {'status': 'NO_EFFECT', 'job': row['job']}


def observation_evidence(observations):
    """Return the item, first readback and later readbacks for each recorded outcome."""
    return {reference for event in observations.values()
            for reference in (event.get('queue_item'), event.get('readback'), *event.get('later_readbacks', ()))}


def pending_transport_readbacks(observations):
    """Keep a pending error or queue readback in its original evidence role."""
    return {reference for outcome in ('error', 'queued') if outcome in observations
            for reference in (observations[outcome]['readback'], *observations[outcome].get('later_readbacks', ()))}


def transport_evidence(receipt, first_action, observation):
    """Return the delivery, start and transport evidence already bound to a job."""
    observations = json.loads(observation) if observation else {}
    return {receipt, first_action} | observation_evidence(observations)


def recorded_results(database):
    """Read the original worker reports and reviews in this pool's ledger."""
    rows = database.execute('SELECT report, audit FROM pool_jobs '
                            'WHERE report IS NOT NULL OR audit IS NOT NULL')
    for report, audit in rows:
        yield json.loads(report) if report is not None else None, json.loads(audit) if audit is not None else None
    for entry in review_history(database):
        yield None, json.loads(entry['previous_audit'])


def recorded_review_evidence(database):
    """Keep original and replaced review items distinct from host transport."""
    return {audit['evidence'] for _, audit in recorded_results(database) if audit is not None}


def review_history(database):
    exists = database.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'pool_review_history'").fetchone()
    if not exists:
        return []
    return [{'job': job, 'previous_audit': audit, 'replacement': replacement, 'readback': readback}
            for job, audit, replacement, readback in database.execute(
                'SELECT job, audit, replacement, readback FROM pool_review_history ORDER BY rowid')]


def start_history(database):
    """Read the original and corrected start bindings retained by the owner."""
    exists = database.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'pool_start_history'").fetchone()
    if not exists:
        return []
    return [{'job': job, 'previous': json.loads(previous), 'replacement': json.loads(replacement),
             'attestation': attestation, 'previous_audit': audit}
            for job, previous, replacement, attestation, audit in database.execute(
                'SELECT job, previous, replacement, attestation, previous_audit FROM pool_start_history ORDER BY rowid')]


def retained_start_evidence(database, *, include_replaced=True):
    """Reserve attestations and preserve the roles of superseded start evidence."""
    history = start_history(database)
    evidence = {entry['attestation'] for entry in history}
    if include_replaced:
        evidence.update(value for entry in history for role, value in entry['previous'].items()
                        if value != entry['replacement'][role])
    return evidence


def correction_readbacks(audit):
    """Return evidence from separately completed work retained on an audit."""
    if audit is None:
        return ()
    if 'repair' in audit:
        return audit['repair']['terminal_readback'], audit['repair']['repair_evidence']
    if 'completion' in audit:
        return (audit['completion']['completion_evidence'],)
    return ()


def recorded_correction_evidence(database):
    """Protect accepted correction proofs from reuse as later host transport evidence."""
    version = database.execute('PRAGMA user_version').fetchone()[0]
    if version < REPAIR_ACCEPTANCE_SCHEMA:
        return set()
    reserved = {item for _, audit in recorded_results(database) if correction_readbacks(audit)
                for item in (audit['evidence'], *correction_readbacks(audit))}
    reserved.update(completion_review_readbacks(database))
    return reserved


def reserved_review_evidence(database):
    """Return accepted review proofs and distinct reconciliation effect readbacks."""
    accepted_proofs = recorded_review_evidence(database) | recorded_correction_evidence(database)
    readbacks = ({entry['readback'] for entry in review_history(database)} | terminal_trigger_proofs(database)
                 | retained_start_evidence(database))
    return accepted_proofs, readbacks


def completion_review_readbacks(database):
    """Keep current-effect readbacks distinct from reports and review evidence."""
    if database.execute('PRAGMA user_version').fetchone()[0] < NO_EFFECT_ACCEPTANCE_SCHEMA:
        return set()
    return {entry['readback'] for entry in review_history(database)
            if 'completion' in json.loads(entry['previous_audit'])}


def recorded_completion_evidence(database):
    """Keep completion proofs out of new scheduling events."""
    if database.execute('PRAGMA user_version').fetchone()[0] < NO_EFFECT_ACCEPTANCE_SCHEMA:
        return set()
    return completion_review_readbacks(database) | {
        item for _, audit in recorded_results(database)
        if audit is not None and 'completion' in audit
        for item in (audit['evidence'], audit['completion']['completion_evidence'])
    }


def recorded_transport_evidence(database, *, exclude_job=None):
    """Find identifiers from the original host operations for all pool jobs."""
    used = set()
    for turn, receipt, first, observation in database.execute(
        'SELECT turn, receipt, first_action, observation FROM pool_jobs WHERE job IS NOT ?', (exclude_job,)
    ):
        used.add(turn)
        used.update(transport_evidence(receipt, first, observation))
        if observation:
            used.add(json.loads(observation).get('no_effect', {}).get('attempt'))
    return used


def recorded_no_start_attempts(database):
    """Keep a retired host attempt out of later delivery and start evidence."""
    return {attempt for raw, in database.execute(
        'SELECT observation FROM pool_jobs WHERE observation IS NOT NULL')
        if (attempt := json.loads(raw).get('no_effect', {}).get('attempt')) is not None}


def recorded_no_start_readbacks(database):
    """Keep a definitive closure out of subsequent transport and start observations."""
    return {readback for raw, in database.execute(
        'SELECT observation FROM pool_jobs WHERE observation IS NOT NULL')
        if (readback := json.loads(raw).get('no_effect', {}).get('readback')) is not None}


def recorded_host_evidence(database):
    """Find host operation and later effect readback identifiers."""
    return (recorded_transport_evidence(database) | {entry['readback'] for entry in review_history(database)}
            | terminal_trigger_proofs(database) | retained_start_evidence(database))


def start_evidence_rows(database):
    """Read the global evidence on each job and the identifiers that establish its start."""
    for job, turn, receipt, first_action, observation, report in database.execute(
        'SELECT job, turn, receipt, first_action, observation, report FROM pool_jobs'
    ):
        observations = json.loads(observation) if observation else {}
        started = observations.get('started', {})
        # Queue item identifiers are scoped to the recipient task.
        work = {turn, receipt, first_action, observations.get('no_effect', {}).get('attempt')}
        for item in observations.values():
            work.add(item.get('readback'))
            work.update(item.get('later_readbacks', ()))
        if report:
            work.add(json.loads(report)['evidence'])
        start = ()
        if turn is not None:
            start = tuple(item for item in (turn, receipt, started.get('readback')) if item is not None)
        yield job, start, first_action, pending_transport_readbacks(observations), work - {None}


def historical_start_holds(database):
    """Find disputed starts and the minimum schema required to protect them."""
    counts = Counter()
    starts = {}
    repeated_roles = set()
    order_aliases = set()
    transport_aliases = set()
    events = {(job, event) for job, event in database.execute('SELECT job, event FROM pool_events')}
    for job, start, first_action, transport, work in start_evidence_rows(database):
        counts.update(work)
        if start:
            starts[job] = start
            if len(set(start)) != len(start):
                repeated_roles.add(job)
            if any((job, item) in events for item in (*start, first_action)):
                order_aliases.add(job)
            if transport.intersection((*start, first_action)):
                transport_aliases.add(job)
    foreign = {job for job, start in starts.items() if any(counts[item] > 1 for item in start)}
    minimum = max(START_TRANSPORT_SCHEMA if transport_aliases else 0,
                  START_ORDER_SCHEMA if order_aliases else 0,
                  START_ROLE_SCHEMA if repeated_roles else 0,
                  START_ATTRIBUTION_SCHEMA if foreign else 0)
    return (foreign | repeated_roles | order_aliases | transport_aliases,
            repeated_roles, order_aliases, transport_aliases, minimum)


def historical_no_start_holds(database):
    """Find disputed no-start proof and the schema that can enforce its holds."""
    counts = Counter()
    closures = {}
    attempts = {}
    for job, turn, receipt, first_action, observation, report in database.execute(
        'SELECT job, turn, receipt, first_action, observation, report FROM pool_jobs'
    ):
        observations = json.loads(observation) if observation else {}
        no_effect = observations.get('no_effect', {})
        if no_effect:
            closures[job] = no_effect['readback']
        attempt = no_effect.get('attempt')
        if attempt is not None:
            attempts[job] = attempt
        evidence = {turn, receipt, first_action, attempt} | observation_evidence(observations)
        if report:
            evidence.add(json.loads(report)['evidence'])
        counts.update(evidence - {None})
    events = {(job, event) for job, event in database.execute('SELECT job, event FROM pool_events')}
    own_events = {job for job, readback in closures.items() if (job, readback) in events}
    shared = {job for job, readback in closures.items() if counts[readback] > 1}
    attempt_holds = {job for job, attempt in attempts.items()
                     if counts[attempt] > 1 or (job, attempt) in events}
    event_ids = {event for _, event in events}
    foreign_event_attempts = {job for job, attempt in attempts.items()
                              if attempt in event_ids and (job, attempt) not in events}
    triggers = terminal_triggers(database)
    foreign_readbacks = {
        job for job, readback in closures.items()
        if readback in event_ids and (job, readback) not in events
        and triggers.get(readback, (None, None))[0] != job
    }
    minimum = max(TERMINAL_TRIGGER_SCHEMA if foreign_readbacks else 0,
                  CROSS_EVENT_ATTEMPT_SCHEMA if foreign_event_attempts else 0,
                  ATTEMPT_PROVENANCE_SCHEMA if attempt_holds else 0,
                  OWN_EVENT_NO_START_SCHEMA if own_events else 0,
                  HISTORICAL_NO_START_SCHEMA if shared else 0)
    return shared | own_events | foreign_readbacks, attempt_holds | foreign_event_attempts, minimum


def protect_historical_holds(database):
    """Keep older helpers from rewriting an affected ledger after authorized use."""
    version, = database.execute('PRAGMA user_version').fetchone()
    if version == 1:
        return False
    _, _, minimum = historical_no_start_holds(database)
    *_, start_minimum = historical_start_holds(database)
    result_minimum = RESULT_ORDER_SCHEMA if historical_result_order_holds(database) else 0
    review_minimum = REVIEW_READBACK_ORDER_SCHEMA if historical_review_order_holds(database) else 0
    minimum = max(minimum, start_minimum, result_minimum, review_minimum)
    if not minimum:
        return False
    if version < minimum:
        if minimum >= READY_BATCH_SCHEMA:
            enable_event_batches(database)
        database.execute(f'PRAGMA user_version = {minimum}')
    return True


def reconcile_trigger(database, row, request):
    """Record the owner's original chronology evidence for a legacy terminal event."""
    job = row['job']
    event = identity(request['event'])
    if event in terminal_triggers(database):
        return {'status': 'RECONCILE', 'job': job}
    require(terminal_sources(database, event) == [job])
    require(event not in recorded_work_evidence(database, exclude_job=job))
    require(event not in observation_evidence({
        name: data for name, data in json.loads(row['observation']).items() if name != 'no_effect'
    }))
    jobs = [name for name, in database.execute(
        'SELECT job FROM pool_events WHERE event = ? ORDER BY rowid', (event,))]
    require(jobs and job not in jobs and request['jobs'] == jobs)
    proof = identity(request['readback'])
    require_unused_proof(database, proof)
    require(not {event, proof} & legacy_order_proofs(database))
    require(not database.execute('SELECT 1 FROM pool_events WHERE event = ?', (proof,)).fetchone())
    save_terminal_trigger(database, event, job, proof)
    return {'status': 'ATTRIBUTED', 'job': job}


def reconcile_start(database, row, request):
    """Correct disputed provenance for the same observed turn without replaying work."""
    job = row['job']
    holds, *_, start_minimum = historical_start_holds(database)
    require(job in holds)
    require(row['state'] in ('STARTED', 'REPORTED', 'ACCEPTED', 'REVIEW_REQUIRED'))
    for field in ('worker', 'turn', 'started_at', 'first_action'):
        require(request[field] == row[field])
    require(request['marker'] == work_order(job, row['token'], json.loads(row['card']))['marker'])
    observations = json.loads(row['observation'])
    started = observations['started']
    require(request.get('queue_item') == started.get('queue_item'))
    previous = {'receipt': row['receipt'], 'readback': started['readback']}
    replacement = {role: identity(request[role]) for role in previous}
    foreign = {item for other, *_, items in start_evidence_rows(database) if other != job for item in items}
    invalid = foreign | own_order_events(database, job) | pending_transport_readbacks(observations)
    require(not invalid.intersection((row['turn'], row['first_action'])))
    changed = {role for role in previous if previous[role] != replacement[role]}
    required = {role for role, value in previous.items() if value in invalid}
    original_roles = (row['turn'], *previous.values())
    disputed = required | {role for role, value in previous.items() if original_roles.count(value) > 1}
    require(changed and required <= changed <= disputed)
    require(len({row['turn'], *replacement.values()}) == 3)
    require(not set(replacement.values()).intersection((row['turn'], row['first_action'], started.get('queue_item'))))
    attestation = identity(request['attestation'])
    require(all(request['previous_' + role] == value for role, value in previous.items()))
    fresh = [attestation, *(replacement[role] for role in sorted(changed))]
    require_unused_proof(database, *fresh)
    events = {event for event, in database.execute('SELECT DISTINCT event FROM pool_events')}
    require(not set(fresh) & (events | legacy_order_proofs(database)))

    enable_event_batches(database)
    database.execute('CREATE TABLE IF NOT EXISTS pool_start_history ('
                     'job TEXT NOT NULL, previous TEXT NOT NULL, replacement TEXT NOT NULL, '
                     'attestation TEXT NOT NULL UNIQUE, previous_audit TEXT)')
    audit = json.loads(row['audit'])['evidence'] if row['audit'] else None
    database.execute('INSERT INTO pool_start_history VALUES (?, ?, ?, ?, ?)',
                     (job, encode(previous), encode(replacement), attestation, audit))
    started['readback'] = replacement['readback']
    database.execute('UPDATE pool_jobs SET receipt = ?, observation = ? WHERE job = ?',
                     (replacement['receipt'], encode(observations), job))
    affected = review_dependents(review_rows(database), {job})
    database.executemany("UPDATE pool_jobs SET state = 'REVIEW_REQUIRED' WHERE job = ? AND state = 'ACCEPTED'",
                         ((name,) for name in sorted(affected)))
    minimum = max(START_RECONCILIATION_SCHEMA, start_minimum)
    if database.execute('PRAGMA user_version').fetchone()[0] < minimum:
        database.execute(f'PRAGMA user_version = {minimum}')
    return {'status': 'ATTRIBUTED', 'job': job}


def recorded_work_evidence(database, *, exclude_job=None):
    """Find original host and worker report identifiers across the pool."""
    reports = {json.loads(raw)['evidence'] for raw, in database.execute(
        'SELECT report FROM pool_jobs WHERE report IS NOT NULL AND job IS NOT ?', (exclude_job,))}
    return recorded_transport_evidence(database, exclude_job=exclude_job) | reports


def report(database, row, request):
    """Receive the original worker evidence and its separate child-agent identities."""
    if row['state'] != 'STARTED':
        return {'status': 'RECONCILE', 'job': row['job']}
    require(request['worker'] == row['worker'] and request['turn'] == row['turn'])
    agents = request['subagents']
    require(isinstance(agents, list) and len(agents) <= 64)
    for agent in agents:
        identity(agent)
        require(agent != row['worker'])
    outcome = request['outcome']
    require(outcome in ('PASS', 'FAIL', 'STOPPED'))
    evidence = identity(request['evidence'])
    require(evidence not in own_order_events(database, row['job']))
    require(evidence not in recorded_host_evidence(database))
    require(evidence not in completion_review_readbacks(database))
    for saved_report, saved_audit in recorded_results(database):
        require(saved_report is None or saved_report['evidence'] != evidence)
        require(saved_audit is None or saved_audit['evidence'] != evidence)
        require(evidence not in correction_readbacks(saved_audit))
    proof = encode({'evidence': evidence, 'subagents': sorted(set(agents)), 'outcome': outcome})
    database.execute("UPDATE pool_jobs SET state = 'REPORTED', report = ? WHERE job = ?",
                     (proof, row['job']))
    if outcome == 'STOPPED':
        database.execute('UPDATE pool_workers SET stopped = 1 WHERE thread = ?', (row['worker'],))
    return {'status': 'REPORTED', 'job': row['job']}


def review_proof(database, row, owner, dispatcher, request, *, contributors, fresh):
    """Validate independently authored evidence for the selected integration."""
    if row['worker'] is not None:
        worker = database.execute('SELECT stopped FROM pool_workers WHERE thread = ?',
                                  (row['worker'],)).fetchone()
        require(worker is not None and worker[0] == 0)
    auditor = identity(request['auditor'])
    require(auditor not in (owner, dispatcher, row['worker'], *contributors))
    evidence = identity(request['audit_evidence'])
    require(evidence not in own_order_events(database, row['job']))
    require(evidence not in recorded_host_evidence(database))
    revision = identity(request['integrated_revision'])
    for saved_report, saved_audit in recorded_results(database):
        require(saved_report is None or saved_report['evidence'] != evidence)
        require(evidence not in correction_readbacks(saved_audit))
        if saved_audit is not None and saved_audit['evidence'] == evidence:
            require(not fresh and 'completion' not in saved_audit
                    and (saved_audit['auditor'], saved_audit['revision']) == (auditor, revision))
    return {'auditor': auditor, 'evidence': evidence, 'revision': revision}


def audit_proof(database, row, owner, dispatcher, request, *, fresh=False, outcome='PASS'):
    """Validate a worker's result and the owner's independent review."""
    report = json.loads(row['report'])
    require(report['outcome'] == outcome)
    require(report['evidence'] not in own_order_events(database, row['job']))
    return review_proof(database, row, owner, dispatcher, request,
                        contributors=report['subagents'], fresh=fresh)


def require_unused_proof(database, *evidence):
    """Keep a new correction and review distinct from previously attributed effects."""
    unique = set(evidence)
    require(len(unique) == len(evidence) and not unique & recorded_host_evidence(database))
    for saved_report, saved_audit in recorded_results(database):
        require(saved_report is None or saved_report['evidence'] not in unique)
        if saved_audit is not None:
            require(not unique.intersection((saved_audit['evidence'], *correction_readbacks(saved_audit))))


def require_prerequisite_reviews(database, row):
    """Require original start attribution and current prerequisite reviews before acceptance."""
    start_holds, *_ = historical_start_holds(database)
    require(row['job'] not in start_holds)
    required = set(json.loads(row['card'])['depends_on'])
    if required:
        eligible = {job for job, _, state, _ in review_rows(database) if state == 'ACCEPTED'}
        require(required <= eligible - held_acceptances(database, start_holds=start_holds))


def accept(database, row, owner, dispatcher, request):
    """Release dependencies only after the owner's separate review and integration."""
    require(row['state'] == 'REPORTED')
    require_prerequisite_reviews(database, row)
    proof = audit_proof(database, row, owner, dispatcher, request)
    database.execute("UPDATE pool_jobs SET state = 'ACCEPTED', audit = ? WHERE job = ?",
                     (encode(proof), row['job']))
    return {'status': 'ACCEPTED', 'job': row['job']}


def accept_repair(database, row, owner, dispatcher, request):
    """Accept a separately repaired failed scope while retaining its original report."""
    require(row['state'] == 'REPORTED' and row['turn'] is not None and request['turn'] == row['turn'])
    require_prerequisite_reviews(database, row)
    proof = audit_proof(database, row, owner, dispatcher, request, fresh=True, outcome='FAIL')
    failed_report = json.loads(row['report'])['evidence']
    failed_revision = identity(request['failed_revision'])
    require(request['failed_report'] == failed_report and failed_revision != proof['revision'])
    repair_author = identity(request['repair_author'])
    require(repair_author != proof['auditor'])
    terminal = identity(request['terminal_readback'])
    repair = identity(request['repair_evidence'])
    require_unused_proof(database, terminal, repair, proof['evidence'])
    proof['repair'] = {'failed_report': failed_report, 'failed_revision': failed_revision,
                       'terminal_readback': terminal, 'repair_author': repair_author, 'repair_evidence': repair}
    database.execute("UPDATE pool_jobs SET state = 'ACCEPTED', audit = ? WHERE job = ?",
                     (encode(proof), row['job']))
    if database.execute('PRAGMA user_version').fetchone()[0] < REPAIR_ACCEPTANCE_SCHEMA:
        database.execute(f'PRAGMA user_version = {REPAIR_ACCEPTANCE_SCHEMA}')
    return {'status': 'ACCEPTED', 'job': row['job']}


def completion_scope(database, row, request):
    """Match the original approved card and its recorded definitive no-start."""
    require(row['turn'] is None and row['report'] is None)
    readbacks, attempts, _ = historical_no_start_holds(database)
    require(row['job'] not in readbacks | attempts)
    source = job_sources(database).get(row['job'])
    observation = json.loads(row['observation'])['no_effect']
    require(source is not None and source == request['source'])
    require(observation['readback'] == identity(request['no_start_readback']))
    return source


def accept_no_effect(database, row, owner, dispatcher, request):
    """Accept separately completed work while preserving an unstarted attempt."""
    require(row['state'] == 'NO_EFFECT')
    require_prerequisite_reviews(database, row)
    source = completion_scope(database, row, request)
    author = identity(request['completion_author'])
    proof = review_proof(database, row, owner, dispatcher, request, contributors=(author,), fresh=True)
    completion = identity(request['completion_evidence'])
    require_unused_proof(database, completion, proof['evidence'])
    require(not database.execute('SELECT 1 FROM pool_events WHERE event IN (?, ?)',
                                 (completion, proof['evidence'])).fetchone())
    proof['completion'] = {'source': source, 'no_start_readback': request['no_start_readback'],
                           'completion_author': author, 'completion_evidence': completion}
    database.execute("UPDATE pool_jobs SET state = 'ACCEPTED', audit = ? WHERE job = ?",
                     (encode(proof), row['job']))
    if database.execute('PRAGMA user_version').fetchone()[0] < NO_EFFECT_ACCEPTANCE_SCHEMA:
        database.execute(f'PRAGMA user_version = {NO_EFFECT_ACCEPTANCE_SCHEMA}')
    return {'status': 'ACCEPTED', 'job': row['job']}


def reconcile_review(database, row, owner, dispatcher, request):
    """Replace a held audit after independent review, retaining the old evidence and effects."""
    job = row['job']
    held = held_acceptances(database)
    require(job in held and row['audit'] is not None)
    previous = json.loads(row['audit'])
    require(request['previous_audit'] == previous['evidence'])
    require_prerequisite_reviews(database, row)
    reviews = review_rows(database)
    repair = previous.get('repair')
    completion = previous.get('completion')
    if completion:
        completion_scope(database, row, request)
        proof = review_proof(database, row, owner, dispatcher, request,
                             contributors=(completion['completion_author'],), fresh=True)
        require(proof['revision'] == previous['revision'] and proof['auditor'] != previous['auditor'])
        proof['completion'] = completion
    else:
        require(row['turn'] is not None and request['turn'] == row['turn'])
        proof = audit_proof(database, row, owner, dispatcher, request, fresh=True,
                            outcome='FAIL' if repair else 'PASS')
    if repair:
        require(proof['revision'] == previous['revision'] and proof['auditor'] != repair['repair_author'])
        proof['repair'] = repair
    start_review = any(entry['job'] == job and entry['previous_audit'] == previous['evidence']
                       for entry in start_history(database))
    if start_review:
        require(proof['revision'] == previous['revision'] and proof['auditor'] != previous['auditor'])
    evidence = proof['evidence']
    readback = identity(request['readback'])
    require(readback not in own_order_events(database, job))
    require(readback not in recorded_work_evidence(database))
    require(readback not in (evidence, request['previous_audit']))
    require(readback not in recorded_review_evidence(database) | recorded_correction_evidence(database)
            | terminal_trigger_proofs(database) | retained_start_evidence(database))
    if completion or start_review:
        require_unused_proof(database, evidence, readback)
        require(not database.execute('SELECT 1 FROM pool_events WHERE event IN (?, ?)',
                                     (evidence, readback)).fetchone())
        if start_review:
            require(not {evidence, readback} & legacy_order_proofs(database))
    elif repair:
        require(not {evidence, readback} & recorded_host_evidence(database))
    database.execute('CREATE TABLE IF NOT EXISTS pool_review_history (job TEXT NOT NULL, '
                     'audit TEXT NOT NULL, replacement TEXT NOT NULL UNIQUE, readback TEXT NOT NULL)')
    database.execute('INSERT INTO pool_review_history VALUES (?, ?, ?, ?)',
                     (job, row['audit'], evidence, readback))
    downstream = review_dependents(reviews, {job}) - {job}
    database.executemany("UPDATE pool_jobs SET state = 'REVIEW_REQUIRED' WHERE job = ? AND state = 'ACCEPTED'",
                         ((name,) for name in sorted(downstream)))
    database.execute("UPDATE pool_jobs SET state = 'ACCEPTED', audit = ? WHERE job = ?", (encode(proof), job))
    if database.execute('PRAGMA user_version').fetchone()[0] < REVIEW_SCHEMA:
        database.execute(f'PRAGMA user_version = {REVIEW_SCHEMA}')
    return {'status': 'ACCEPTED', 'job': job}


def run(database, dispatcher, actor, operation, request):
    """Apply one cooperating-host decision. Transport and evidence origin stay with the host."""
    if database.execute('PRAGMA user_version').fetchone()[0] == 1:
        if operation != 'plan':
            result = {'status': 'UNPLANNED'}
            if operation == 'inspect' and actor == dispatcher:
                result.update(inspect_legacy_orders(database))
            return result
        require(actor != dispatcher)
        reconciled = (identity(request['legacy_readback'])
                      if database.execute('SELECT 1 FROM orders LIMIT 1').fetchone() else None)
        initialize(database, actor, reconciled)
    owner, = database.execute('SELECT owner FROM pool_owner').fetchone()
    if operation == 'inspect':
        require(actor in (owner, dispatcher))
        database.row_factory = sqlite3.Row
        jobs = [dict(row) for row in database.execute(
            'SELECT job, card, state, worker, creator, token, receipt, turn, first_action, started_at, '
            'observation, report, audit FROM pool_jobs ORDER BY rowid')]
        sources = job_sources(database)
        for job in jobs:
            job['card'] = json.loads(job['card'])
            if job['job'] in sources:
                job['source'] = sources[job['job']]
        workers = [dict(row) for row in database.execute('SELECT thread, stopped FROM pool_workers ORDER BY rowid')]
        result = {'status': 'POOL', 'owner': owner, 'dispatcher': dispatcher, 'workers': workers, 'jobs': jobs}
        result.update(inspect_legacy_orders(database, (row['job'] for row in jobs)))
        readbacks, attempts, minimum = historical_no_start_holds(database)
        if readbacks:
            result['held_no_start_readbacks'] = sorted(readbacks)
        if attempts:
            result['held_no_start_attempts'] = sorted(attempts)
        version, = database.execute('PRAGMA user_version').fetchone()
        if minimum:
            result['historical_no_start_protected'] = version >= minimum
        starts, repeated_roles, order_aliases, transport_aliases, start_minimum = historical_start_holds(database)
        if starts:
            result['held_start_attributions'] = sorted(starts)
            result['historical_start_protected'] = version >= start_minimum
        if repeated_roles:
            result['held_start_role_aliases'] = sorted(repeated_roles)
        if order_aliases:
            result['held_start_order_aliases'] = sorted(order_aliases)
        if transport_aliases:
            result['held_start_transport_aliases'] = sorted(transport_aliases)
        results = historical_result_order_holds(database)
        if results:
            result['held_result_order_aliases'] = sorted(results)
            result['historical_result_order_protected'] = version >= RESULT_ORDER_SCHEMA
        reviews = historical_review_order_holds(database)
        if reviews:
            result['held_review_order_aliases'] = sorted(reviews)
            result['historical_review_order_protected'] = version >= REVIEW_READBACK_ORDER_SCHEMA
        held = held_acceptances(database, no_start_holds=readbacks | attempts, start_holds=starts)
        if held:
            result['held_acceptances'] = sorted(held)
        history = review_history(database)
        if history:
            result['review_history'] = history
        attribution = start_history(database)
        if attribution:
            result['start_history'] = attribution
        triggers = terminal_triggers(database)
        if triggers:
            result['terminal_triggers'] = [
                {'event': event, 'source_job': job, 'readback': proof}
                for event, (job, proof) in triggers.items()
            ]
        if database.execute('PRAGMA user_version').fetchone()[0] == NATIVE_STOP_OFFER_SCHEMA:
            offers = database.execute('SELECT event, job, hook_run, readback FROM pool_stop_offers ORDER BY rowid')
            result['native_stop_offers'] = [dict(offer) for offer in offers]
        return result
    if operation == 'record-stop-origin':
        require(actor == owner)
        return record_stop_origin(database, dispatcher, request)
    if operation == 'protect-history':
        require(actor in (owner, dispatcher) and not request)
        return {'status': 'PROTECTED' if protect_historical_holds(database) else 'UNCHANGED'}
    if operation == 'plan':
        require(actor == owner)
        return save_plan(database, actor, dispatcher, request)
    if operation in ('schedule', 'schedule-selected'):
        require(actor == dispatcher)
        selected_job = None
        if operation == 'schedule-selected':
            jobs = request.get('jobs')
            require(request.get('fill_ready') is True and isinstance(jobs, list) and len(jobs) == 1)
            selected_job = identity(jobs[0])
            require(database.execute('SELECT 1 FROM pool_jobs WHERE job = ?', (selected_job,)).fetchone())
        return schedule(database, request, dispatcher, selected_job=selected_job)
    owner_operations = ('accept', 'accept-repair', 'accept-no-effect', 'close-unstarted', 'reconcile-review',
                        'reconcile-trigger', 'reconcile-start')
    require(actor == (owner if operation in owner_operations else dispatcher) or
            operation in ('claim-create', 'observe') and actor == owner)
    database.row_factory = sqlite3.Row
    row = database.execute('SELECT * FROM pool_jobs WHERE job = ?', (identity(request['job']),)).fetchone()
    require(row is not None and row['token'] is not None and request['reservation'] == row['token'])
    if operation == 'claim-create':
        return claim_create(database, actor, dispatcher, row, request)
    if operation == 'observe':
        return observe(database, row, owner, dispatcher, request)
    if operation == 'close-unstarted':
        return close_unstarted(database, row, request)
    if operation == 'report':
        return report(database, row, request)
    if operation == 'accept-repair':
        return accept_repair(database, row, owner, dispatcher, request)
    if operation == 'accept-no-effect':
        return accept_no_effect(database, row, owner, dispatcher, request)
    if operation == 'reconcile-review':
        return reconcile_review(database, row, owner, dispatcher, request)
    if operation == 'reconcile-start':
        return reconcile_start(database, row, request)
    if operation == 'reconcile-trigger':
        return reconcile_trigger(database, row, request)
    require(operation == 'accept')
    return accept(database, row, owner, dispatcher, request)
