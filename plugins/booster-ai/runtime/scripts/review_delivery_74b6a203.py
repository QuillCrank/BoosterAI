"""Bind a host-selected harness finding to one Codex PostToolUse event.

This unconfigured Windows adapter reads a documented event from stdin only
with an explicit --host-opt-in-json argument. The trusted host supplies that
JSON separately from the event. It selects the intended finding, cwd,
session_id, turn_id, and enabled/stopped/denied/already_delivered decisions.
Codex assigns tool_use_id to the triggering call. The adapter returns that
observed id with the finding reference for later host readback.

Only the exact PowerShell invocation produced by review_command is accepted.
The event response must carry the complete harness MATCH object, directly or
as one JSON string. Other host result shapes are neutral. Neither the event
nor a matching result provides opt-in, provenance, freshness on replay, or
authorization. The host must confirm those facts, consume opt-in once, and
observe the target thread, delivery and subsequent processing separately.
This adapter runs no commands and reads or writes no project state.
"""

from importlib.machinery import SourceFileLoader
import json
import math
from pathlib import Path, PureWindowsPath
import re
import runpy
import stat
import sys


_OPT_IN_FORMAT = "boosterai-review-delivery-opt-in-v1"
_FINDING_FORMAT = "boosterai-harness-review-finding-v1"
_MATCH_FORMAT = "boosterai-harness-review-match-v1"
_FINDING_FIELDS = {
    "format", "source", "task", "run_id", "reviewed_revision", "verdict",
    "finding_id", "finding_sha256", "recipient",
}
_OPT_IN_FIELDS = {
    "format", "enabled", "stopped", "denied", "already_delivered", "cwd",
    "session_id", "turn_id", "finding",
}
_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}")
_RUN = re.compile(r"[0-9a-f]{32}")
_SHA256 = re.compile(r"[0-9a-f]{64}")
_SOURCE = re.compile(r"[A-Za-z0-9_. -]+(?:/[A-Za-z0-9_. -]+)*")
_RESERVED_DOS_STEMS = {"CON", "PRN", "AUX", "NUL"} | {
    prefix + digit for prefix in ("COM", "LPT") for digit in "123456789"
}
_EVENT_LIMIT = 1024 * 1024
_OPT_IN_LIMIT = 16 * 1024
_MATCHER = "scripts/harness_review_6a4e1d92.py"


def canonical_json(value):
    """Serialize a JSON value deterministically for the command and response."""
    return json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":"),
                      allow_nan=False)


def _unique_object(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            raise ValueError("duplicate JSON key")
        value[key] = item
    return value


def _invalid_constant(_value):
    raise ValueError("non-finite JSON value")


def _finite_float(literal):
    """Decode a JSON number only when its float value remains finite."""
    value = float(literal)
    if not math.isfinite(value):
        _invalid_constant(literal)
    return value


def _decode(raw):
    return json.loads(raw, object_pairs_hook=_unique_object, parse_constant=_invalid_constant,
                      parse_float=_finite_float)


def _matches(pattern, value):
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def _valid_finding(finding):
    if not isinstance(finding, dict) or finding.keys() != _FINDING_FIELDS:
        return False
    source = finding["source"]
    recipient = finding["recipient"]
    return (
        finding["format"] == _FINDING_FORMAT
        and isinstance(source, str) and len(source) <= 512 and _matches(_SOURCE, source)
        and all(
            not part.startswith(" ")
            and not part.endswith((".", " "))
            and part.split(".", 1)[0].rstrip(" ").upper() not in _RESERVED_DOS_STEMS
            for part in source.split("/")
        )
        and PureWindowsPath(source).suffix.lower() in (".json", ".md")
        and all(_matches(_ID, finding[key]) for key in ("task", "finding_id"))
        and _matches(_RUN, finding["run_id"])
        and all(_matches(_SHA256, finding[key]) for key in ("reviewed_revision", "finding_sha256"))
        and finding["verdict"] in ("FAILED", "NOT_VERIFIED")
        and isinstance(recipient, dict) and recipient.keys() == {"session_id", "turn_id"}
        and all(_matches(_ID, value) for value in recipient.values())
    )


def _matcher_argument():
    """Select the fixed matcher from this entry's layout, never the consumer cwd."""
    scripts = Path(__file__).resolve().parent
    runtime = scripts.parent
    descriptor = runtime.parent / ".codex-plugin" / "plugin.json"
    if runtime.name != "runtime" or not descriptor.is_file():
        return _MATCHER
    matcher = runtime / _MATCHER
    if scripts != matcher.parent or not (runtime / "manifest.json").is_file():
        raise ValueError("packaged review matcher unavailable")
    info = matcher.lstat()
    if (not stat.S_ISREG(info.st_mode)
            or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
        raise ValueError("packaged review matcher unavailable")
    # PowerShell recognizes both ASCII and typographic single quotes.
    escaped = re.sub(r"['\u2018-\u201b]", lambda quote: quote[0] * 2, str(matcher))
    return "'" + escaped + "'"


def review_command(finding):
    """Return the one accepted PowerShell command text for a validated finding.

    Finding fields use the narrow ASCII grammar checked above. The matcher
    comes from this entry's layout. The host chooses the project cwd. This
    adapter never executes the command.
    """
    if not _valid_finding(finding):
        raise ValueError("invalid finding")
    recipient = finding["recipient"]
    source = finding["source"]
    source_selector = (
        f"'--source={source}'" if source.startswith("-") else f"--source '{source}'"
    )
    return (
        f"'{canonical_json(finding)}' | py -3.12 -I -S -B "
        f"{_matcher_argument()} --root . "
        f"{source_selector} --task '{finding['task']}' "
        f"--run-id '{finding['run_id']}' --session-id '{recipient['session_id']}' "
        f"--turn-id '{recipient['turn_id']}'"
    )


def _enabled(opt_in):
    if not isinstance(opt_in, dict) or opt_in.keys() != _OPT_IN_FIELDS:
        return False
    cwd = opt_in["cwd"]
    finding = opt_in["finding"]
    return (
        opt_in["format"] == _OPT_IN_FORMAT and opt_in["enabled"] is True
        and all(opt_in[key] is False for key in ("stopped", "denied", "already_delivered"))
        and isinstance(cwd, str) and 0 < len(cwd) <= 4096 and cwd.isprintable()
        and PureWindowsPath(cwd).is_absolute()
        and _valid_finding(finding)
        and all(opt_in[key] == finding["recipient"][key] for key in ("session_id", "turn_id"))
    )


def review_delivery(event, opt_in):
    """Return bounded PostToolUse context only for the explicitly selected result.

    The caller supplies trustworthy, current host opt-in. Matching two inputs
    checks their consistency. It does not authenticate a client-created event.
    """
    if not _enabled(opt_in) or not isinstance(event, dict):
        return {}
    tool_use_id = event.get("tool_use_id")
    if (event.get("hook_event_name") != "PostToolUse" or event.get("tool_name") != "Bash"
            or not _matches(_ID, tool_use_id)
            or any(event.get(key) != opt_in[key] for key in ("cwd", "session_id", "turn_id"))):
        return {}
    finding = opt_in["finding"]
    tool_input = event.get("tool_input")
    if not isinstance(tool_input, dict):
        return {}
    try:
        command = review_command(finding)
    except (OSError, ValueError):
        return {}
    if tool_input.get("command") != command:
        return {}
    reply = event.get("tool_response")
    if not isinstance(reply, (str, dict)):
        return {}
    try:
        result = _decode(reply) if isinstance(reply, str) else reply
    except (ValueError, TypeError, OverflowError, RecursionError):
        return {}
    if (not isinstance(result, dict)
            or result.keys() != {"format", "status", "binding",
                                 "host_identity_verified", "delivery_authorized"}
            or result["format"] != _MATCH_FORMAT or result["status"] != "MATCH"
            or result["host_identity_verified"] is not False
            or result["delivery_authorized"] is not False
            or result["binding"] != finding):
        return {}
    reference = {
        "finding_sha256": finding["finding_sha256"],
        "verdict": finding["verdict"],
        "tool_use_id": tool_use_id,
    }
    return {"hookSpecificOutput": {
        "hookEventName": "PostToolUse",
        "additionalContext": "BoosterAI review finding reference " + canonical_json(reference),
    }}


def _read_event_bytes(stream):
    """Read through EOF within the event limit, or return None for unavailable input."""
    raw = bytearray()
    while len(raw) <= _EVENT_LIMIT:
        chunk = stream.read(_EVENT_LIMIT + 1 - len(raw))
        if not isinstance(chunk, bytes):
            return None
        if not chunk:
            return raw
        raw.extend(chunk)
    return None


def _is_process_entry():
    """Identify CPython's outermost file, module, or directory entry."""
    caller = sys._getframe(1).f_back
    if caller is None:
        return ("__spec__" in globals() and __spec__ is None
                and isinstance(globals().get("__loader__"), SourceFileLoader))
    launcher = caller.f_back
    # The interpreter enters runpy directly for -m and directory launches.
    # Public runpy calls and Python wrappers have a different or outer caller.
    return (caller.f_code is runpy._run_code.__code__
            and launcher is not None
            and launcher.f_code is runpy._run_module_as_main.__code__
            and launcher.f_back is None)


def main(argv=None, *, _owns_stdout=False):
    """Read a bounded event and check a complete report on standalone output."""
    args = sys.argv[1:] if argv is None else argv
    result = {}
    try:
        if (len(args) == 2 and args[0] == "--host-opt-in-json"
                and len(args[1]) <= _OPT_IN_LIMIT
                and len(args[1].encode("utf-8")) <= _OPT_IN_LIMIT):
            opt_in = _decode(args[1])
            if _enabled(opt_in):
                event_stream = getattr(sys.stdin, "buffer", None)
                if event_stream is not None:
                    raw = _read_event_bytes(event_stream)
                    if raw is not None:
                        result = review_delivery(_decode(raw.decode("utf-8")), opt_in)
    except (OSError, ValueError, RecursionError):
        pass
    output = sys.stdout
    if output is None:
        return 1
    owns_stdout = _owns_stdout and output is sys.__stdout__
    report = canonical_json(result) + "\n"
    try:
        if output.write(report) != len(report):
            return 1
        if owns_stdout:
            output.flush()
    except (OSError, ValueError):
        if owns_stdout:
            try:
                output.close()
            except (OSError, ValueError):
                pass
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(_owns_stdout=_is_process_entry()))
