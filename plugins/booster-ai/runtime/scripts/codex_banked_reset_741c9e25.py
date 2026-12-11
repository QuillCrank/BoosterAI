"""Coordinate one earned Codex reset in a host-authorized account-wide store."""

from contextlib import contextmanager
from decimal import Decimal
import json
from pathlib import Path
import stat
import time
from uuid import uuid4

import codex_quota_c8e13a62 as quota


_ACCEPTED = {"reset", "alreadyRedeemed"}


def _authorized_read(read, expected, executor, store, clock):
    """Get fresh data attributed to this task and its single account writer and store."""
    try:
        request = read()
    except OSError:
        return None
    if not isinstance(request, dict) or request.get("expected") != expected:
        return None
    now = int(clock())
    result, authority, windows = quota.observation_at(request, now)
    if (result is None or authority.get("accountWideExecutor") != executor
            or authority.get("accountStore") != str(store)):
        return None
    return request, now, windows


def _account_store(connection):
    """Reject an ephemeral database and stores that cannot durably journal the receipt."""
    _, _, filename = next(row for row in connection.execute("PRAGMA database_list") if row[1] == "main")
    if not filename:
        return None
    path = Path(filename)
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or path != path.resolve(strict=True)
            or getattr(info, "st_file_attributes", 0) & 0x400
            or connection.execute("PRAGMA main.journal_mode").fetchone()[0] not in ("delete", "truncate", "persist", "wal")):
        return None
    return path


def _create_table(connection):
    """Keep one unresolved receipt per account and never reuse a processed credit."""
    connection.execute('''CREATE TABLE IF NOT EXISTS main.booster_codex_reset_receipts (
        account TEXT NOT NULL, credit TEXT NOT NULL, executor TEXT NOT NULL,
        request_key TEXT NOT NULL UNIQUE, windows TEXT NOT NULL, applied_at INTEGER, closed_at INTEGER,
        phase TEXT NOT NULL CHECK (phase IN ('pending', 'applied', 'closed')),
        PRIMARY KEY (account, credit))''')
    connection.execute('''CREATE UNIQUE INDEX IF NOT EXISTS main.booster_codex_reset_one_pending
        ON booster_codex_reset_receipts(account) WHERE phase IN ('pending', 'applied')''')

    # A separate tombstone preserves compatibility with the existing phase CHECK.
    connection.execute("""CREATE TABLE IF NOT EXISTS main.booster_codex_reset_denials (
        request_key TEXT PRIMARY KEY NOT NULL)""")


def _record_denial(connection, key, observed_at):
    """Seal the original refusal without recording it as a successful reset."""
    closed = connection.execute("""UPDATE main.booster_codex_reset_receipts
        SET phase='closed', closed_at=? WHERE request_key=? AND phase='pending'""",
        (observed_at, key)).rowcount
    if closed != 1:
        raise RuntimeError("reset denial has no original pending receipt")
    connection.execute("INSERT INTO main.booster_codex_reset_denials (request_key) VALUES (?)", (key,))


def _pending(connection, account):
    """Read the unresolved receipt under the same account-store write transaction."""
    return connection.execute('''SELECT credit, executor, request_key, windows, phase, applied_at
        FROM main.booster_codex_reset_receipts WHERE account = ? AND phase <> 'closed' ''', (account,)).fetchone()


def receipt_status(connection, expected, executor, *, read, clock=time.time):
    """Read the authoritative account hold without creating tables or issuing RPCs."""
    if connection.in_transaction:
        return "unknown"
    store = _account_store(connection)
    if store is None or _authorized_read(read, expected, executor, store, clock) is None:
        return "unknown"
    table = connection.execute("SELECT 1 FROM main.sqlite_schema WHERE name='booster_codex_reset_receipts'").fetchone()
    return "pending" if table and _pending(connection, expected["accountId"]) else "clear"


@contextmanager
def _transaction(connection):
    """Serialize writers and commit explicitly, including on autocommit connections."""
    connection.execute("BEGIN IMMEDIATE")
    try:
        yield
        connection.execute("COMMIT")
    except BaseException:
        if connection.in_transaction:
            connection.execute("ROLLBACK")
        raise


def _window_pin(offer):
    """Retain covered durations and exact pre-reset window identities and usage."""
    return {
        "coverage": sorted(offer["coverage"]),
        "before": {str(m): [str(used), reset] for m, (used, reset) in offer["windows"].items()},
    }


def _same_operation(offer, credit, executor, saved):
    """Require the original credit, scope, and windows at the action boundary."""
    if offer is None or (offer["creditId"], offer["executor"]) != (credit, executor):
        return False
    current = _window_pin(offer)
    return (current["coverage"] == saved["coverage"]
            and {m: pair[1] for m, pair in current["before"].items()}
            == {m: pair[1] for m, pair in saved["before"].items()})


def _refreshed(saved, current):
    """Confirm actual renewal of every affected window before releasing the account."""
    for duration, (old_used, old_reset) in saved["before"].items():
        window = current.get(int(duration))
        if window is None or window[0] >= Decimal(old_used) or window[1] <= old_reset:
            return False
    return bool(saved["before"])


def _acknowledged(value):
    """Recognize only the normalized App Server success outcomes."""
    return isinstance(value, str) and value in _ACCEPTED


def execute(connection, expected, executor, *, read, consume, stopped, recover=False, clock=time.time):
    """Execute or recover one logical operation through a trusted host adapter.

    The host supplies the existing authoritative account-wide connection, verified
    consent and scope, STOP callback, and exact-ID RPC. The consume callback may
    return "denied" or raise PermissionError only for a definitive host refusal.
    An uncertain request must keep its original receipt pending, including when
    consume raises TimeoutError or another non-denial OSError.
    """
    if stopped():
        return "STOPPED"
    if connection.in_transaction or not isinstance(expected, dict) or expected.get("sessionId") != executor:
        return "RESET_AUTOMATION_DISABLED"
    store = _account_store(connection)
    if store is None:
        return "RESET_AUTOMATION_DISABLED"
    initial = _authorized_read(read, expected, executor, store, clock)
    if initial is None:
        return "RESET_AUTOMATION_DISABLED"
    account = expected["accountId"]
    executor_scope = json.dumps([expected["hostId"], executor, expected["title"]])
    connection.execute("PRAGMA main.synchronous = FULL")
    with _transaction(connection):
        _create_table(connection)
        receipt = _pending(connection, account)
        if receipt is None:
            if recover:
                return "RESET_NO_PENDING"
            request, now, _ = initial
            decision, offer = quota.assess(request, now=now)
            if offer is None:
                return decision
            credit = offer["creditId"]
            if connection.execute("""SELECT 1 FROM main.booster_codex_reset_denials AS denial
                    JOIN main.booster_codex_reset_receipts AS receipt USING (request_key)
                    WHERE receipt.account=? AND receipt.credit=?""", (account, credit)).fetchone():
                return "RESET_DENIED"
            last_closed, = connection.execute('''SELECT MAX(closed_at)
                FROM main.booster_codex_reset_receipts WHERE account=?''', (account,)).fetchone()
            if last_closed is not None and request["observation"]["observedAt"] <= last_closed:
                return "RESET_SCOPE_ALREADY_OBSERVED"
            if connection.execute('''SELECT 1 FROM main.booster_codex_reset_receipts
                    WHERE account=? AND credit=?''', (account, credit)).fetchone():
                return "RESET_CREDIT_RECORDED"
            key = str(uuid4())
            windows = json.dumps({**_window_pin(offer), "observedAt": request["observation"]["observedAt"]}, sort_keys=True)
            receipt = credit, executor_scope, key, windows, "pending", None
            connection.execute('''INSERT INTO main.booster_codex_reset_receipts
                (account,credit,executor,request_key,windows,phase) VALUES (?,?,?,?,?,?)''', (account, *receipt[:5]))
        elif not recover:
            return "RESET_PENDING"
    # The key and selected credit are durably committed before the first possible send.
    credit, owner, key, saved_bytes = receipt[:4]
    if owner != executor_scope:
        return "RESET_AUTOMATION_DISABLED"
    saved = json.loads(saved_bytes)
    with _transaction(connection):
        current = _pending(connection, account)
        if current is None or current[:4] != receipt[:4]:
            return "RESET_PENDING"
        if stopped():
            return "STOPPED"
        fresh = _authorized_read(read, expected, executor, store, clock)
        if fresh is None:
            return "RESET_PENDING"
        request, now, windows = fresh
        read_at = request["observation"]["observedAt"]
        if read_at < saved["observedAt"]:
            return "RESET_PENDING"
        applied_at = current[5]
        if current[4] == "pending":
            evidence = request["observation"].get("originalResetReceipt")
            exact = (isinstance(evidence, dict) and evidence.get("creditId") == credit
                     and evidence.get("idempotencyKey") == key)
            if exact and evidence.get("outcome") == "denied":
                if stopped():
                    return "STOPPED"
                _record_denial(connection, key, read_at)
                return "RESET_DENIED"
            if not exact or not _acknowledged(evidence.get("outcome")):
                _, offer = quota.assess(request, now=now)
                if not _same_operation(offer, credit, executor, saved):
                    return "RESET_PENDING"
                if stopped():
                    return "STOPPED"
                try:
                    outcome = consume(creditId=credit, idempotencyKey=key)
                except PermissionError:
                    outcome = "denied"
                except OSError:
                    return "RESET_PENDING"
                if isinstance(outcome, str) and outcome == "denied":
                    _record_denial(connection, key, read_at)
                    return "RESET_DENIED"
                if not _acknowledged(outcome):
                    return "RESET_PENDING"
            applied_at = max(now, int(clock()))
            connection.execute("UPDATE main.booster_codex_reset_receipts SET phase='applied',applied_at=? WHERE request_key=?",
                               (applied_at, key))
    # Preserve the acknowledged state if the follow-up read fails or the process exits.
    if stopped():
        return "STOPPED"
    fresh = _authorized_read(read, expected, executor, store, clock)
    if (fresh is None or fresh[0]["observation"]["observedAt"] <= applied_at
            or not _refreshed(saved, fresh[2])):
        return "WAIT_FOR_RESET_REFRESH"
    with _transaction(connection):
        if stopped():
            return "STOPPED"
        changed = connection.execute('''UPDATE main.booster_codex_reset_receipts SET phase='closed',closed_at=?
            WHERE account=? AND request_key=? AND phase='applied' ''',
                                     (fresh[0]["observation"]["observedAt"], account, key)).rowcount
    return "RESET_CONFIRMED" if changed else "RESET_PENDING"
