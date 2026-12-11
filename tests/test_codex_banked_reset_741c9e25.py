"""Exercise the account-wide reset contract with a disk store and inert transport."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from copy import deepcopy
from decimal import Decimal
from pathlib import Path
import sqlite3
import subprocess
import sys
from threading import Barrier
import unittest

from repo_temp import workspace

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import codex_banked_reset_741c9e25 as banked
import codex_quota_c8e13a62 as quota


NOW = 2_000_000_000
WEEK, HOURS = 10_080, 300
EXECUTOR = "designated-account-writer"
CREDIT = "synthetic-free-credit"


class ResetContractTests(unittest.TestCase):
    def setUp(self):
        self.root = workspace(self)
        self.store = self.root / "account.sqlite3"
        with closing(sqlite3.connect(self.store)):
            pass

    def request(self, *, weekly=98, five_hour=96, credit="1999", task=EXECUTOR):
        scope = {"client": "codex", "hostId": "fixture-host", "accountId": "fixture-account",
                 "sessionId": task, "title": "Fixture " + task}
        result = {"accountId": scope["accountId"], "rateLimitsByLimitId": {"codex": {
            "credits": {"balance": credit},
            "primary": {"windowDurationMins": HOURS, "usedPercent": five_hour, "resetsAt": NOW + 900},
            "secondary": {"windowDurationMins": WEEK, "usedPercent": weekly, "resetsAt": NOW + 3600},
        }}, "rateLimitResetCredits": {"availableCount": 1, "credits": [
            {"id": CREDIT, "resetType": "codexRateLimits", "status": "available", "expiresAt": NOW + 600},
        ]}}
        authority = {"coverageByCreditId": {CREDIT: [WEEK, HOURS]}, "assistantAllowed": True,
                     "customerApproved": True, "approvedCreditId": CREDIT, "accountWideExecutor": EXECUTOR,
                     "accountStore": str(self.store), "accountReceipt": "clear"}
        return {"expected": scope, "observation": {"scope": dict(scope), "observedAt": NOW, "result": result,
                                                    "resetAuthority": authority}, "checkpointed": False}

    def run_reset(self, request, read, consume, *, recover=False, stopped=lambda: False, store=None):
        """Use a new SQLite connection each time, as independent callers do."""
        observed = NOW

        def timed_read():
            nonlocal observed
            reply = read()
            observed = max(observed, reply["observation"]["observedAt"])
            return reply

        with closing(sqlite3.connect(store or self.store, timeout=10)) as conn:
            return banked.execute(conn, request["expected"], EXECUTOR, read=timed_read, consume=consume,
                                  stopped=stopped, recover=recover, clock=lambda: observed)

    def receipt(self):
        """Observe only the committed receipt through a separate SQLite reader."""
        with closing(sqlite3.connect(self.store, timeout=10)) as conn:
            return conn.execute("SELECT credit,request_key,phase FROM booster_codex_reset_receipts").fetchone()

    @staticmethod
    def renew(request, *, later=True):
        """Simulate the service publishing an observed renewal in both covered windows."""
        bucket = request["observation"]["result"]["rateLimitsByLimitId"]["codex"]
        for field in ("primary", "secondary"):
            bucket[field].update(usedPercent=0, resetsAt=NOW + bucket[field]["windowDurationMins"] * 60)
        if later:
            request["observation"]["observedAt"] += 1

    def test_explicit_denial_is_terminal_across_connections_and_recovery(self):
        request = self.request()
        calls = []

        def denied(**values):
            calls.append(values)
            raise PermissionError("fixture definitive host refusal")

        self.assertEqual(self.run_reset(request, lambda: request, denied), "RESET_DENIED")
        self.assertEqual(self.run_reset(request, lambda: request, denied), "RESET_DENIED")
        self.assertEqual(self.run_reset(request, lambda: request, denied, recover=True),
                         "RESET_NO_PENDING")
        self.assertEqual(self.run_reset(request, lambda: request, denied, stopped=lambda: True),
                         "STOPPED")
        reopened = """
from pathlib import Path
import sys

sys.path.insert(0, sys.argv[1])
from test_codex_banked_reset_741c9e25 import ResetContractTests

case = ResetContractTests()
case.store = Path(sys.argv[2])
request = case.request()

def unexpected(**values):
    raise AssertionError("a reopened process called the inert adapter again")

assert case.run_reset(request, lambda: request, unexpected) == "RESET_DENIED"
assert case.run_reset(request, lambda: request, unexpected, recover=True) == "RESET_NO_PENDING"
"""
        child = subprocess.run(
            [sys.executable, "-I", "-S", "-B", "-c", reopened,
             str(Path(__file__).resolve().parent), str(self.store)],
            capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(child.returncode, 0, child.stderr)
        self.assertEqual(len(calls), 1)
        with closing(sqlite3.connect(self.store)) as conn:
            row = conn.execute("""SELECT account, credit, request_key, phase, applied_at
                FROM main.booster_codex_reset_receipts JOIN main.booster_codex_reset_denials
                USING (request_key)""").fetchone()
        self.assertEqual(row, ("fixture-account", CREDIT, calls[0]["idempotencyKey"],
                               "closed", None))

    def test_temporary_tables_cannot_shadow_the_durable_denial(self):
        request = self.request()
        calls = []

        def denied(**values):
            calls.append(values)
            return "denied"

        with closing(sqlite3.connect(self.store, isolation_level=None)) as conn:
            banked._create_table(conn)
            for table in ("booster_codex_reset_receipts", "booster_codex_reset_denials"):
                conn.execute(f"CREATE TEMP TABLE {table} AS SELECT * FROM main.{table} WHERE 0")

            def execute(*, recover=False):
                return banked.execute(conn, request["expected"], EXECUTOR, read=lambda: request,
                                      consume=denied, stopped=lambda: False, recover=recover,
                                      clock=lambda: NOW)

            self.assertEqual(execute(), "RESET_DENIED")
            self.assertEqual(execute(), "RESET_DENIED")
            self.assertEqual(execute(recover=True), "RESET_NO_PENDING")
            self.assertEqual(conn.execute("SELECT * FROM temp.booster_codex_reset_receipts").fetchall(), [])
            self.assertEqual(conn.execute("SELECT * FROM temp.booster_codex_reset_denials").fetchall(), [])
            self.assertEqual(conn.execute("SELECT request_key FROM main.booster_codex_reset_denials").fetchall(),
                             [(calls[0]["idempotencyKey"],)])
        self.assertEqual(len(calls), 1)
        self.assertEqual(self.receipt(), (CREDIT, calls[0]["idempotencyKey"], "closed"))
        self.assertEqual(self.run_reset(request, lambda: request, denied, recover=True), "RESET_NO_PENDING")
        self.assertEqual(len(calls), 1)

    def test_failed_denial_write_rolls_back_receipt_closure(self):
        request = self.request()
        with closing(sqlite3.connect(self.store, isolation_level=None)) as conn:
            banked._create_table(conn)
            conn.execute("""CREATE TRIGGER main.fixture_reject_denial
                BEFORE INSERT ON booster_codex_reset_denials
                BEGIN SELECT RAISE(ABORT, 'fixture denial write failed'); END""")
        with self.assertRaisesRegex(sqlite3.IntegrityError, "fixture denial write failed"):
            self.run_reset(request, lambda: request, lambda **values: "denied")
        self.assertEqual(self.receipt()[2], "pending")
        with closing(sqlite3.connect(self.store)) as conn:
            self.assertEqual(conn.execute("SELECT * FROM main.booster_codex_reset_denials").fetchall(), [])

    def test_exact_original_denial_closes_uncertain_receipt_without_retry(self):
        request = self.request()
        calls = []

        def transport(**values):
            calls.append(values)
            raise TimeoutError("inert lost response")

        self.assertEqual(self.run_reset(request, lambda: request, transport), "RESET_PENDING")
        _, key, _ = self.receipt()
        request["observation"]["originalResetReceipt"] = {
            "creditId": CREDIT, "idempotencyKey": key, "outcome": "denied",
        }
        reads = []
        def read():
            reads.append(None)
            return request

        self.assertEqual(self.run_reset(request, read, transport, recover=True,
                                        stopped=lambda: len(reads) >= 2), "STOPPED")
        self.assertEqual(self.receipt(), (CREDIT, key, "pending"))
        self.assertEqual(self.run_reset(request, lambda: request, transport, recover=True),
                         "RESET_DENIED")
        self.assertEqual(self.run_reset(request, lambda: request, transport, recover=True),
                         "RESET_NO_PENDING")
        self.assertEqual(len(calls), 1)

    def test_boundaries_select_idle_or_banked_candidate_per_window(self):
        cases = (
            ("1999", 97, 91, False, "CHECKPOINT_REQUIRED"),
            ("1999", 96, 92, False, "QUOTA_CLEAR"),
            ("1999.99", 96.99, 91.99, False, "QUOTA_CLEAR"),
            ("2000", 98, 96, False, "QUOTA_CLEAR"),
            ("2000", 98, 96, True, "QUOTA_CLEAR"),
            ("1999", 98, 91, True, "RESET_CANDIDATE"),
            ("1999", 96, 96, True, "RESET_CANDIDATE"),
            ("1999", 97.99, 95.99, True, "QUOTA_CLEAR"),
            ("1999", 97, 92, True, "QUOTA_CLEAR"),
        )
        for credit, weekly, five_hour, bank, expected in cases:
            with self.subTest(credit=credit, weekly=weekly, five_hour=five_hour, bank=bank):
                request = self.request(weekly=Decimal(str(weekly)), five_hour=Decimal(str(five_hour)), credit=credit)
                if not bank:
                    request["observation"]["result"]["rateLimitResetCredits"] = {"availableCount": 0, "credits": None}
                self.assertEqual(quota.decide(request, now=NOW), expected)

    def test_coverage_permission_unknown_and_project_store_alias(self):
        def forbidden(**kwargs):
            self.fail("ineligible request reached the consumption transport")

        for field, value, expected in (
            ("assistantAllowed", False, "RESET_PERMISSION_REQUIRED"),
            ("assistantAllowed", None, "QUOTA_UNKNOWN"),
            ("customerApproved", False, "RESET_PERMISSION_REQUIRED"),
            ("approvedCreditId", "another-credit", "RESET_PERMISSION_REQUIRED"),
            ("coverageByCreditId", {}, "QUOTA_UNKNOWN"),
            ("accountWideExecutor", None, "RESET_AUTOMATION_DISABLED"),
            ("coverageByCreditId", {CREDIT: [WEEK]}, "RESET_CANDIDATE"),
            ("coverageByCreditId", {CREDIT: [HOURS]}, "CHECKPOINT_REQUIRED"),
        ):
            with self.subTest(field=field, expected=expected):
                request = self.request()
                request["observation"]["resetAuthority"][field] = value
                self.assertEqual(quota.decide(request, now=NOW), expected)
        request = self.request()
        another = self.root / "project.sqlite3"
        with closing(sqlite3.connect(another)):
            pass
        self.assertEqual(self.run_reset(request, lambda: request, forbidden, store=another), "RESET_AUTOMATION_DISABLED")
        self.assertEqual(self.run_reset(request, lambda: request, forbidden, stopped=lambda: True), "STOPPED")
        worker = self.request(task="signal-only-worker")
        self.assertEqual(quota.decide(worker, now=NOW), "RESET_CANDIDATE")
        self.assertEqual(self.run_reset(worker, lambda: worker, forbidden), "RESET_AUTOMATION_DISABLED")
        request["observation"]["result"]["rateLimitResetCredits"]["availableCount"] = 0
        self.assertEqual(quota.decide(request, now=NOW), "QUOTA_UNKNOWN")

    def test_reread_of_permission_and_window_holds_the_saved_receipt(self):
        for change in ("permission", "window"):
            with self.subTest(change=change):
                request = self.request()
                request["expected"]["accountId"] += change
                request["observation"]["scope"]["accountId"] += change
                request["observation"]["result"]["accountId"] += change
                fresh = deepcopy(request)
                if change == "permission":
                    fresh["observation"]["resetAuthority"]["assistantAllowed"] = False
                else:
                    fresh["observation"]["result"]["rateLimitsByLimitId"]["codex"]["primary"]["resetsAt"] += 1
                reads = iter((request, fresh))
                self.assertEqual(self.run_reset(request, lambda: next(reads),
                                                lambda **_: self.fail("original scope changed")), "RESET_PENDING")

    def test_two_simultaneous_signals_and_full_credit_have_one_effect(self):
        gate = Barrier(2)
        calls = []

        def signal(_trigger):
            request = self.request()
            initial = True

            def read():
                nonlocal initial
                if initial:
                    initial = False
                    gate.wait(5)
                return request

            def consume(**arguments):
                credit, key, phase = self.receipt()
                self.assertEqual((credit, key, phase), (CREDIT, arguments["idempotencyKey"], "pending"))
                self.assertEqual(arguments["creditId"], CREDIT)
                calls.append(arguments)
                self.renew(request)
                return "reset"

            return self.run_reset(request, read, consume)

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = tuple(pool.map(signal, ("weekly-signal", "five-hour-signal")))
        self.assertIn("RESET_CONFIRMED", results)
        self.assertTrue(set(results) <= {"RESET_CONFIRMED", "RESET_PENDING", "RESET_SCOPE_ALREADY_OBSERVED"}, results)
        self.assertEqual(len(calls), 1)
        self.assertEqual(self.receipt()[2], "closed")

    def test_timeout_and_restart_reuse_the_exact_key_and_effect(self):
        request = self.request()
        calls, effects = [], set()

        def consume(**arguments):
            calls.append(arguments)
            key = arguments["idempotencyKey"]
            if key not in effects:
                effects.add(key)
                raise TimeoutError("first response lost")
            self.renew(request)
            return "alreadyRedeemed"

        self.assertEqual(self.run_reset(request, lambda: request, consume), "RESET_PENDING")
        self.assertEqual(self.receipt()[2], "pending")
        self.assertEqual(self.run_reset(request, lambda: request, consume), "RESET_PENDING")
        self.assertEqual(self.run_reset(request, lambda: request, consume, recover=True), "RESET_CONFIRMED")
        self.assertEqual(calls, [calls[0], calls[0]])
        self.assertEqual(len(effects), 1)

    def test_late_signal_for_a_different_credit_cannot_reuse_older_observation(self):
        request = self.request()
        late = deepcopy(request)
        bank = late["observation"]["result"]["rateLimitResetCredits"]
        bank["credits"][0]["id"] = "another-free-credit"
        authority = late["observation"]["resetAuthority"]
        authority["coverageByCreditId"] = {"another-free-credit": [WEEK, HOURS]}
        authority["approvedCreditId"] = "another-free-credit"

        def consume(**arguments):
            self.renew(request)
            return "reset"

        self.assertEqual(self.run_reset(request, lambda: request, consume), "RESET_CONFIRMED")
        self.assertEqual(quota.decide(late, now=NOW), "RESET_CANDIDATE")
        result = self.run_reset(late, lambda: late, lambda **_: self.fail("stale send"))
        self.assertEqual(result, "RESET_SCOPE_ALREADY_OBSERVED")

    def test_crash_reconciles_an_original_receipt_without_another_rpc(self):
        request = self.request()

        def crash(**arguments):
            request["observation"]["originalResetReceipt"] = {**arguments, "outcome": "reset"}
            self.renew(request)
            raise SystemExit("fixture process exit")

        with self.assertRaises(SystemExit):
            self.run_reset(request, lambda: request, crash)
        self.assertEqual(self.receipt()[2], "pending")
        no_rpc = lambda **_: self.fail("duplicate RPC")
        self.assertEqual(self.run_reset(request, lambda: request, no_rpc, recover=True), "WAIT_FOR_RESET_REFRESH")
        request["observation"]["observedAt"] += 1
        self.assertEqual(self.run_reset(request, lambda: request, no_rpc, recover=True), "RESET_CONFIRMED")

    def test_acknowledged_operation_waits_for_observed_renewal(self):
        request = self.request()
        def consume(**_):
            self.renew(request, later=False)
            return "reset"

        self.assertEqual(self.run_reset(request, lambda: request, consume), "WAIT_FOR_RESET_REFRESH")
        self.assertEqual(self.receipt()[2], "applied")
        with closing(sqlite3.connect(self.store)) as conn:
            phase = banked.receipt_status(conn, request["expected"], EXECUTOR, read=lambda: request, clock=lambda: NOW)
            conn.execute("BEGIN")
            held = banked.receipt_status(conn, request["expected"], EXECUTOR, read=lambda: request, clock=lambda: NOW)
        self.assertEqual(phase, "pending")
        self.assertEqual(held, "unknown")
        request["observation"]["resetAuthority"]["accountReceipt"] = phase
        self.assertEqual(quota.decide(request, now=NOW), "RESET_PENDING")
        del request["observation"]["resetAuthority"]["accountReceipt"]
        self.assertEqual(quota.decide(request, now=NOW), "RESET_RECEIPT_UNVERIFIED")
        request["observation"]["observedAt"] += 1
        self.assertEqual(self.run_reset(request, lambda: request, lambda **_: self.fail("duplicate RPC"),
                                        recover=True), "RESET_CONFIRMED")

    def test_temporary_receipt_table_cannot_shadow_committed_main_receipt(self):
        request = self.request()
        observed = NOW
        calls = []

        def read():
            nonlocal observed
            observed = request["observation"]["observedAt"]
            return request

        with closing(sqlite3.connect(self.store, isolation_level=None)) as conn:
            banked._create_table(conn)
            conn.execute('''CREATE TEMP TABLE booster_codex_reset_receipts AS
                SELECT * FROM main.booster_codex_reset_receipts WHERE 0''')
            conn.execute("DROP TABLE main.booster_codex_reset_receipts")
            conn.execute('''CREATE UNIQUE INDEX temp.booster_codex_reset_one_pending
                ON booster_codex_reset_receipts(account) WHERE phase IN ('pending', 'applied')''')

            def consume(**arguments):
                with closing(sqlite3.connect(self.store)) as reader:
                    saved = reader.execute('''SELECT credit,request_key,phase
                        FROM main.booster_codex_reset_receipts''').fetchone()
                temporary = conn.execute("SELECT COUNT(*) FROM temp.booster_codex_reset_receipts").fetchone()[0]
                self.assertEqual((saved, temporary), ((CREDIT, arguments["idempotencyKey"], "pending"), 0))
                calls.append(arguments)
                self.renew(request, later=False)
                return "reset"

            def execute(consume, *, recover=False):
                return banked.execute(conn, request["expected"], EXECUTOR, read=read, consume=consume,
                                      stopped=lambda: False, recover=recover, clock=lambda: observed)

            self.assertEqual(execute(consume), "WAIT_FOR_RESET_REFRESH")
            self.assertEqual(len(calls), 1)
            self.assertEqual(self.receipt(), (CREDIT, calls[0]["idempotencyKey"], "applied"))
            self.assertEqual(banked.receipt_status(conn, request["expected"], EXECUTOR, read=read,
                                                   clock=lambda: observed), "pending")
            request["observation"]["observedAt"] += 1
            self.assertEqual(execute(lambda **_: self.fail("duplicate RPC"), recover=True), "RESET_CONFIRMED")
            self.assertEqual(self.receipt(), (CREDIT, calls[0]["idempotencyKey"], "closed"))
            self.assertEqual(conn.execute("SELECT * FROM temp.booster_codex_reset_receipts").fetchall(), [])
            self.assertEqual(conn.execute('''SELECT tbl_name FROM main.sqlite_schema
                WHERE type='index' AND name='booster_codex_reset_one_pending' ''').fetchone(),
                             ("booster_codex_reset_receipts",))

    def test_exact_approved_credit_and_sqlite_autocommit(self):
        request = self.request()
        another = "another-authorized-credit"
        bank = request["observation"]["result"]["rateLimitResetCredits"]
        bank["credits"].append({**bank["credits"][0], "id": another})
        bank["availableCount"] += 1
        authority = request["observation"]["resetAuthority"]
        authority["coverageByCreditId"][another] = [WEEK, HOURS]
        authority["approvedCreditId"] = another
        observed = NOW

        def read():
            nonlocal observed
            observed = request["observation"]["observedAt"]
            return request

        def consume(**arguments):
            self.assertEqual(arguments["creditId"], another)
            self.assertEqual(self.receipt(), (another, arguments["idempotencyKey"], "pending"))
            self.renew(request)
            return "reset"

        with closing(sqlite3.connect(self.store, isolation_level=None)) as conn:
            result = banked.execute(conn, request["expected"], EXECUTOR, read=read, consume=consume,
                                    stopped=lambda: False, clock=lambda: observed)
        self.assertEqual(result, "RESET_CONFIRMED")
