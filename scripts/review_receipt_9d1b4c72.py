"""Atomic receipt claims for a host-controlled SQLite database.

Claims prevent duplicate emission attempts only when every emitter uses the same
reliable database. A claim is not proof of delivery or recipient processing.
Interrupted claims are intentionally never automatically retried.
"""
from contextlib import closing
import re
import sqlite3

_KEY = re.compile(r"[0-9a-f]{64}\Z")


class _ReceiptParameter(str):
    """Bind the digest text directly through SQLite's parameter protocol."""

    def __conform__(self, protocol):
        if protocol is sqlite3.PrepareProtocol:
            return str.__str__(self)
        return None


def _validated_key_parameter(receipt_key):
    """Build a SQLite parameter from the digest's actual validated text."""
    if not isinstance(receipt_key, str) or not _KEY.fullmatch(receipt_key):
        raise ValueError("receipt key must be a lowercase SHA-256 digest")
    return _ReceiptParameter(str.__str__(receipt_key))


def _lookup_exact(cursor, receipt_key):
    """Check for one exact CLAIMED receipt in the cursor's snapshot."""
    # A legacy numeric column can coerce distinct digests to the same value.
    rows = cursor.execute(
        "SELECT state COLLATE BINARY = 'CLAIMED' FROM main.review_receipts "
        "WHERE receipt_key COLLATE BINARY = ? AND typeof(receipt_key) = 'text' LIMIT 2",
        (receipt_key,),
    ).fetchall()
    if not rows:
        return False
    if len(rows) > 1:
        raise ValueError("multiple exact matches for receipt key")
    if rows[0][0] != 1:
        raise ValueError("unrecognized receipt state")
    return True


def initialize(connection):
    """Ensure the main receipt table and its required columns exist."""
    if connection.in_transaction:
        raise ValueError("connection must not have an open transaction")
    connection.execute(
        "CREATE TABLE IF NOT EXISTS main.review_receipts ("
        "receipt_key TEXT PRIMARY KEY, state TEXT NOT NULL CHECK(state = 'CLAIMED'))"
    )
    with closing(connection.cursor()) as cursor:
        cursor.row_factory = None
        observed = cursor.execute(
            "SELECT 1 FROM main.sqlite_master "
            "WHERE name = 'review_receipts' COLLATE NOCASE AND type = 'table'"
        ).fetchone()
        if observed != (1,):
            raise RuntimeError("receipt table was not initialized")
        cursor.execute("SELECT receipt_key, state FROM main.review_receipts LIMIT 0")


def claim(connection, receipt_key):
    """Atomically claim one digest. Return True once, False for an exact duplicate.

    Requires an idle connection. Each claim checks for an existing exact
    CLAIMED row under the write reservation before attempting insertion.
    A new claim requires a counted insert and one exact CLAIMED row.
    Invalid keys, unconfirmed receipts and database errors raise. The host
    must fail closed on errors, bind the digest to its verified identity and
    reconcile ambiguous effects.

    Transaction start and commit must be reflected in the connection state.
    If rollback raises an ordinary exception or leaves the transaction open,
    the original exception carries a receipt_recovery mapping with rollback_failed,
    reconciliation_required, and a numeric rollback_errorcode when available.
    """
    receipt_key = _validated_key_parameter(receipt_key)
    if connection.in_transaction:
        raise ValueError("connection must not have an open transaction")
    try:
        connection.execute("BEGIN IMMEDIATE")
        if not connection.in_transaction:
            raise RuntimeError("receipt write transaction did not start")
        with closing(connection.cursor()) as row:
            row.row_factory = None
            inserted = False
            if not _lookup_exact(row, receipt_key):
                row.execute(
                    "INSERT INTO main.review_receipts (receipt_key, state) VALUES (?, 'CLAIMED') "
                    "ON CONFLICT(receipt_key) DO NOTHING",
                    (receipt_key,),
                )
                # Consume a count_changes result before checking the insert.
                row.fetchall()
                inserted = row.rowcount == 1
                if not _lookup_exact(row, receipt_key):
                    operation = "receipt insert" if inserted else "skipped receipt insert"
                    raise ValueError(f"{operation} without an exact CLAIMED row")
                if not inserted:
                    raise ValueError("skipped receipt insert produced an unexpected CLAIMED row")
        # SQL transaction control also works with sqlite3 autocommit=True,
        # where the driver's commit() and rollback() methods are no-ops.
        connection.execute("COMMIT")
        if connection.in_transaction:
            raise RuntimeError("receipt write transaction did not commit")
    except BaseException as error:
        if connection.in_transaction:
            code = None
            try:
                connection.execute("ROLLBACK")
            except Exception as rollback_error:
                code = getattr(rollback_error, "sqlite_errorcode", None)
                rollback_failed = True
            else:
                rollback_failed = connection.in_transaction
            if rollback_failed:
                error.receipt_recovery = {
                    "rollback_failed": True,
                    "reconciliation_required": True,
                    "rollback_errorcode": code if type(code) is int else None,
                }
        raise
    return inserted


def lookup(connection, receipt_key):
    """Return whether an exact local CLAIMED receipt is visible in a committed read.

    Require an idle connection with observable read_uncommitted=0 and preserve
    caller settings. To reconcile a commit, use an independent connection to
    the same database after the writer's transaction ends. Multiple exact
    matches are ambiguous and raise. Absence or errors do not authorize replay.
    """
    receipt_key = _validated_key_parameter(receipt_key)
    if connection.in_transaction:
        raise ValueError("connection must not have an open transaction")
    with closing(connection.cursor()) as cursor:
        cursor.row_factory = None
        isolation = cursor.execute("PRAGMA read_uncommitted").fetchone()
        if (type(isolation) is not tuple or len(isolation) != 1
                or type(isolation[0]) is not int or isolation[0] != 0):
            raise ValueError("lookup requires observable read_uncommitted = 0")
        return _lookup_exact(cursor, receipt_key)
