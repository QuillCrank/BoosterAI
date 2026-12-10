"""Exercise the receipt layer with real SQLite connections in memory only."""

from concurrent.futures import Future
from contextlib import closing
import importlib.util
from pathlib import Path
import sqlite3
import subprocess
import sys
from threading import Event, Thread
from traceback import format_exception
import unittest
from uuid import uuid4


_SPEC = importlib.util.spec_from_file_location(
    'booster_review_receipt_test_target',
    Path(__file__).resolve().parents[1] / 'scripts' / 'review_receipt_9d1b4c72.py',
)
_RECEIPT = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(_RECEIPT)
_KEY = 'a' * 64
_WAIT_SECONDS = 5
_CONNECTION_MODES = [('default', {})]
if hasattr(sqlite3, 'LEGACY_TRANSACTION_CONTROL'):
    _CONNECTION_MODES.append(('autocommit=True', {'autocommit': True}))


def _shared_memory_uri():
    return f'file:boosterai-receipt-{uuid4().hex}?mode=memory&cache=shared'


class ReviewReceiptTests(unittest.TestCase):
    def assert_memory_connection(self, db):
        self.assertEqual(db.execute('PRAGMA database_list').fetchall(), [(0, 'main', '')])
        self.assertEqual(db.execute('PRAGMA busy_timeout').fetchone(), (0,))

    def assert_claim_reports_contention(self, db):
        with self.assertRaisesRegex(sqlite3.OperationalError, 'locked|busy') as failure:
            _RECEIPT.claim(db, _KEY)
        code = getattr(failure.exception, 'sqlite_errorcode', None)
        if code is not None:
            self.assertIn(code & 0xff, (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED))
        self.assertFalse(db.in_transaction)

    def test_initialize_and_repeat_keep_one_claimed_row(self):
        for mode, options in _CONNECTION_MODES:
            with self.subTest(mode=mode), closing(sqlite3.connect(':memory:', **options)) as db:
                _RECEIPT.initialize(db)
                self.assertFalse(db.in_transaction)
                self.assertIs(_RECEIPT.claim(db, _KEY), True)
                self.assertFalse(db.in_transaction)
                _RECEIPT.initialize(db)
                self.assertIs(_RECEIPT.claim(db, _KEY), False)
                self.assertFalse(db.in_transaction)
                self.assertEqual(db.execute('SELECT receipt_key, state FROM review_receipts').fetchall(),
                                 [(_KEY, 'CLAIMED')])

    def test_exact_duplicate_does_not_run_before_insert_trigger(self):
        for mode, options in _CONNECTION_MODES:
            with (self.subTest(mode=mode),
                  closing(sqlite3.connect(':memory:', timeout=0, **options)) as db):
                _RECEIPT.initialize(db)
                db.executescript("""
                    CREATE TABLE receipt_attempts (receipt_key TEXT NOT NULL);
                    CREATE TRIGGER track_receipt_insert BEFORE INSERT ON main.review_receipts
                    BEGIN
                        INSERT INTO receipt_attempts VALUES (NEW.receipt_key);
                    END;
                """)
                db.execute('PRAGMA count_changes=ON')

                self.assertIs(_RECEIPT.claim(db, _KEY), True)
                changes = db.total_changes
                self.assertIs(_RECEIPT.claim(db, _KEY), False)
                self.assertEqual(db.total_changes, changes)
                self.assertFalse(db.in_transaction)
                self.assertIs(_RECEIPT.lookup(db, _KEY), True)

                other_key = 'b' * 64
                self.assertIs(_RECEIPT.claim(db, other_key), True)
                self.assertEqual(db.execute(
                    'SELECT receipt_key FROM receipt_attempts ORDER BY rowid'
                ).fetchall(), [(_KEY,), (other_key,)])

    def test_str_subclass_binds_the_validated_digest(self):
        class AdaptedDigest(str):
            def __str__(self):
                raise AssertionError('receipt validation must bypass the string override')

            def __conform__(self, protocol):
                if protocol is sqlite3.PrepareProtocol:
                    return 'b' * 64
                return None

        adapted = AdaptedDigest(_KEY)
        for mode, options in _CONNECTION_MODES:
            with self.subTest(mode=mode), closing(sqlite3.connect(':memory:', timeout=0, **options)) as db:
                self.assert_memory_connection(db)
                _RECEIPT.initialize(db)
                self.assertIs(_RECEIPT.claim(db, _KEY), True)
                self.assertIs(_RECEIPT.claim(db, adapted), False)
                self.assertIs(_RECEIPT.lookup(db, adapted), True)
                self.assertEqual(db.execute('SELECT receipt_key, state FROM review_receipts').fetchall(),
                                 [(_KEY, 'CLAIMED')])
                self.assertFalse(db.in_transaction)

    def test_process_str_adapter_preserves_the_exact_receipt(self):
        # Keep the adapter registry and SQLite's adaptation flags in the child.
        probe = """
from contextlib import closing
from runpy import run_path
import sqlite3
import sys

receipt = run_path(sys.argv[1])
sqlite3.register_adapter(str, str.upper)
key = 'a' * 64
with closing(sqlite3.connect(':memory:')) as db:
    db.execute('PRAGMA temp_store=MEMORY')
    assert db.execute('PRAGMA database_list').fetchall() == [(0, 'main', '')]
    receipt['initialize'](db)
    assert receipt['claim'](db, key) is True
    assert receipt['claim'](db, key) is False
    assert receipt['lookup'](db, key) is True
    rows = db.execute('SELECT receipt_key, state FROM main.review_receipts').fetchall()
    assert rows == [(key, 'CLAIMED')], rows
    assert not db.in_transaction
"""
        result = subprocess.run(
            [sys.executable, '-I', '-S', '-B', '-', _SPEC.origin],
            input=probe, text=True, capture_output=True, timeout=_WAIT_SECONDS,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_claim_rejects_conflicts_without_an_exact_claimed_row(self):
        for stored_key, state, reason in (
            (_KEY.upper(), 'CLAIMED', 'skipped receipt insert without an exact CLAIMED row'),
            (_KEY, 'PENDING', 'unrecognized receipt state'),
        ):
            with (self.subTest(state=state),
                  closing(sqlite3.connect(':memory:', timeout=0)) as db):
                self.assert_memory_connection(db)
                db.execute('CREATE TABLE main.review_receipts '
                           '(receipt_key TEXT COLLATE NOCASE PRIMARY KEY, state TEXT)')
                db.execute('INSERT INTO main.review_receipts VALUES (?, ?)', (stored_key, state))
                db.commit()

                with self.assertRaisesRegex(ValueError, reason):
                    _RECEIPT.claim(db, _KEY)
                self.assertFalse(db.in_transaction)
                self.assertEqual(db.execute('SELECT * FROM main.review_receipts').fetchall(),
                                 [(stored_key, state)])

    def test_numeric_key_storage_cannot_prove_an_exact_claim(self):
        stored_key = '8' * 64
        requested_key = '8' * 63 + '9'
        with closing(sqlite3.connect(':memory:', timeout=0)) as db:
            self.assert_memory_connection(db)
            db.execute('CREATE TABLE main.review_receipts (receipt_key NUMERIC PRIMARY KEY, state TEXT)')
            db.execute("INSERT INTO main.review_receipts VALUES (?, 'CLAIMED')", (stored_key,))
            db.commit()
            self.assertEqual(db.execute(
                'SELECT typeof(receipt_key) FROM main.review_receipts WHERE receipt_key = ?',
                (requested_key,),
            ).fetchall(), [('real',)])

            self.assertIs(_RECEIPT.lookup(db, requested_key), False)
            with self.assertRaisesRegex(
                ValueError, '^skipped receipt insert without an exact CLAIMED row$',
            ):
                _RECEIPT.claim(db, requested_key)
            self.assertFalse(db.in_transaction)
            self.assertEqual(db.execute('SELECT count(*) FROM main.review_receipts').fetchone(), (1,))

    def test_claim_rolls_back_counted_insert_without_an_exact_receipt(self):
        for mode, options in _CONNECTION_MODES:
            with (self.subTest(mode=mode),
                  closing(sqlite3.connect(':memory:', timeout=0, **options)) as db):
                self.assert_memory_connection(db)
                db.execute('CREATE TABLE main.review_receipts (receipt_key NUMERIC PRIMARY KEY, state TEXT)')
                changes = db.total_changes

                with self.assertRaisesRegex(
                    ValueError, '^receipt insert without an exact CLAIMED row$',
                ) as failure:
                    _RECEIPT.claim(db, '8' * 64)
                self.assertEqual(db.total_changes, changes + 1)
                self.assertFalse(hasattr(failure.exception, 'receipt_recovery'))
                self.assertFalse(db.in_transaction)
                self.assertEqual(db.execute('SELECT * FROM main.review_receipts').fetchall(), [])

    def test_skipped_insert_without_a_receipt_rolls_back_trigger_effects(self):
        for mode, options in _CONNECTION_MODES:
            with (self.subTest(mode=mode),
                  closing(sqlite3.connect(':memory:', timeout=0, **options)) as db):
                self.assert_memory_connection(db)
                _RECEIPT.initialize(db)
                db.executescript("""
                    CREATE TABLE before_effect (value INTEGER);
                    CREATE TRIGGER ignore_receipt_insert BEFORE INSERT ON main.review_receipts
                    BEGIN
                        INSERT INTO before_effect VALUES (1);
                        SELECT RAISE(IGNORE);
                    END;
                """)
                db.execute('PRAGMA count_changes=ON')

                with self.assertRaisesRegex(
                    ValueError, '^skipped receipt insert without an exact CLAIMED row$',
                ) as failure:
                    _RECEIPT.claim(db, _KEY)
                self.assertFalse(hasattr(failure.exception, 'receipt_recovery'))
                self.assertFalse(db.in_transaction)
                self.assertEqual(db.execute('SELECT value FROM before_effect').fetchall(), [])
                self.assertIs(_RECEIPT.lookup(db, _KEY), False)

    def test_skipped_insert_with_a_new_receipt_rolls_back_trigger_effects(self):
        for mode, options in _CONNECTION_MODES:
            with (self.subTest(mode=mode),
                  closing(sqlite3.connect(':memory:', timeout=0, **options)) as db):
                self.assert_memory_connection(db)
                _RECEIPT.initialize(db)
                db.execute('PRAGMA recursive_triggers=OFF')
                db.execute('PRAGMA count_changes=ON')
                db.executescript("""
                    CREATE TABLE before_effect (value INTEGER);
                    CREATE TRIGGER replace_receipt_insert BEFORE INSERT ON main.review_receipts
                    BEGIN
                        INSERT INTO before_effect VALUES (1);
                        INSERT INTO review_receipts VALUES (NEW.receipt_key, NEW.state);
                        SELECT RAISE(IGNORE);
                    END;
                """)

                with self.assertRaisesRegex(
                    ValueError, '^skipped receipt insert produced an unexpected CLAIMED row$',
                ):
                    _RECEIPT.claim(db, _KEY)
                self.assertFalse(db.in_transaction)
                self.assertIs(_RECEIPT.lookup(db, _KEY), False)
                self.assertEqual(db.execute('SELECT value FROM before_effect').fetchall(), [])

    def test_lookup_observes_committed_key_after_lost_reply_without_reclaiming(self):
        for query_only in (0, 1):
            with self.subTest(query_only=query_only):
                self.assert_lookup_after_lost_reply(query_only)

    def assert_lookup_after_lost_reply(self, query_only):
        class LostReplyConnection(sqlite3.Connection):
            def execute(self, sql, parameters=()):
                result = super().execute(sql, parameters)
                if sql == 'COMMIT':
                    raise RuntimeError('controlled reply loss after COMMIT')
                return result

        uri = _shared_memory_uri()
        with (closing(sqlite3.connect(uri, uri=True, timeout=0, factory=LostReplyConnection)) as writer,
              closing(sqlite3.connect(uri, uri=True, timeout=0)) as observer):
            self.assertIsNot(writer, observer)
            for db in (writer, observer):
                db.execute('PRAGMA temp_store=MEMORY')
                self.assert_memory_connection(db)
            _RECEIPT.initialize(writer)
            if query_only:
                observer.execute('PRAGMA query_only=ON')
            self.assertEqual(observer.execute('PRAGMA query_only').fetchone(), (query_only,))
            self.assertFalse(writer.in_transaction)
            self.assertFalse(observer.in_transaction)
            writes, reads = [], []
            writer.set_trace_callback(writes.append)
            observer.set_trace_callback(reads.append)

            self.assertIs(_RECEIPT.lookup(observer, _KEY), False)
            with self.assertRaisesRegex(RuntimeError, 'reply loss after COMMIT'):
                _RECEIPT.claim(writer, _KEY)
            self.assertFalse(writer.in_transaction)
            self.assertIs(_RECEIPT.lookup(observer, _KEY), True)
            self.assertIs(_RECEIPT.lookup(observer, _KEY[:-1] + 'b'), False)
            self.assertFalse(observer.in_transaction)
            self.assertEqual(sum(sql.startswith('INSERT INTO main.review_receipts') for sql in writes), 1)
            self.assertEqual(writes.count('COMMIT'), 1)
            self.assertNotIn('ROLLBACK', writes)
            self.assertEqual(reads[::2], ['PRAGMA read_uncommitted'] * 3)
            self.assertEqual(len(reads), 6)
            self.assertTrue(all(sql.startswith('SELECT ') for sql in reads[1::2]))
            self.assertEqual(observer.total_changes, 0)
            self.assertEqual(observer.execute('SELECT receipt_key, state FROM main.review_receipts').fetchall(),
                             [(_KEY, 'CLAIMED')])
            self.assertEqual(observer.execute('PRAGMA query_only').fetchone(), (query_only,))

    def test_lookup_rejects_open_transaction_and_preserves_caller_settings(self):
        with closing(sqlite3.connect(':memory:')) as db:
            _RECEIPT.initialize(db)
            self.assertIs(_RECEIPT.claim(db, _KEY), True)
            db.execute('CREATE TABLE caller_work (value INTEGER)')
            db.execute('BEGIN')
            db.execute('INSERT INTO caller_work VALUES (1)')
            calls = []

            def reject_rows(_cursor, row):
                calls.append(row)
                raise RuntimeError('caller row factory error')

            db.row_factory = reject_rows
            statements = []
            db.set_trace_callback(statements.append)
            with self.assertRaisesRegex(ValueError, 'open transaction'):
                _RECEIPT.lookup(db, _KEY)
            self.assertEqual(statements, [])
            self.assertTrue(db.in_transaction)
            self.assertEqual(calls, [])
            self.assertIs(db.row_factory, reject_rows)
            with closing(db.cursor()) as check:
                check.row_factory = None
                self.assertEqual(check.execute('SELECT value FROM caller_work').fetchall(), [(1,)])
            db.execute('ROLLBACK')
            self.assertFalse(db.in_transaction)
            self.assertIs(_RECEIPT.lookup(db, _KEY), True)
            self.assertIs(_RECEIPT.lookup(db, 'b' * 64), False)
            self.assertEqual(calls, [])
            self.assertIs(db.row_factory, reject_rows)
            with closing(db.cursor()) as check:
                check.row_factory = None
                self.assertEqual(check.execute('SELECT value FROM caller_work').fetchall(), [])
            with self.assertRaisesRegex(RuntimeError, 'caller row factory error'):
                db.execute('SELECT 1').fetchone()
            self.assertEqual(calls, [(1,)])

    def test_lookup_raises_validation_and_sql_errors_on_idle_connection(self):
        with closing(sqlite3.connect(':memory:')) as db:
            with self.assertRaisesRegex(ValueError, 'SHA-256'):
                _RECEIPT.lookup(db, 'A' * 64)
            with self.assertRaisesRegex(sqlite3.OperationalError, 'no such table'):
                _RECEIPT.lookup(db, _KEY)
            self.assertFalse(db.in_transaction)

    def test_lookup_rejects_dirty_observer_without_changing_its_isolation(self):
        uri = _shared_memory_uri()
        with (closing(sqlite3.connect(uri, uri=True, timeout=0)) as writer,
              closing(sqlite3.connect(uri, uri=True, timeout=0)) as observer):
            self.assert_memory_connection(writer)
            self.assert_memory_connection(observer)
            _RECEIPT.initialize(writer)
            observer.execute('PRAGMA read_uncommitted=1')
            writer.execute('BEGIN IMMEDIATE')
            writer.execute("INSERT INTO main.review_receipts VALUES (?, 'CLAIMED')", (_KEY,))
            statements = []
            observer.set_trace_callback(statements.append)
            with self.assertRaisesRegex(ValueError, 'read_uncommitted'):
                _RECEIPT.lookup(observer, _KEY)
            self.assertEqual(statements, ['PRAGMA read_uncommitted'])
            self.assertTrue(writer.in_transaction)
            self.assertFalse(observer.in_transaction)
            writer.execute('ROLLBACK')
            with self.assertRaisesRegex(ValueError, 'read_uncommitted'):
                _RECEIPT.lookup(observer, _KEY)
            self.assertEqual(observer.execute('PRAGMA read_uncommitted').fetchone(), (1,))
            self.assertIs(_RECEIPT.lookup(writer, _KEY), False)

    def test_lookup_rejects_missing_isolation_evidence(self):
        with closing(sqlite3.connect(':memory:')) as db:
            _RECEIPT.initialize(db)
            self.assertTrue(_RECEIPT.claim(db, _KEY))

            def suppress_isolation_pragma(action, name, *_args):
                if action == sqlite3.SQLITE_PRAGMA and name == 'read_uncommitted':
                    return sqlite3.SQLITE_IGNORE
                return sqlite3.SQLITE_OK

            db.set_authorizer(suppress_isolation_pragma)
            self.assertIsNone(db.execute('PRAGMA read_uncommitted').fetchone())
            with self.assertRaisesRegex(ValueError, 'read_uncommitted'):
                _RECEIPT.lookup(db, _KEY)
            self.assertFalse(db.in_transaction)
            self.assertEqual(db.execute('SELECT state FROM main.review_receipts').fetchall(), [('CLAIMED',)])

    def test_lookup_propagates_peer_lock_and_observes_absence_after_rollback(self):
        uri = _shared_memory_uri()
        with (closing(sqlite3.connect(uri, uri=True, timeout=0)) as writer,
              closing(sqlite3.connect(uri, uri=True, timeout=0)) as observer):
            self.assert_memory_connection(writer)
            self.assert_memory_connection(observer)
            _RECEIPT.initialize(writer)
            writer.execute('BEGIN IMMEDIATE')
            writer.execute("INSERT INTO main.review_receipts VALUES (?, 'CLAIMED')", (_KEY,))
            with self.assertRaisesRegex(sqlite3.OperationalError, 'locked|busy'):
                _RECEIPT.lookup(observer, _KEY)
            self.assertFalse(observer.in_transaction)
            self.assertTrue(writer.in_transaction)
            writer.execute('ROLLBACK')
            self.assertIs(_RECEIPT.lookup(observer, _KEY), False)
            self.assertFalse(observer.in_transaction)

    def test_lookup_requires_exact_key_and_claimed_state(self):
        with closing(sqlite3.connect(':memory:')) as db:
            db.execute('CREATE TABLE main.review_receipts ('
                       'receipt_key TEXT COLLATE NOCASE, state TEXT COLLATE NOCASE)')
            db.execute('INSERT INTO main.review_receipts VALUES (?, ?)', ('A' * 64, 'CLAIMED'))
            db.execute('INSERT INTO main.review_receipts VALUES (?, ?)', ('b' * 64, 'claimed'))
            db.execute('COMMIT')
            self.assertIs(_RECEIPT.lookup(db, _KEY), False)
            with self.assertRaisesRegex(ValueError, 'unrecognized receipt state'):
                _RECEIPT.lookup(db, 'b' * 64)

            db.execute('INSERT INTO main.review_receipts VALUES (?, ?)', (_KEY, 'CLAIMED'))
            db.commit()
            self.assertIs(_RECEIPT.lookup(db, _KEY), True)

    def test_lookup_rejects_multiple_exact_matches_in_existing_table(self):
        for states in (('CLAIMED', 'PENDING'), ('PENDING', 'CLAIMED'), ('CLAIMED', 'CLAIMED')):
            with (self.subTest(states=states),
                  closing(sqlite3.connect(':memory:', timeout=0)) as db):
                self.assert_memory_connection(db)
                db.execute('CREATE TABLE main.review_receipts ('
                           'receipt_key TEXT COLLATE NOCASE, state TEXT COLLATE NOCASE)')
                db.executemany('INSERT INTO main.review_receipts VALUES (?, ?)',
                               [(_KEY, state) for state in states])
                db.commit()

                changes = db.total_changes
                with self.assertRaisesRegex(ValueError, '^multiple exact matches for receipt key$'):
                    _RECEIPT.lookup(db, _KEY)
                self.assertEqual(db.total_changes, changes)
                self.assertFalse(db.in_transaction)

    def test_held_writer_blocks_independent_claim_and_keeps_its_transaction(self):
        uri = _shared_memory_uri()
        with (closing(sqlite3.connect(uri, uri=True, timeout=0)) as writer,
              closing(sqlite3.connect(uri, uri=True, timeout=0)) as contender):
            self.assertIsNot(writer, contender)
            self.assert_memory_connection(writer)
            self.assert_memory_connection(contender)
            _RECEIPT.initialize(writer)
            writer.execute('CREATE TABLE caller_work (value INTEGER)')
            writer.execute('BEGIN IMMEDIATE')
            writer.execute('INSERT INTO caller_work VALUES (1)')

            self.assert_claim_reports_contention(contender)
            self.assertTrue(writer.in_transaction)
            writer.execute('COMMIT')

            self.assertEqual(contender.execute('SELECT value FROM caller_work').fetchall(), [(1,)])
            self.assertEqual(contender.execute('SELECT receipt_key FROM main.review_receipts').fetchall(), [])

    def test_concurrent_same_digest_claims_commit_one_row(self):
        uri = _shared_memory_uri()
        at_commit = Event()
        release_commit = Event()
        first_outcome = Future()

        class PausedCommitConnection(sqlite3.Connection):
            def execute(self, sql, parameters=()):
                if sql == 'COMMIT':
                    # Wait outside SQLite after INSERT and before the real COMMIT.
                    if not self.in_transaction:
                        raise AssertionError('expected an open receipt transaction')
                    at_commit.set()
                    if not release_commit.wait(_WAIT_SECONDS):
                        raise TimeoutError('receipt commit was not released')
                return super().execute(sql, parameters)

        def first_claim():
            try:
                with closing(sqlite3.connect(uri, uri=True, timeout=0, factory=PausedCommitConnection)) as db:
                    self.assert_memory_connection(db)
                    inserted = _RECEIPT.claim(db, _KEY)
                    result = (id(db), inserted, db.in_transaction)
            except BaseException as error:
                first_outcome.set_exception(error)
            else:
                first_outcome.set_result(result)

        with closing(sqlite3.connect(uri, uri=True, timeout=0)) as contender:
            self.assert_memory_connection(contender)
            _RECEIPT.initialize(contender)
            worker = Thread(target=first_claim, daemon=True)
            worker.start()
            try:
                if not at_commit.wait(_WAIT_SECONDS):
                    if first_outcome.done():
                        first_outcome.result()
                    self.fail('first claim did not reach the commit boundary')
                self.assert_claim_reports_contention(contender)
                self.assertFalse(first_outcome.done())
            finally:
                release_commit.set()
                worker.join(_WAIT_SECONDS)

            self.assertFalse(worker.is_alive(), 'first claim did not finish')
            first_id, inserted, transaction_open = first_outcome.result(timeout=0)
            self.assertNotEqual(first_id, id(contender))
            self.assertIs(inserted, True)
            self.assertFalse(transaction_open)
            rows = contender.execute('SELECT receipt_key, state FROM main.review_receipts').fetchall()
            self.assertEqual(rows, [(_KEY, 'CLAIMED')])

    def test_initialize_preserves_caller_transaction(self):
        for mode, options in _CONNECTION_MODES:
            with self.subTest(mode=mode), closing(sqlite3.connect(':memory:', **options)) as db:
                db.execute('CREATE TABLE caller_work (value INTEGER)')
                db.execute('BEGIN')
                db.execute('INSERT INTO caller_work VALUES (1)')
                with self.assertRaisesRegex(ValueError, 'open transaction'):
                    _RECEIPT.initialize(db)
                self.assertTrue(db.in_transaction)
                self.assertEqual(db.execute('SELECT value FROM caller_work').fetchall(), [(1,)])
                self.assertIsNone(db.execute("SELECT name FROM main.sqlite_master WHERE name='review_receipts'").fetchone())
                db.execute('ROLLBACK')
                self.assertEqual(db.execute('SELECT value FROM caller_work').fetchall(), [])

    def test_initialize_requires_a_main_table(self):
        for same_named_view in (False, True):
            with self.subTest(same_named_view=same_named_view), closing(sqlite3.connect(':memory:')) as db:
                if same_named_view:
                    db.execute("CREATE VIEW main.review_receipts AS SELECT 1")
                else:
                    db.execute('PRAGMA temp_store=MEMORY')
                    db.execute('CREATE TEMP TABLE review_receipts (receipt_key TEXT PRIMARY KEY, state TEXT)')

                    def ignore_create(action, name, *_):
                        if action == sqlite3.SQLITE_CREATE_TABLE and name == 'review_receipts':
                            return sqlite3.SQLITE_IGNORE
                        return sqlite3.SQLITE_OK

                    db.set_authorizer(ignore_create)
                with self.assertRaisesRegex(RuntimeError, '^receipt table was not initialized$'):
                    _RECEIPT.initialize(db)
                self.assertFalse(db.in_transaction)
                self.assertEqual(db.execute(
                    "SELECT type FROM main.sqlite_master WHERE name = 'review_receipts'"
                ).fetchall(), [('view',)] if same_named_view else [])
                if not same_named_view:
                    self.assertEqual(db.execute("SELECT * FROM temp.review_receipts").fetchall(), [])

    def test_initialize_rejects_missing_receipt_columns_without_changing_schema(self):
        for missing, remaining in (
            ('receipt_key', 'state TEXT'),
            ('state', 'receipt_key TEXT PRIMARY KEY'),
        ):
            with self.subTest(missing=missing), closing(sqlite3.connect(':memory:')) as db:
                db.execute(f'CREATE TABLE main.review_receipts ({remaining})')
                schema_query = "SELECT sql FROM main.sqlite_master WHERE name = 'review_receipts'"
                original = db.execute(schema_query).fetchone()
                with self.assertRaisesRegex(sqlite3.OperationalError, f'^no such column: {missing}$'):
                    _RECEIPT.initialize(db)
                self.assertFalse(db.in_transaction)
                self.assertEqual(db.execute(schema_query).fetchone(), original)
                self.assertEqual(db.total_changes, 0)

    def test_initialize_observes_existing_table_without_changing_row_factory(self):
        with closing(sqlite3.connect(':memory:')) as db:
            db.execute('CREATE TABLE Review_Receipts (Receipt_Key TEXT PRIMARY KEY, State TEXT)')
            before = db.execute("SELECT sql FROM main.sqlite_master WHERE name = 'Review_Receipts'").fetchone()

            def row_factory(_cursor, _row):
                raise AssertionError('caller row factory must not read the schema proof')

            db.row_factory = row_factory
            _RECEIPT.initialize(db)
            self.assertIs(db.row_factory, row_factory)
            self.assertFalse(db.in_transaction)
            db.row_factory = None
            self.assertEqual(db.execute(
                "SELECT sql FROM main.sqlite_master WHERE name = 'Review_Receipts'"
            ).fetchone(), before)

    def test_receipt_target_is_main_even_with_a_same_named_memory_temp_table(self):
        with closing(sqlite3.connect(':memory:')) as db:
            db.execute('PRAGMA temp_store=MEMORY')
            db.execute('CREATE TEMP TABLE review_receipts (receipt_key TEXT PRIMARY KEY, state TEXT)')
            _RECEIPT.initialize(db)
            self.assertTrue(_RECEIPT.claim(db, _KEY))
            self.assertFalse(_RECEIPT.claim(db, _KEY))
            self.assertIs(_RECEIPT.lookup(db, _KEY), True)
            self.assertEqual(db.execute('SELECT receipt_key FROM main.review_receipts').fetchall(), [(_KEY,)])
            self.assertEqual(db.execute('SELECT receipt_key FROM temp.review_receipts').fetchall(), [])

    def test_count_changes_result_is_exhausted_before_commit(self):
        with closing(sqlite3.connect(':memory:')) as db:
            _RECEIPT.initialize(db)
            db.execute('PRAGMA count_changes=ON')
            self.assertTrue(_RECEIPT.claim(db, _KEY))
            self.assertFalse(_RECEIPT.claim(db, _KEY))
            self.assertFalse(db.in_transaction)
            self.assertEqual(db.execute('SELECT receipt_key FROM review_receipts').fetchall(), [(_KEY,)])

    def test_count_changes_claim_skips_caller_row_factory(self):
        for mode, options in _CONNECTION_MODES:
            with self.subTest(mode=mode), closing(sqlite3.connect(':memory:', **options)) as db:
                _RECEIPT.initialize(db)
                db.execute('PRAGMA count_changes=ON')
                calls = []

                def reject_rows(_cursor, row):
                    calls.append(row)
                    raise RuntimeError('caller row factory error')

                db.row_factory = reject_rows
                self.assertIs(_RECEIPT.claim(db, _KEY), True)
                self.assertIs(_RECEIPT.claim(db, _KEY), False)
                self.assertFalse(db.in_transaction)
                self.assertEqual(calls, [])
                self.assertIs(db.row_factory, reject_rows)
                with closing(db.cursor()) as check:
                    check.row_factory = None
                    self.assertEqual(check.execute('SELECT receipt_key, state FROM main.review_receipts').fetchall(),
                                     [(_KEY, 'CLAIMED')])
                with self.assertRaisesRegex(RuntimeError, 'caller row factory error'):
                    db.execute('SELECT 1').fetchone()
                self.assertEqual(calls, [(1,)])

    def test_claim_preserves_caller_transaction(self):
        with closing(sqlite3.connect(':memory:')) as db:
            _RECEIPT.initialize(db)
            db.execute('CREATE TABLE caller_work (value INTEGER)')
            db.execute('BEGIN')
            db.execute('INSERT INTO caller_work VALUES (1)')
            with self.assertRaisesRegex(ValueError, 'open transaction'):
                _RECEIPT.claim(db, _KEY)
            self.assertTrue(db.in_transaction)
            self.assertEqual(db.execute('SELECT value FROM caller_work').fetchall(), [(1,)])
            self.assertEqual(db.execute('SELECT receipt_key FROM review_receipts').fetchall(), [])
            db.execute('ROLLBACK')
            self.assertEqual(db.execute('SELECT value FROM caller_work').fetchall(), [])

    def test_invalid_digest_leaves_connection_idle(self):
        with closing(sqlite3.connect(':memory:')) as db:
            _RECEIPT.initialize(db)
            for key in ('A' * 64, _KEY + '\n', None):
                with self.subTest(key=key), self.assertRaisesRegex(ValueError, 'SHA-256'):
                    _RECEIPT.claim(db, key)
            self.assertFalse(db.in_transaction)
            self.assertEqual(db.execute('SELECT receipt_key FROM review_receipts').fetchall(), [])

    def test_check_constraint_error_is_not_reported_as_duplicate(self):
        with closing(sqlite3.connect(':memory:')) as db:
            db.execute("CREATE TABLE review_receipts (receipt_key TEXT PRIMARY KEY, state TEXT CHECK(state = 'OTHER'))")
            _RECEIPT.initialize(db)
            with self.assertRaisesRegex(sqlite3.IntegrityError, 'CHECK constraint failed'):
                _RECEIPT.claim(db, _KEY)
            self.assertFalse(db.in_transaction)
            self.assertEqual(db.execute('SELECT receipt_key FROM review_receipts').fetchall(), [])

    def test_statement_that_already_rolled_back_preserves_original_error(self):
        with closing(sqlite3.connect(':memory:')) as db:
            _RECEIPT.initialize(db)
            db.execute(
                "CREATE TRIGGER stop_claim BEFORE INSERT ON review_receipts "
                "BEGIN SELECT RAISE(ROLLBACK, 'controlled trigger failure'); END"
            )
            with self.assertRaisesRegex(sqlite3.IntegrityError, 'controlled trigger failure'):
                _RECEIPT.claim(db, _KEY)
            self.assertFalse(db.in_transaction)
            self.assertEqual(db.execute('SELECT receipt_key FROM review_receipts').fetchall(), [])

    def test_commit_failure_rolls_back_uncommitted_claim(self):
        for mode, options in _CONNECTION_MODES:
            with self.subTest(mode=mode), closing(sqlite3.connect(':memory:', **options)) as db:
                db.execute('PRAGMA foreign_keys = ON')
                db.execute('CREATE TABLE allowed_states (state TEXT PRIMARY KEY)')
                db.execute(
                    'CREATE TABLE review_receipts (receipt_key TEXT PRIMARY KEY, '
                    'state TEXT REFERENCES allowed_states(state) DEFERRABLE INITIALLY DEFERRED)'
                )
                _RECEIPT.initialize(db)
                with self.assertRaisesRegex(sqlite3.IntegrityError, 'FOREIGN KEY constraint failed') as failure:
                    _RECEIPT.claim(db, _KEY)
                self.assertFalse(hasattr(failure.exception, 'receipt_recovery'))
                self.assertFalse(db.in_transaction)
                self.assertEqual(db.execute('SELECT receipt_key FROM review_receipts').fetchall(), [])

    def test_ignored_begin_stops_before_insert(self):
        with closing(sqlite3.connect(':memory:', isolation_level=None)) as db:
            _RECEIPT.initialize(db)

            def ignore_begin(action, operation, *_):
                if action == sqlite3.SQLITE_TRANSACTION and operation == 'BEGIN':
                    return sqlite3.SQLITE_IGNORE
                return sqlite3.SQLITE_OK

            db.set_authorizer(ignore_begin)
            with self.assertRaisesRegex(RuntimeError, '^receipt write transaction did not start$'):
                _RECEIPT.claim(db, _KEY)
            self.assertFalse(db.in_transaction)
            self.assertFalse(_RECEIPT.lookup(db, _KEY))

    def test_begin_error_after_transaction_start_rolls_back(self):
        error = sqlite3.OperationalError('synthetic error after BEGIN IMMEDIATE')

        class RaiseAfterBegin(sqlite3.Connection):
            fail_begin = False

            def execute(self, sql, parameters=()):
                cursor = super().execute(sql, parameters)
                if sql == 'BEGIN IMMEDIATE' and self.fail_begin:
                    cursor.close()
                    raise error
                return cursor

        old_key = 'b' * 64
        for mode, options in _CONNECTION_MODES:
            with (self.subTest(mode=mode),
                  closing(sqlite3.connect(':memory:', timeout=0, factory=RaiseAfterBegin,
                                          **options)) as db):
                self.assert_memory_connection(db)
                _RECEIPT.initialize(db)
                self.assertIs(_RECEIPT.claim(db, old_key), True)
                db.fail_begin = True

                with self.assertRaises(sqlite3.OperationalError) as failure:
                    _RECEIPT.claim(db, _KEY)

                self.assertIs(failure.exception, error)
                self.assertFalse(hasattr(failure.exception, 'receipt_recovery'))
                self.assertFalse(db.in_transaction)
                self.assertIs(_RECEIPT.lookup(db, _KEY), False)
                self.assertIs(_RECEIPT.lookup(db, old_key), True)
                self.assertEqual(db.total_changes, 1)

    def test_ignored_commit_does_not_report_a_new_or_existing_claim(self):
        for already_claimed in (False, True):
            with self.subTest(already_claimed=already_claimed), closing(sqlite3.connect(':memory:')) as db:
                _RECEIPT.initialize(db)
                if already_claimed:
                    self.assertTrue(_RECEIPT.claim(db, _KEY))

                def ignore_commit(action, operation, *_):
                    if action == sqlite3.SQLITE_TRANSACTION and operation == 'COMMIT':
                        return sqlite3.SQLITE_IGNORE
                    return sqlite3.SQLITE_OK

                db.set_authorizer(ignore_commit)
                with self.assertRaisesRegex(RuntimeError, '^receipt write transaction did not commit$') as failure:
                    _RECEIPT.claim(db, _KEY)
                self.assertFalse(hasattr(failure.exception, 'receipt_recovery'))
                self.assertFalse(db.in_transaction)
                self.assertIs(_RECEIPT.lookup(db, _KEY), already_claimed)

    def test_ignored_rollback_reports_open_transaction_with_primary_error(self):
        with closing(sqlite3.connect(':memory:')) as db:
            db.execute('PRAGMA foreign_keys = ON')
            db.execute('CREATE TABLE allowed_states (state TEXT PRIMARY KEY)')
            db.execute(
                'CREATE TABLE review_receipts (receipt_key TEXT PRIMARY KEY, '
                'state TEXT REFERENCES allowed_states(state) DEFERRABLE INITIALLY DEFERRED)'
            )

            def ignore_rollback(action, operation, *_):
                if action == sqlite3.SQLITE_TRANSACTION and operation == 'ROLLBACK':
                    return sqlite3.SQLITE_IGNORE
                return sqlite3.SQLITE_OK

            db.set_authorizer(ignore_rollback)
            with self.assertRaisesRegex(sqlite3.IntegrityError, 'FOREIGN KEY constraint failed') as failure:
                _RECEIPT.claim(db, _KEY)
            self.assertEqual(failure.exception.receipt_recovery, {
                'rollback_failed': True, 'reconciliation_required': True, 'rollback_errorcode': None,
            })
            self.assertTrue(db.in_transaction)
            db.set_authorizer(lambda *_: sqlite3.SQLITE_OK)
            # Prepare a fresh statement after replacing the test authorizer.
            db.execute('ROLLBACK TRANSACTION')
            self.assertFalse(db.in_transaction)
            self.assertFalse(_RECEIPT.lookup(db, _KEY))

    def test_rollback_failure_preserves_primary_and_reports_redacted_recovery(self):
        attempts = []
        errors = {}
        private_detail = 'synthetic private rollback diagnostic'

        class ObservedConnection(sqlite3.Connection):
            def execute(self, sql, parameters=()):
                if sql in ('BEGIN IMMEDIATE', 'COMMIT', 'ROLLBACK'):
                    attempts.append(sql)
                try:
                    return super().execute(sql, parameters)
                except sqlite3.Error as error:
                    errors[sql] = error
                    if sql == 'ROLLBACK':
                        error.args = (private_detail,)
                    raise

        def deny_rollback(action, name, *_):
            if action == sqlite3.SQLITE_TRANSACTION and name == 'ROLLBACK':
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        with closing(sqlite3.connect(':memory:', factory=ObservedConnection)) as db:
            self.assertEqual(db.execute('PRAGMA database_list').fetchall(), [(0, 'main', '')])
            db.execute('PRAGMA foreign_keys = ON')
            db.execute('CREATE TABLE allowed_states (state TEXT PRIMARY KEY)')
            db.execute(
                'CREATE TABLE main.review_receipts (receipt_key TEXT PRIMARY KEY, '
                'state TEXT REFERENCES allowed_states(state) DEFERRABLE INITIALLY DEFERRED)'
            )
            _RECEIPT.initialize(db)
            db.set_authorizer(deny_rollback)
            try:
                _RECEIPT.claim(db, _KEY)
            except sqlite3.IntegrityError as primary:
                self.assertRegex(str(primary), 'FOREIGN KEY constraint failed')
                self.assertIs(primary, errors['COMMIT'])
                self.assertIsInstance(errors['ROLLBACK'], sqlite3.DatabaseError)
                code = getattr(errors['ROLLBACK'], 'sqlite_errorcode', None)
                if hasattr(primary, 'sqlite_errorcode'):
                    self.assertEqual(primary.sqlite_errorcode, sqlite3.SQLITE_CONSTRAINT_FOREIGNKEY)
                    self.assertEqual(code, sqlite3.SQLITE_AUTH)
                self.assertEqual(primary.receipt_recovery, {
                    'rollback_failed': True, 'reconciliation_required': True, 'rollback_errorcode': code,
                })
                self.assertIsNone(primary.__cause__)
                self.assertIsNone(primary.__context__)
                rendered = ''.join(format_exception(type(primary), primary, primary.__traceback__))
                self.assertIn('in execute', rendered)
                self.assertNotIn(private_detail, rendered + repr(primary.receipt_recovery))
            else:
                self.fail('expected the original deferred COMMIT error')
            self.assertTrue(db.in_transaction)
        self.assertEqual(attempts, ['BEGIN IMMEDIATE', 'COMMIT', 'ROLLBACK'])


if __name__ == '__main__':
    unittest.main()
