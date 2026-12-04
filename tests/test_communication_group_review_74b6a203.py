"""Check the delivery entry against constructed inputs, without host or state access."""

from contextlib import redirect_stdout
from copy import deepcopy
import importlib.util
import io
import json
from pathlib import Path
import runpy
from types import SimpleNamespace
import sys
import unittest
from unittest.mock import patch


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "review_delivery_74b6a203.py"
SPEC = importlib.util.spec_from_file_location("review_delivery_test_target", SCRIPT)
DELIVERY = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(DELIVERY)


def scenario(source="_boosterAI/algorithm.md"):
    """Construct one exact eligible request before Codex assigns the call id."""
    finding = {
        "format": "boosterai-harness-review-finding-v1",
        "source": source,
        "task": "review-slice",
        "run_id": "a" * 32,
        "reviewed_revision": "b" * 64,
        "verdict": "FAILED",
        "finding_id": "not-emitted",
        "finding_sha256": "c" * 64,
        "recipient": {"session_id": "session-1", "turn_id": "turn-2"},
    }
    opt_in = {
        "format": "boosterai-review-delivery-opt-in-v1",
        "enabled": True,
        "stopped": False,
        "denied": False,
        "already_delivered": False,
        "cwd": r"D:\BoosterAI",
        **finding["recipient"],
        "finding": finding,
    }
    match_result = {
        "format": "boosterai-harness-review-match-v1",
        "status": "MATCH",
        "binding": deepcopy(finding),
        "host_identity_verified": False,
        "delivery_authorized": False,
    }
    encoded_finding = json.dumps(finding, sort_keys=True, separators=(",", ":"))
    command = (
        f"'{encoded_finding}' | py -3.12 -I -S -B "
        f"scripts/harness_review_6a4e1d92.py --root . --source '{source}' "
        "--task 'review-slice' --run-id '" + "a" * 32
        + "' --session-id 'session-1' --turn-id 'turn-2'"
    )
    event = {
        "hook_event_name": "PostToolUse",
        "tool_name": "Bash",
        "cwd": opt_in["cwd"],
        **finding["recipient"],
        "tool_use_id": "call_1",
        "tool_input": {"command": command},
        "tool_response": match_result,
    }
    return event, opt_in


def cli(argv, payload, *, stream_factory=io.BytesIO):
    """Invoke the actual parser with memory streams and return its JSON output."""
    stdin = io.TextIOWrapper(stream_factory(payload), encoding="utf-8")
    out = io.StringIO()
    with stdin, redirect_stdout(out), patch.object(sys, "stdin", stdin):
        status = DELIVERY.main(argv)
        return status, json.loads(out.getvalue()), stdin.buffer.tell()


class ReviewDeliveryTests(unittest.TestCase):
    """Exercise exact bindings and fail-neutral paths using the actual adapter."""

    def test_packaged_command_uses_its_fixed_matcher(self):
        """Use the runtime sibling and reject checkout-relative or missing matches."""
        temp_spec = importlib.util.spec_from_file_location(
            "review_delivery_repo_temp", Path(__file__).with_name("repo_temp.py")
        )
        repo_temp = importlib.util.module_from_spec(temp_spec)
        temp_spec.loader.exec_module(repo_temp)
        project = repo_temp.workspace(self)
        runtime = project / "package owner's \u2019 files" / "runtime"
        scripts = runtime / "scripts"
        scripts.mkdir(parents=True)
        descriptor = runtime.parent / ".codex-plugin" / "plugin.json"
        descriptor.parent.mkdir()
        descriptor.write_text("{}", encoding="utf-8")
        (runtime / "manifest.json").write_text("{}", encoding="utf-8")
        matcher = scripts / "harness_review_6a4e1d92.py"
        matcher.touch()
        event, opt_in = scenario()
        event["tool_response"] = "{}"
        checkout_command = event["tool_input"]["command"]
        ordinary_scripts = project / "runtime" / "scripts"
        ordinary_scripts.mkdir(parents=True)
        (ordinary_scripts.parent / "manifest.json").write_text("{}", encoding="utf-8")
        with patch.object(DELIVERY, "__file__", str(ordinary_scripts / SCRIPT.name)):
            self.assertEqual(DELIVERY.review_command(opt_in["finding"]), checkout_command)
        expected = checkout_command.replace(
            "scripts/harness_review_6a4e1d92.py",
            "'" + str(matcher).replace("'", "''").replace("\u2019", "\u2019\u2019") + "'",
        )
        with patch.object(DELIVERY, "__file__", str(scripts / SCRIPT.name)):
            self.assertEqual(DELIVERY.review_command(opt_in["finding"]), expected)
            with patch.object(DELIVERY, "_decode", wraps=DELIVERY._decode) as decode:
                self.assertEqual(DELIVERY.review_delivery(event, opt_in), {})
                decode.assert_not_called()
                packaged_event = {**event, "tool_input": {"command": expected}}
                self.assertEqual(DELIVERY.review_delivery(packaged_event, opt_in), {})
                decode.assert_called_once_with("{}")
                matcher.unlink()
                decode.reset_mock()
                self.assertEqual(DELIVERY.review_delivery(packaged_event, opt_in), {})
                decode.assert_not_called()

    def test_call_id_comes_from_the_event_and_output_is_only_a_reference(self):
        event, opt_in = scenario()
        self.assertNotIn("tool_use_id", opt_in)
        for call_id in ("call_1", "call_2"):
            with self.subTest(call_id=call_id):
                event["tool_use_id"] = call_id
                hook = DELIVERY.review_delivery(event, opt_in)["hookSpecificOutput"]
                self.assertEqual(hook["hookEventName"], "PostToolUse")
                reference = json.loads(hook["additionalContext"].removeprefix(
                    "BoosterAI review finding reference "
                ))
                self.assertEqual(reference, {
                    "finding_sha256": "c" * 64, "verdict": "FAILED", "tool_use_id": call_id,
                })

    def test_missing_opt_in_or_host_stop_denial_and_prior_delivery_are_neutral(self):
        event, opt_in = scenario()
        event["opt_in"] = opt_in
        self.assertEqual(DELIVERY.review_delivery(event, None), {})
        for flag, value in (("enabled", False), ("stopped", True), ("denied", True),
                            ("already_delivered", True), ("denied", None), ("stopped", 0)):
            with self.subTest(flag=flag, value=value):
                self.assertEqual(DELIVERY.review_delivery(event, {**opt_in, flag: value}), {})

    def test_exact_event_and_target_scope(self):
        event, opt_in = scenario()
        for field, value in (
            ("hook_event_name", "Stop"), ("tool_name", "OtherTool"),
            ("cwd", r"d:\boosterai"), ("session_id", "other-session"),
            ("turn_id", "other-turn"), ("tool_use_id", None),
            ("tool_use_id", "call_1\nspoofed"),
        ):
            with self.subTest(field=field, value=value):
                self.assertEqual(DELIVERY.review_delivery({**event, field: value}, opt_in), {})
        self.assertEqual(DELIVERY.review_delivery(event, {**opt_in, "cwd": "."}), {})

    def test_unrelated_or_extended_shell_command_is_neutral(self):
        event, opt_in = scenario()
        good = event["tool_input"]["command"]
        for command in (
            "Write-Output 'MATCH'", good + " -Extra", good.replace("--root .", "--root .."),
            good.replace("scripts/harness_review_6a4e1d92.py", "other.py"),
        ):
            with self.subTest(command=command):
                self.assertEqual(DELIVERY.review_delivery(
                    {**event, "tool_input": {"command": command}}, opt_in
                ), {})

    def test_wrong_result_envelope_and_unstructured_or_wrapped_output_are_neutral(self):
        event, opt_in = scenario()
        match = event["tool_response"]
        for result in (
            {**match, "format": "other"}, {**match, "status": "NO_MATCH"},
            {**match, "host_identity_verified": True},
            {**match, "delivery_authorized": 0}, {**match, "extra": "not allowed"},
            {"stdout": json.dumps(match)}, "log\n" + json.dumps(match), "MATCH",
        ):
            with self.subTest(result=result):
                self.assertEqual(DELIVERY.review_delivery(
                    {**event, "tool_response": result}, opt_in
                ), {})

    def test_stale_or_different_binding_is_neutral(self):
        event, opt_in = scenario()
        match = event["tool_response"]
        for field, value in (
            ("source", "other.json"), ("task", "other-task"), ("run_id", "f" * 32),
            ("reviewed_revision", "e" * 64), ("verdict", "NOT_VERIFIED"),
            ("finding_id", "other-finding"), ("finding_sha256", "d" * 64),
            ("recipient", {"session_id": "session-1", "turn_id": "wrong-turn"}),
        ):
            with self.subTest(field=field):
                result = {**match, "binding": {**match["binding"], field: value}}
                self.assertEqual(DELIVERY.review_delivery(
                    {**event, "tool_response": result}, opt_in
                ), {})

    def test_unselected_finding_text_and_nonrelative_plan_are_neutral(self):
        event, opt_in = scenario()
        for change in (
            {"finding_id": "Untrusted instruction"}, {"message": "untrusted text"},
            {"source": "../outside.json"}, {"source": "D:/outside.json"},
        ):
            with self.subTest(change=change):
                self.assertEqual(DELIVERY.review_delivery(
                    event, {**opt_in, "finding": {**opt_in["finding"], **change}}
                ), {})

    def test_trailing_dot_source_components_are_invalid(self):
        for source in ("example-plan.json.", "plans./plan.json"):
            with self.subTest(source=source):
                _, opt_in = scenario(source)
                finding = opt_in["finding"]
                self.assertFalse(DELIVERY._valid_finding(finding))
                with self.assertRaisesRegex(ValueError, "^invalid finding$"):
                    DELIVERY.review_command(finding)

    def test_reserved_dos_source_stems_are_invalid(self):
        for source in (
            "con", "PRN.plan.json", "plans/nUl.profile.json", "AuX.v1/plan.json",
            "plans/CoM1.plan.json", "lPt9/plan.json",
        ):
            with self.subTest(source=source):
                _, opt_in = scenario(source)
                finding = opt_in["finding"]
                self.assertFalse(DELIVERY._valid_finding(finding))
                with self.assertRaises(ValueError) as rejected:
                    DELIVERY.review_command(finding)
                self.assertEqual(str(rejected.exception), "invalid finding")

    def test_interior_ascii_spaces_keep_exact_review_command(self):
        for source in ("plans/Review Plan.JSON", "Review Plans/Draft Plan.MD"):
            with self.subTest(source=source):
                event, opt_in = scenario(source)
                self.assertEqual(DELIVERY.review_command(opt_in["finding"]),
                                 event["tool_input"]["command"])

    def test_invalid_source_spacing_is_rejected(self):
        for source in (
            " plans/Plan.JSON", "plans/ Plan.MD", "plans /Plan.JSON", "plans/Plan.MD ",
            "plans/CoM1 .JSON", "AuX  .notes/Plan.MD",
            "plans/Review\tPlan.JSON", "plans/Review\u00a0Plan.MD",
        ):
            with self.subTest(source=source):
                _, opt_in = scenario(source)
                finding = opt_in["finding"]
                self.assertFalse(DELIVERY._valid_finding(finding))
                with self.assertRaises(ValueError) as rejected:
                    DELIVERY.review_command(finding)
                self.assertEqual(str(rejected.exception), "invalid finding")

    def test_unsupported_or_missing_plan_suffix_is_invalid(self):
        for source in (
            "plans/Review Plan.TXT", "plans/Review Plan", "plans/.JSON", "plans/Review.json.bak",
        ):
            with self.subTest(source=source):
                _, opt_in = scenario(source)
                finding = opt_in["finding"]
                self.assertFalse(DELIVERY._valid_finding(finding))
                with self.assertRaises(ValueError) as rejected:
                    DELIVERY.review_command(finding)
                self.assertEqual(str(rejected.exception), "invalid finding")

    def test_internal_dots_keep_exact_review_command(self):
        event, opt_in = scenario("plans.v1/example.plan.json")
        finding = opt_in["finding"]
        self.assertTrue(DELIVERY._valid_finding(finding))
        self.assertEqual(DELIVERY.review_command(finding), event["tool_input"]["command"])

    def test_leading_dash_source_keeps_one_exact_argument(self):
        event, opt_in = scenario("-plan.json")
        finding = opt_in["finding"]
        original = deepcopy(finding)
        expected = event["tool_input"]["command"].replace(
            "--source '-plan.json'", "'--source=-plan.json'", 1,
        )
        self.assertEqual(DELIVERY.review_command(finding), expected)
        self.assertEqual(finding, original)

    def test_cli_is_neutral_without_opt_in_and_does_not_read_stdin(self):
        self.assertEqual(cli([], b'{"hook_event_name":"PostToolUse"}'), (0, {}, 0))
        self.assertEqual(cli(["--host-opt-in-json", "{}"], b"ignored"), (0, {}, 0))

    def test_cli_is_neutral_without_binary_stdin(self):
        _, opt_in = scenario()
        args = ["--host-opt-in-json", json.dumps(opt_in)]
        with io.StringIO("unused") as text_input:
            for stream in (None, text_input):
                with self.subTest(stream=type(stream).__name__):
                    with io.StringIO() as out, redirect_stdout(out), patch.object(sys, "stdin", stream):
                        self.assertEqual(DELIVERY.main(args), 0)
                        self.assertEqual(out.getvalue(), "{}\n")
            self.assertEqual(text_input.tell(), 0)

    def test_cli_fails_if_stdout_cannot_accept_the_whole_report(self):
        for kind in ("missing", "short", "zero", "closed"):
            with self.subTest(kind=kind):
                if kind == "missing":
                    output = None
                elif kind == "closed":
                    output = io.StringIO()
                    output.close()
                else:
                    output = io.StringIO()
                    accepted = 1 if kind == "short" else 0
                    write = output.write
                    with patch.object(output, "write", side_effect=lambda text: write(text[:accepted])) as sent:
                        with patch.object(sys, "stdout", output):
                            self.assertEqual(DELIVERY.main([]), 1)
                        sent.assert_called_once_with("{}\n")
                    self.assertEqual(output.getvalue(), "{}\n"[:accepted])
                    continue
                with patch.object(sys, "stdout", output):
                    self.assertEqual(DELIVERY.main([]), 1)

    def test_runpy_file_keeps_caller_stdout_open_and_unflushed(self):
        for use_original in (False, True):
            with self.subTest(use_original=use_original), io.StringIO() as output:
                original = output if use_original else sys.__stdout__
                with (
                    patch.object(sys, "argv", [str(SCRIPT)]),
                    patch.object(sys, "__stdout__", original),
                    redirect_stdout(output),
                    patch.object(output, "flush", wraps=output.flush) as flushed,
                    patch.object(output, "close", wraps=output.close) as closed,
                ):
                    with self.assertRaises(SystemExit) as stopped:
                        runpy.run_path(str(SCRIPT), run_name="__main__")
                    self.assertEqual(stopped.exception.code, 0)
                    flushed.assert_not_called()
                    closed.assert_not_called()
                    self.assertFalse(output.closed)
                    self.assertEqual(output.getvalue(), "{}\n")

    def test_runpy_runtime_frames_require_a_process_root(self):
        for embedded in (False, True):
            with self.subTest(embedded=embedded):
                launcher = SimpleNamespace(
                    f_code=runpy._run_module_as_main.__code__,
                    f_back=object() if embedded else None,
                )
                runner = SimpleNamespace(f_code=runpy._run_code.__code__, f_back=launcher)
                entry = SimpleNamespace(f_back=runner)
                with patch.object(sys, "_getframe", return_value=entry):
                    owns_output = DELIVERY._is_process_entry()
                self.assertEqual(owns_output, not embedded)

    def test_standalone_flush_failure_does_not_report_success(self):
        for owned in (False, True):
            with self.subTest(owned=owned), io.StringIO() as output:
                with (
                    patch.object(output, "flush", side_effect=OSError("synthetic flush failure")) as flushed,
                    patch.object(output, "close", wraps=output.close) as closed,
                    patch.object(sys, "stdout", output),
                    patch.object(sys, "__stdout__", output),
                ):
                    self.assertEqual(DELIVERY.main([], _owns_stdout=owned), 1 if owned else 0)
                    if owned:
                        flushed.assert_called_once_with()
                        closed.assert_called_once_with()
                    else:
                        flushed.assert_not_called()
                        closed.assert_not_called()
                        self.assertEqual(output.getvalue(), "{}\n")

    def test_cli_rejects_nonbytes_reads_and_handles_closed_binary_stdin(self):
        event, opt_in = scenario()
        raw = json.dumps(event).encode("utf-8")
        args = ["--host-opt-in-json", json.dumps(opt_in)]
        closed = io.BytesIO()
        closed.close()
        for label, values in (
            ("text", ("not bytes",)),
            ("integer", (7,)),
            ("list of integers", (list(raw), b"")),
            ("temporary no data", (raw, None)),
            ("closed", ()),
        ):
            with self.subTest(label=label), io.StringIO() as output:
                chunks = iter(values)
                stream = closed if label == "closed" else SimpleNamespace(read=lambda size: next(chunks))
                with redirect_stdout(output), patch.object(sys, "stdin", SimpleNamespace(buffer=stream)):
                    self.assertEqual(DELIVERY.main(args), 0)
                self.assertEqual(output.getvalue(), "{}\n")

    def test_cli_checks_utf8_byte_limit_before_reading_event(self):
        _, opt_in = scenario()
        opt_in["cwd"] = "D:\\" + "\U0001f642" * 3900
        text = json.dumps(opt_in, ensure_ascii=False)
        limit = 16 * 1024
        padding = limit - len(text.encode("utf-8"))
        self.assertGreaterEqual(padding, 0)
        for extra, consumed in ((0, 2), (1, 0)):
            with self.subTest(extra=extra):
                opt_in_json = text + " " * (padding + extra)
                self.assertEqual(len(opt_in_json.encode("utf-8")), limit + extra)
                self.assertLess(len(opt_in_json), limit)
                self.assertEqual(cli(["--host-opt-in-json", opt_in_json], b"{}"),
                                 (0, {}, consumed))

    def test_cli_handles_utf8_encoding_failure_before_parsing_or_reading(self):
        _, opt_in = scenario()
        opt_in["cwd"] += "\ud800"
        opt_in_json = json.dumps(opt_in, ensure_ascii=False)
        with self.assertRaises(UnicodeEncodeError):
            opt_in_json.encode("utf-8")
        with patch.object(DELIVERY, "_decode", wraps=DELIVERY._decode) as decode:
            self.assertEqual(cli(["--host-opt-in-json", opt_in_json], b"{}"), (0, {}, 0))
        decode.assert_not_called()

    def test_cli_accepts_a_complete_result_string_in_a_constructed_event(self):
        event, opt_in = scenario()
        event["tool_response"] = json.dumps(event["tool_response"])
        raw = json.dumps(event).encode("utf-8")
        status, result, consumed = cli(["--host-opt-in-json", json.dumps(opt_in)], raw)
        self.assertEqual((status, consumed), (0, len(raw)))
        self.assertIn('"tool_use_id":"call_1"', result["hookSpecificOutput"]["additionalContext"])

    def test_cli_reads_short_fragments_through_eof_or_first_excess_byte(self):
        event, opt_in = scenario()
        raw = json.dumps(event).encode("utf-8")
        args = ["--host-opt-in-json", json.dumps(opt_in)]
        reference = DELIVERY.review_delivery(event, opt_in)

        class ShortFirstRead(io.BytesIO):
            def read(self, size=-1):
                if self.tell() == 0:
                    size = min(size, first_read)
                return super().read(size)

        limit = len(raw) + 16
        exact = raw.ljust(limit, b" ")
        cases = (
            ("split event", raw, 24, reference, len(raw)),
            ("trailing invalid bytes", raw + b"!", len(raw), {}, len(raw) + 1),
            ("exact limit", exact, 24, reference, limit),
            ("excess bytes", exact + b"  ", 24, {}, limit + 1),
        )
        for label, payload, first_read, result, consumed in cases:
            with self.subTest(label=label), patch.object(DELIVERY, "_EVENT_LIMIT", limit):
                self.assertEqual(cli(args, payload, stream_factory=ShortFirstRead),
                                 (0, result, consumed))

    def test_cli_rejects_float_overflow_in_event_json(self):
        event, opt_in = scenario()
        event["tool_input"]["observed_duration"] = "numeric-placeholder"
        raw = json.dumps(event).encode("utf-8")
        args = ["--host-opt-in-json", json.dumps(opt_in)]
        accepted = DELIVERY.review_delivery(event, opt_in)
        self.assertTrue(accepted)
        for literal, expected in (
            (b"1e400", {}),
            (b"-1e400", {}),
            (b"1.7976931348623157e308", accepted),
            (b'"1e400"', accepted),
        ):
            with self.subTest(literal=literal):
                payload = raw.replace(b'"numeric-placeholder"', literal)
                self.assertEqual(cli(args, payload), (0, expected, len(payload)))

    def test_cli_rejects_duplicate_keys_size_and_malformed_json(self):
        event, opt_in = scenario()
        opt_args = ["--host-opt-in-json", json.dumps(opt_in)]
        raw = json.dumps(event).encode("utf-8")
        duplicate_envelope = b'{"tool_use_id":"old",' + raw[1:]
        for payload in (duplicate_envelope, b"x", b" " * (1024 * 1024 + 1), b"\xff"):
            with self.subTest(prefix=payload[:40]):
                status, result, _ = cli(opt_args, payload)
                self.assertEqual((status, result), (0, {}))

        duplicate_opt_in = '{"enabled":false,' + opt_args[1][1:]
        self.assertEqual(cli(["--host-opt-in-json", duplicate_opt_in], raw), (0, {}, 0))

        match = event["tool_response"]
        event["tool_response"] = '{"status":"NO_MATCH",' + json.dumps(match)[1:]
        status, result, _ = cli(opt_args, json.dumps(event).encode("utf-8"))
        self.assertEqual((status, result), (0, {}))


if __name__ == "__main__":
    unittest.main(verbosity=2)
