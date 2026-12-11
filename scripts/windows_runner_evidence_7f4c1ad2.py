"""Check pinned Windows runner evidence for an explicitly selected request."""

import argparse
from datetime import datetime
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import stat
import sys


LIMIT = 256 * 1024
REPARSE = 0x400
EMPTY_SHA256 = hashlib.sha256(b'').hexdigest()
OUTPUT_ERROR = 'could not write Windows runner evidence result\n'
REQUEST = ('host', 'thread', 'turn', 'action', 'request', 'command_sha256')
IDENTITY = ('pid', 'started_at', 'launch')


class InvalidEvidence(ValueError):
    """Carry a fixed diagnostic for one failed evidence check."""


class EvidenceParser(argparse.ArgumentParser):
    """Keep parser errors on the same path-free result wire."""

    def error(self, _message):
        raise InvalidEvidence('invalid arguments')

    def print_help(self, file=None):
        """Send argparse's normal help through the checked output path."""
        if file is None:
            file = sys.stdout if sys.stdout is not None else sys.stderr
        if __name__ != '__main__' or (file is not sys.__stdout__ and file is not sys.__stderr__):
            return super().print_help(file)
        if not write_text(file, self.format_help()):
            write_text(sys.stderr, OUTPUT_ERROR)
            self.exit(2)


class EvidenceInput(argparse.Action):
    """Require a single value for each explicitly selected input or digest."""

    def __call__(self, parser, namespace, values, option_string=None):
        if getattr(namespace, self.dest) is not None:
            parser.error('repeated evidence input')
        setattr(namespace, self.dest, values)


def require(condition, error):
    """Reject a failed check without including any supplied value."""
    if not condition:
        raise InvalidEvidence(error)


def fields(value, names, error):
    """Require precisely the declared keys at one level."""
    require(type(value) is dict and value.keys() == set(names), error)


def token(value):
    """Check a compact source identifier or a logical effect label."""
    return type(value) is str and re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._:-]{0,127}', value) is not None


def hex_value(value, width=64):
    """Check the canonical encoding of a digest or file identifier."""
    return type(value) is str and re.fullmatch(r'[0-9a-f]{%d}' % width, value) is not None


def utc(value):
    """Decode a UTC timestamp at up to microsecond precision."""
    require(type(value) is str and re.fullmatch(
        r'[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,6})?Z', value
    ), 'invalid observation time')
    try:
        return datetime.fromisoformat(value[:-1] + '+00:00')
    except ValueError:
        raise InvalidEvidence('invalid observation time') from None


def request(value):
    """Check the exact request coordinates and command digest."""
    fields(value, REQUEST, 'invalid request binding')
    require(all(token(value[key]) for key in REQUEST[:-1]) and hex_value(value['command_sha256']),
            'invalid request binding')


def observe(value):
    """Validate a file snapshot from the observer, with null denoting absence."""
    if value is None:
        return
    fields(value, ('volume', 'file_id', 'size', 'mtime_ns', 'sha256'), 'invalid file observation')
    # Windows FILETIME starts in 1601, before the Unix epoch used by stat.
    earliest_mtime_ns = -11_644_473_600_000_000_000
    require(hex_value(value['volume'], 16) and int(value['volume'], 16) != 0
            and hex_value(value['file_id'], 32) and int(value['file_id'], 16) != 0
            and type(value['mtime_ns']) is int
            and earliest_mtime_ns <= value['mtime_ns'] < 2**64
            and byte_pin(value), 'invalid file observation')


def byte_pin(value):
    """Check a byte count and its digest, including the empty-body invariant."""
    size, digest = value['size'], value['sha256']
    return (type(size) is int and 0 <= size < 2**64 and hex_value(digest)
            and (size != 0 or digest == EMPTY_SHA256))


def effect(before, after):
    """Classify the difference between the two observed file snapshots."""
    if before == after:
        return 'unchanged'
    if before is None:
        return 'created'
    if after is None:
        return 'removed'
    if (before['volume'], before['file_id']) != (after['volume'], after['file_id']):
        return 'replaced'
    return 'modified'


def same_child(observed, expected):
    """Match the child identity across equivalent UTC precision spellings."""
    if (type(observed['pid']) is not int or observed['pid'] != expected['pid']
            or observed['launch'] != expected['launch']):
        return False
    if observed['started_at'] == expected['started_at']:
        return True
    try:
        return utc(observed['started_at']) == utc(expected['started_at'])
    except InvalidEvidence:
        return False


def check_effects(value, labels, lifecycle, start, end):
    """Bind the observed file boundaries to the selected child and scope."""
    fields(value, ('record', 'child', 'covered', 'before_at', 'after_at', 'files'),
           'invalid file effect coverage')
    fields(value['child'], IDENTITY, 'invalid file effect coverage')
    require(token(value['record']) and same_child(value['child'], lifecycle)
            and value['covered'] is True
            and type(value['files']) is dict and value['files'].keys() == set(labels),
            'invalid file effect coverage')
    require(utc(value['before_at']) <= start <= end <= utc(value['after_at']),
            'invalid file effect chronology')
    counts, references = {}, {value['record']}
    for label in labels:
        row = value['files'][label]
        fields(row, ('before', 'after', 'effect', 'record'), 'invalid file observation')
        observe(row['before'])
        observe(row['after'])
        kind = effect(row['before'], row['after'])
        require(row['effect'] == kind, 'file effect conflicts with snapshots')
        if kind == 'unchanged':
            require(row['record'] is None, 'unexpected file change reference')
        else:
            require(token(row['record']) and row['record'] not in references, 'invalid file change reference')
            references.add(row['record'])
        counts[kind] = counts.get(kind, 0) + 1
    return counts, references


def validate_scope(scope):
    """Validate the independently pinned request and its file labels."""
    fields(scope, ('version', 'request', 'files'), 'invalid expected scope')
    require(type(scope['version']) is int and scope['version'] == 1, 'invalid expected scope')
    request(scope['request'])
    labels = scope['files']
    require(type(labels) is list and len(labels) <= 256 and all(map(token, labels)), 'invalid expected files')
    require(len({label.casefold() for label in labels}) == len(labels), 'invalid expected files')
    return scope['request'], labels


def verify(scope, receipt):
    """Verify source claims against the expected request without authenticating their issuer."""
    expected_request, labels = validate_scope(scope)
    return verify_receipt(expected_request, labels, receipt)


def verify_receipt(expected_request, labels, receipt):
    """Check receipt claims against an already validated request and file scope."""
    fields(receipt, ('version', 'platform', 'request', 'disposition', 'lifecycle', 'effects'), 'invalid receipt')
    require(type(receipt['version']) is int and receipt['version'] == 1 and receipt['platform'] == 'windows',
            'invalid receipt version or platform')
    request(receipt['request'])
    require(receipt['request'] == expected_request, 'receipt does not match expected request')
    lifecycle = receipt['lifecycle']
    disposition = receipt['disposition']
    if disposition == 'unknown':
        require(lifecycle is None and receipt['effects'] is None, 'invalid unknown disposition')
        return {'status': 'AMBIGUOUS', 'evidence_authenticated': False}
    if disposition == 'not_launched':
        fields(lifecycle, ('record', 'recorded_at', 'source_state'), 'invalid no-launch record')
        require(token(lifecycle['record']) and lifecycle['source_state'] == 'request_rejected_before_launch'
                and receipt['effects'] is None, 'invalid no-launch record')
        utc(lifecycle['recorded_at'])
        return {'status': 'VERIFIED_NO_LAUNCH', 'evidence_authenticated': False}

    require(disposition == 'exited', 'invalid process disposition')
    fields(lifecycle, ('start', 'exit'), 'invalid child lifecycle')
    start, end = lifecycle['start'], lifecycle['exit']
    fields(start, ('record', *IDENTITY), 'invalid child start')
    fields(end, ('record', 'child', 'exited_at', 'exit_code', 'stdout', 'stderr'), 'invalid child exit')
    child = {key: start[key] for key in IDENTITY}
    fields(end['child'], IDENTITY, 'invalid child exit')
    require(token(start['record']) and token(end['record']) and start['record'] != end['record']
            and type(child['pid']) is int and 0 < child['pid'] <= 0xffffffff
            and token(child['launch']) and same_child(end['child'], child),
            'child identity mismatch')
    require(type(end['exit_code']) is int and 0 <= end['exit_code'] <= 0xffffffff,
            'invalid Windows child exit code')
    for name in ('stdout', 'stderr'):
        stream = end[name]
        fields(stream, ('size', 'sha256'), 'invalid terminal stream observation')
        require(byte_pin(stream), 'invalid terminal stream observation')
    started_at, exited_at = utc(child['started_at']), utc(end['exited_at'])
    require(started_at <= exited_at, 'invalid child chronology')
    counts, references = check_effects(receipt['effects'], labels, child, started_at, exited_at)
    require(references.isdisjoint({start['record'], end['record']}), 'reused observation reference')
    return {'status': 'VERIFIED_EXIT', 'evidence_authenticated': False,
            'exit_code': end['exit_code'], 'file_effects': counts, 'files_observed': len(labels)}


def unique_object(pairs):
    """Reject duplicate JSON keys at every depth."""
    value = {}
    for key, item in pairs:
        require(key not in value, 'duplicate JSON field')
        value[key] = item
    return value


def reject_constant(_value):
    """Reject bare non-finite JSON tokens."""
    raise InvalidEvidence('invalid JSON numeric value')


def file_pin(info):
    """Compare the identity and read-relevant metadata of an ordinary file."""
    require(stat.S_ISREG(info.st_mode) and not getattr(info, 'st_file_attributes', 0) & REPARSE
            and info.st_nlink == 1 and info.st_ino > 0, 'input must be an ordinary file')
    require(info.st_size <= LIMIT, 'input exceeds size limit')
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def load_pinned(path, digest):
    """Read one bounded, stable input and verify raw bytes before decoding JSON."""
    require(hex_value(digest), 'invalid input digest')
    before = file_pin(path.lstat())
    with path.open('rb') as stream:
        opened = file_pin(os.fstat(stream.fileno()))
        # Windows path stat can expose creation time as ctime while fstat
        # exposes change time. Compare ctime only within the same interface.
        require(opened[:-1] == before[:-1], 'input changed while reading')
        raw = stream.read(before[2] + 1)
        require(file_pin(os.fstat(stream.fileno())) == opened, 'input changed while reading')
    require(len(raw) == before[2] and file_pin(path.lstat()) == before, 'input changed while reading')
    require(hmac.compare_digest(hashlib.sha256(raw).hexdigest(), digest), 'input digest mismatch')
    return json.loads(raw.decode('utf-8'), object_pairs_hook=unique_object, parse_constant=reject_constant)


def write_text(stream, text):
    """Deliver the entire text and retire only a failed process-owned stream."""
    if stream is None:
        return False
    try:
        if stream.write(text) != len(text):
            raise OSError('short report write')
        stream.flush()
        return True
    except (OSError, ValueError):
        if __name__ == '__main__' and (stream is sys.__stdout__ or stream is sys.__stderr__):
            try:
                stream.close()
            except (OSError, ValueError):
                pass
        return False


def evidence_path(value):
    """Resolve one nonempty CLI path, including older argparse's attached double dash."""
    # Older argparse represents an attached literal "--" as an empty list.
    if value == []:
        value = '--'
    require(bool(value), 'invalid arguments')
    return Path(value)


def main(argv=None):
    """Return a fixed, path-free machine result for two pinned inputs."""
    parser = EvidenceParser(prog='windows_runner_evidence_7f4c1ad2.py', description=__doc__, allow_abbrev=False)
    parser.add_argument('--scope', action=EvidenceInput, required=True)
    parser.add_argument('--scope-sha256', action=EvidenceInput, required=True)
    parser.add_argument('--receipt', action=EvidenceInput, required=True)
    parser.add_argument('--receipt-sha256', action=EvidenceInput, required=True)
    try:
        args = parser.parse_args(argv)
        scope, receipt = evidence_path(args.scope), evidence_path(args.receipt)
        expected_request, labels = validate_scope(load_pinned(scope, args.scope_sha256))
        result = verify_receipt(expected_request, labels, load_pinned(receipt, args.receipt_sha256))
    except InvalidEvidence as error:
        result = {'status': 'INVALID', 'error': str(error), 'evidence_authenticated': False}
    except OSError:
        result = {'status': 'INVALID', 'error': 'input could not be read', 'evidence_authenticated': False}
    except (ValueError, RecursionError):
        result = {'status': 'INVALID', 'error': 'invalid input JSON', 'evidence_authenticated': False}
    if not write_text(sys.stdout, json.dumps(result, sort_keys=True) + '\n'):
        write_text(sys.stderr, OUTPUT_ERROR)
        return 2
    return {'VERIFIED_EXIT': 0, 'VERIFIED_NO_LAUNCH': 0, 'AMBIGUOUS': 1, 'INVALID': 2}[result['status']]


if __name__ == '__main__':
    sys.exit(main())
