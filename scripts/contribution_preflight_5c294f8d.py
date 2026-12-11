"""Offline contribution-input preflight; never grants authority or creates a PR."""

import argparse
import hashlib
from importlib.machinery import SourceFileLoader
import json
import os
from pathlib import Path, PureWindowsPath
import re
import stat
import sys


TARGET = 'https://github.com/QuillCrank/BoosterAI'
OWNER_ALIASES = ('quillcrank',)
BRANCH = 'main'
EVALUATION_ACTION = 'evaluation_pull_request'
MAX_REVIEW_BYTES = 65_536
_WINDOWS_DEVICE_NAMES = {"CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$"} | {
    prefix + digit for prefix in ("COM", "LPT") for digit in "123456789\u00b9\u00b2\u00b3"
}
REQUIRED = ('contributor', 'source_url', 'consent_reference', 'consent_scope',
            'license', 'rights_review', 'privacy_review', 'security_review',
            'test_evidence')
TEXT_FIELDS = ('consent_reference', 'consent_scope', 'license', 'rights_review',
               'privacy_review', 'security_review')
APPROVAL_REFERENCES = ('ownership_reference', 'consent_reference', 'rights_review',
                       'privacy_review', 'security_review')


class PrivateArgumentParser(argparse.ArgumentParser):
    """Suppress supplied argument values if command-line parsing fails.

    Emit a fixed diagnostic rather than reflecting a private reference or path.
    Parsing failure never attempts to examine a contribution or create a PR.
    """

    def _get_values(self, action, arg_strings):
        """Preserve an attached delimiter as a literal path value."""
        if (action.dest in ('root', 'review', 'admission', 'evaluation')
                and action.nargs is None and arg_strings == ['--']):
            # Python 3.12 argparse strips '--' from optional argument values.
            value = self._get_value(action, arg_strings[0])
            self._check_value(action, value)
            return value
        return super()._get_values(action, arg_strings)

    def error(self, message):
        """Exit with a generic error while deliberately ignoring parser details.

        This prevents unrecognized argument values from leaking to stderr; the
        standard help option remains available without touching contribution data.
        """
        diagnostic = 'invalid arguments; no contribution was evaluated\n'
        # A file launch supplies its main loader without a module spec.
        loader = globals().get('__loader__')
        stderr = sys.stderr
        if (__name__ == '__main__' and isinstance(loader, SourceFileLoader)
                and loader.name == '__main__' and globals().get('__spec__', False) is None
                and stderr is not None and stderr is sys.__stderr__):
            if not _write_report_text(stderr, diagnostic):
                # Prevent a failed original stream from being flushed at shutdown.
                try:
                    stderr.close()
                except (OSError, ValueError):
                    pass
            self.exit(2)
        self.exit(2, diagnostic)


def project_root(requested):
    """Return this checkout's verified root without accepting another project.

    Compare the lexical path with the script's own checkout first, then reject
    link/reparse ancestors before resolution. A mismatched root is never read.
    """
    script = Path(__file__).absolute()
    expected = script.parent.parent
    proposed = Path(requested).absolute()
    if os.path.normcase(str(proposed)) != os.path.normcase(str(expected)):
        raise ValueError('unsupported_project_root')
    for ancestor in (proposed, *proposed.parents):
        info = ancestor.lstat()
        if stat.S_ISLNK(info.st_mode) or getattr(info, 'st_file_attributes', 0) & 0x400:
            raise ValueError('project_root_link_forbidden')
    if not proposed.is_dir():
        raise ValueError('project_root_unavailable')
    return proposed.resolve()


def ordinary_file(root, relative):
    """Resolve a project-relative existing file without following links or hardlinks.

    Reject traversal, drives, streams, reparse points and Windows device names at
    every component. Return None for an absent file; reject directories and
    malformed paths with ValueError.
    """
    if not isinstance(relative, str) or not relative or '\x00' in relative or ':' in relative:
        raise ValueError('invalid_path')
    raw = Path(relative)
    if raw.anchor or '..' in raw.parts or not raw.parts:
        raise ValueError('invalid_path')
    if isinstance(raw, PureWindowsPath) and any(
        part.partition('.')[0].rstrip(' ').upper() in _WINDOWS_DEVICE_NAMES
        for part in raw.parts
    ):
        raise ValueError('invalid_path')
    path = root
    for part in raw.parts:
        path = path / part
        try:
            info = path.lstat()
        except FileNotFoundError:
            return None
        if stat.S_ISLNK(info.st_mode) or getattr(info, 'st_file_attributes', 0) & 0x400:
            raise ValueError('link_forbidden')
        if stat.S_ISREG(info.st_mode) and info.st_nlink != 1:
            raise ValueError('hardlink_forbidden')
    if not stat.S_ISREG(info.st_mode) or not path.resolve().is_relative_to(root):
        raise ValueError('invalid_path')
    return path


def _read_review_bytes(path):
    """Read a complete review within the verified opening size plus one byte."""
    selected_size = path.stat().st_size
    if selected_size > MAX_REVIEW_BYTES:
        raise ValueError('review_unavailable_or_too_large')
    with path.open('rb', buffering=0) as stream:
        descriptor = stream.fileno()
        opened_size = os.fstat(descriptor).st_size
        if opened_size > MAX_REVIEW_BYTES:
            raise ValueError('review_unavailable_or_too_large')
        if opened_size != selected_size:
            raise ValueError('review changed while reading')
        read_limit = opened_size + 1
        raw = bytearray()
        while len(raw) < read_limit:
            chunk = stream.read(read_limit - len(raw))
            if not chunk:
                break
            raw.extend(chunk)
        if len(raw) > MAX_REVIEW_BYTES:
            raise ValueError('review_unavailable_or_too_large')
        closing_size = os.fstat(descriptor).st_size
        if closing_size > MAX_REVIEW_BYTES:
            raise ValueError('review_unavailable_or_too_large')
        if len(raw) != opened_size or closing_size != opened_size:
            raise ValueError('review changed while reading')
    return raw


def specific_source_url(value):
    """Check only the syntax and repository scope of a specific GitHub link.

    Issue, pull-request, immutable commit and immutable blob links are supported.
    Only ASCII URL syntax is accepted. The previous owner is accepted for
    historical references only. This does not contact GitHub or establish
    existence, ownership or permission.
    """
    if not isinstance(value, str):
        return False
    pattern = (r'https://github\.com/QuillCrank/BoosterAI/'
               r'(?:issues/[1-9][0-9]*|pull/[1-9][0-9]*|commit/[0-9a-f]{40}'
               r'|blob/[0-9a-f]{40}/[A-Za-z0-9._/-]+)')
    if re.fullmatch(pattern, value, flags=re.IGNORECASE | re.ASCII) is None:
        return False
    parts = value.split('/')[7:] if '/blob/' in value.lower() else []
    return not parts or all(part not in ('', '.', '..') for part in parts)


def nonempty_text(value):
    """Accept a bounded metadata reference without judging whether it is true.

    The value remains private input and is never echoed in the preflight result.
    Identity, authority, rights and the substance of a review require host checks.
    """
    return isinstance(value, str) and bool(value.strip()) and len(value) <= 1000


def _github_login(value):
    """Validate GitHub login syntax without asserting an identity."""
    return (isinstance(value, str) and len(value) <= 39
            and re.fullmatch(r'[A-Za-z0-9]+(?:-[A-Za-z0-9]+)*', value) is not None)


def evaluate(root, review):
    """List missing or invalid inputs while withholding all private input values.

    A complete set is only ready for manual authorization and substantive review.
    The helper never authenticates identities or evidence, contacts a service,
    creates an artifact, executes source code, or opens a pull request.
    """
    root = project_root(root)
    if not isinstance(review, dict):
        raise ValueError('review_must_be_object')
    missing = [key for key in REQUIRED if key not in review or review[key] is None or review[key] == '']
    invalid = []
    access_denied = []
    if 'contributor' not in missing:
        value = review['contributor']
        if not _github_login(value) or value.casefold() in OWNER_ALIASES:
            invalid.append('contributor')
    if 'source_url' not in missing and not specific_source_url(review['source_url']):
        invalid.append('source_url')
    for key in TEXT_FIELDS:
        if key not in missing and not nonempty_text(review[key]):
            invalid.append(key)
    if 'license' not in missing and review.get('license') != 'MIT' and 'license' not in invalid:
        invalid.append('license')
    if review.get('target_repository', TARGET) != TARGET:
        invalid.append('target_repository')
    if review.get('target_branch', BRANCH) != BRANCH:
        invalid.append('target_branch')
    if 'test_evidence' not in missing:
        try:
            if ordinary_file(root, review['test_evidence']) is None:
                missing.append('test_evidence')
        except PermissionError:
            access_denied.append('test_evidence')
        except (OSError, ValueError, TypeError):
            invalid.append('test_evidence')
    status = 'NOT_READY' if missing or invalid or access_denied else 'MANUAL_AUTHORIZATION_AND_REVIEW_REQUIRED'
    return {'status': status, 'missing': missing, 'invalid': invalid, 'access_denied': access_denied,
            'target_repository': TARGET, 'target_branch': BRANCH,
            'identity_verified': False, 'consent_verified': False, 'rights_verified': False,
            'privacy_verified': False, 'security_verified': False, 'test_evidence_authenticated': False,
            'network_accessed': False, 'source_executed': False, 'pr_status': 'NOT_RUN', 'pr_created': False}


def unique_review_object(pairs):
    """Reject ambiguous JSON objects rather than silently selecting a last value.

    Apply this to every object, including nested metadata. Duplicate consent,
    license or review fields are invalid even when their values match. Keep the
    diagnostic generic so no private key or value is reflected to the caller.
    This is input validation only, not authentication of the supplied approval.
    """
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('duplicate_review_field')
        result[key] = value
    return result


def reject_review_constant(_value):
    """Reject non-JSON numeric literals before evaluating any review metadata.

    The decoder calls this for bare NaN, Infinity and -Infinity anywhere in the
    input. Quoted strings and standard numeric syntax still use normal decoding.
    The exception carries only a fixed diagnostic.
    """
    raise ValueError('invalid_review_number')


def _decode_review(raw):
    """Decode a bounded local metadata document using the review JSON rules."""
    return json.loads(raw.decode('utf-8-sig'), object_pairs_hook=unique_review_object,
                      parse_constant=reject_review_constant)


def _admission_issues(root, review, raw_review, record):
    """Compare separately selected local records without authenticating their claims."""
    fields = {'format', 'review_sha256', 'source_revision', 'source_owner',
              'target_repository', 'target_branch', 'action', 'approved_references', 'test'}
    if (not isinstance(record, dict) or set(record) != fields
            or record['format'] != 'boosterai-contribution-admission-v1'):
        return ['admission_record']

    issues = []
    if record['review_sha256'] != hashlib.sha256(raw_review).hexdigest():
        issues.append('review_binding')
    kind, revision, *_ = review['source_url'].split('/')[5:]
    revision = revision.lower()
    if kind.lower() not in ('commit', 'blob') or record['source_revision'] != revision:
        issues.append('source_revision')
    source_owner = review.get('source_owner')
    if not _github_login(source_owner) or record['source_owner'] != source_owner:
        issues.append('source_owner')
    if (record['target_repository'], record['target_branch'], record['action'],
            review['consent_scope']) != (TARGET, BRANCH, EVALUATION_ACTION, EVALUATION_ACTION):
        issues.append('admission_scope')

    references = record['approved_references']
    if not isinstance(references, dict) or set(references) != set(APPROVAL_REFERENCES):
        issues.append('approved_references')
    else:
        for name in APPROVAL_REFERENCES:
            value = review.get(name)
            if not nonempty_text(value) or references[name] != value:
                issues.append(name)

    test = record['test']
    if (not isinstance(test, dict) or set(test) != {'revision', 'status', 'sha256'}
            or test['revision'] != revision or test['status'] != 'PASS'
            or not isinstance(test['sha256'], str)
            or re.fullmatch(r'[0-9a-f]{64}', test['sha256']) is None):
        issues.append('test_binding')
    if issues:
        return issues

    evidence = ordinary_file(root, review['test_evidence'])
    if evidence is None:
        return ['test_evidence_binding']
    raw_evidence = _read_review_bytes(evidence)
    if hashlib.sha256(raw_evidence).hexdigest() != test['sha256']:
        return ['test_evidence_binding']
    try:
        result = _decode_review(raw_evidence)
    except (ValueError, RecursionError):
        return ['test_evidence_result']
    if (not isinstance(result, dict)
            or set(result) != {'format', 'revision', 'status', 'exit_code', 'tests_run',
                               'observation_reference'}
            or result['format'] != 'boosterai-contribution-test-v1'
            or result['revision'] != revision or result['status'] != 'PASS'
            or type(result['exit_code']) is not int or result['exit_code'] != 0
            or type(result['tests_run']) is not int or result['tests_run'] < 1
            or not nonempty_text(result['observation_reference'])):
        return ['test_evidence_result']
    return []


def _evaluation_handoff(review, admission, raw_admission, raw_sharing):
    """Build a local handoff only for a sharing record bound to this admission."""
    sharing = _decode_review(raw_sharing)
    fields = {'format', 'decision', 'sharing_reference', 'source_owner', 'source_url',
              'source_revision', 'test_sha256', 'admission_sha256',
              'target_repository', 'target_branch', 'action'}
    if (not isinstance(sharing, dict) or set(sharing) != fields
            or sharing['format'] != 'boosterai-contribution-sharing-v1'):
        return None, ['sharing_record']

    admission_sha = hashlib.sha256(raw_admission).hexdigest()
    issues = []
    if sharing['decision'] != 'APPROVED' or not nonempty_text(sharing['sharing_reference']):
        issues.append('sharing_permission')
    if sharing['admission_sha256'] != admission_sha:
        issues.append('sharing_admission_binding')
    if (sharing['source_url'], sharing['source_revision']) != (
            review['source_url'], admission['source_revision']):
        issues.append('sharing_source_binding')
    if sharing['test_sha256'] != admission['test']['sha256']:
        issues.append('sharing_test_binding')
    if (sharing['source_owner'], sharing['target_repository'],
            sharing['target_branch'], sharing['action']) != (
                review['source_owner'], TARGET, BRANCH, EVALUATION_ACTION):
        issues.append('sharing_scope')
    if issues:
        return None, issues

    return {
        'format': 'boosterai-contribution-evaluation-handoff-v1',
        'admission_sha256': admission_sha,
        'sharing_record_sha256': hashlib.sha256(raw_sharing).hexdigest(),
        'target_repository': TARGET,
        'target_branch': BRANCH,
        'action': EVALUATION_ACTION,
    }, []


def _write_report_text(stream, text):
    """Write a complete report and flush it without closing the stream."""
    if stream is None:
        return False
    try:
        if stream.write(text) != len(text):
            return False
        stream.flush()
    except (OSError, ValueError):
        return False
    return True


def _report(result, status, *, indent=None):
    """Preserve the report status when the JSON is delivered in full."""
    if _write_report_text(sys.stdout, json.dumps(result, indent=indent) + '\n'):
        return status
    _write_report_text(sys.stderr, 'contribution preflight output unavailable\n')
    return 1


def main(argv=None):
    """Read optional local review metadata and emit only non-sensitive gate names.

    Inputless use is supported and reports missing prerequisites. Malformed input
    or unsafe paths fail closed. Each path selector may be supplied only once.
    """
    parser = PrivateArgumentParser(
        description=__doc__,
        epilog='Without --admission or --evaluation, missing prerequisites can return NOT_READY with exit code 0.',
    )
    parser.add_argument('--root', action='append',
                        help='this checkout root (defaults to the checkout containing this script)')
    parser.add_argument('--review', action='append',
                        help=('single project-relative UTF-8 JSON file containing an object, up to '
                              f'{MAX_REVIEW_BYTES:,} bytes including any UTF-8 BOM'))
    parser.add_argument('--admission', action='append',
                        help='separately reviewed local JSON record to compare with --review')
    parser.add_argument('--evaluation', action='append',
                        help='local sharing record for an evaluation handoff')
    arguments = sys.argv[1:] if argv is None else list(argv)
    # Let argparse reject attached short-help values in argument order.
    for index, argument in enumerate(arguments):
        if argument == '--':
            break
        if argument.startswith('-h') and argument[2:].strip('h'):
            arguments[index] = '--help='
    args = parser.parse_args(arguments)
    if any(len(values or ()) > 1 for values in (args.root, args.review, args.admission, args.evaluation)):
        parser.error('path selectors must be unique')
    if args.root and not args.root[0].strip():
        parser.error('root selector must be nonblank')
    if args.review and not args.review[0]:
        parser.error('review selector must not be empty')
    if args.admission and not args.review:
        parser.error('admission requires a review')
    if args.evaluation and not args.admission:
        parser.error('evaluation requires an admission and a review')
    if any(values and not values[0] for values in (args.admission, args.evaluation)):
        parser.error('admission and evaluation selectors must not be empty')
    try:
        requested = args.root[0] if args.root else str(Path(__file__).absolute().parent.parent)
        root = project_root(requested)
        review = {}
        raw_review = b''
        if args.review:
            path = ordinary_file(root, args.review[0])
            if path is None:
                raise ValueError('review_unavailable_or_too_large')
            raw_review = _read_review_bytes(path)
            review = _decode_review(raw_review)
        result = evaluate(root, review)
        if args.admission:
            result['admission_status'] = 'NOT_READY'
            result['publication_authorized'] = False
            if result['status'] == 'MANUAL_AUTHORIZATION_AND_REVIEW_REQUIRED':
                path = ordinary_file(root, args.admission[0])
                if path is None:
                    result['missing'].append('admission_record')
                    result['status'] = 'NOT_READY'
                else:
                    raw_admission = _read_review_bytes(path)
                    record = _decode_review(raw_admission)
                    issues = _admission_issues(root, review, raw_review, record)
                    if issues:
                        result['invalid'].extend(issues)
                        result['status'] = 'NOT_READY'
                    else:
                        result['admission_status'] = 'LOCAL_BINDINGS_MATCHED'
        if args.evaluation:
            result['evaluation_status'] = 'NOT_READY'
            result['sharing_permission_verified'] = False
            if result['admission_status'] == 'LOCAL_BINDINGS_MATCHED':
                sharing_path = ordinary_file(root, args.evaluation[0])
                if sharing_path is None:
                    result['missing'].append('sharing_record')
                else:
                    handoff, issues = _evaluation_handoff(
                        review, record, raw_admission, _read_review_bytes(sharing_path),
                    )
                    result['invalid'].extend(issues)
                    if handoff is not None:
                        result['evaluation_handoff'] = handoff
                        result['evaluation_status'] = 'LOCAL_HANDOFF_PREPARED'
            if result['evaluation_status'] != 'LOCAL_HANDOFF_PREPARED':
                result['status'] = 'NOT_READY'
    except PermissionError:
        return _report({'status': 'NOT_READY', 'error': 'access_denied',
                        'pr_status': 'NOT_RUN', 'pr_created': False}, 1)
    except (OSError, ValueError, TypeError, UnicodeError, json.JSONDecodeError, RecursionError):
        return _report({'status': 'NOT_READY', 'error': 'invalid_or_unavailable_input',
                        'pr_status': 'NOT_RUN', 'pr_created': False}, 1)
    failed = result['invalid'] or result['access_denied']
    if args.evaluation:
        failed = result['evaluation_status'] != 'LOCAL_HANDOFF_PREPARED'
    elif args.admission:
        failed = result['admission_status'] != 'LOCAL_BINDINGS_MATCHED'
    return _report(result, 1 if failed else 0, indent=2)


if __name__ == '__main__':
    sys.exit(main())
