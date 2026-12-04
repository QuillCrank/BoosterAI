"""Compare explicitly selected project index entries with their source bytes."""

import argparse
import json
from pathlib import Path
import stat
import sys

# Isolated Python does not add the entry point's directory to sys.path.
sys.path.insert(0, str(Path(__file__).resolve().parent))
from project_tools import (
    PROJECT_INDEX_PATH, project_index_identity, project_index_read_file, project_index_state,
    repository_root, safe,
)


class FreshnessError(ValueError):
    """Identify an incomplete comparison with a fixed, path-free error code."""


def _matches_file_state(info, identity):
    """Compare the identity of an ordinary single-link file with an earlier read."""
    return (stat.S_ISREG(info.st_mode) and info.st_nlink == 1
            and not getattr(info, 'st_file_attributes', 0) & 0x400
            and project_index_identity(info) == identity)


def check_freshness(project, path, *additional_paths):
    """Compare the size and SHA-256 of authorized files against one index snapshot.

    Every selector must exactly match a distinct, readable project-relative path
    in the index. Reject all invalid selections before reading any source.
    Return the single-entry report for one path or reports in index path order
    for several paths. A failed read or observed change to the index or a
    selected source aborts the comparison.
    """
    requested = (path, *additional_paths)
    if any(not isinstance(selector, str) for selector in requested):
        raise FreshnessError('path_not_indexed')
    selected = set(requested)
    if len(selected) != len(requested):
        raise FreshnessError('duplicate_path')

    base = repository_root(project)
    state = project_index_state(base)
    if state is None:
        raise FreshnessError('index_missing')
    entries = [row for row in state[0]['entries'] if row['path'] in selected]
    if len(entries) != len(selected):
        raise FreshnessError('path_not_indexed')

    reports = []
    source_states = []
    for entry in entries:
        relative = entry['path']
        try:
            observed, _, identity = project_index_read_file(base, relative)
        except FileNotFoundError as error:
            raise FreshnessError('source_missing') from error
        source_states.append((relative, identity))
        indexed = {'size': entry['size'], 'sha256': entry['sha256']}
        reports.append({
            'status': 'CURRENT' if observed == indexed else 'STALE',
            'scope': 'selected_index_entry',
            'path': relative,
            'indexed': indexed,
            'observed': observed,
        })

    if project_index_state(base) != state:
        raise FreshnessError('index_changed')

    # A source may have changed while later sources or the index were read.
    for relative, identity in source_states:
        info = safe(base, relative).lstat()
        if not _matches_file_state(info, identity):
            raise FreshnessError('index_or_source_unavailable')

    # A source metadata check can overlap a later index replacement.
    try:
        index_info = safe(base, PROJECT_INDEX_PATH).lstat()
    except (FileNotFoundError, ValueError) as error:
        raise FreshnessError('index_changed') from error
    if not _matches_file_state(index_info, state[2]):
        raise FreshnessError('index_changed')

    if not additional_paths:
        return reports[0]
    return {
        'status': 'STALE' if any(report['status'] == 'STALE' for report in reports) else 'CURRENT',
        'scope': 'selected_index_entries',
        'entries': reports,
    }


def _write_stdout(text, *, end='\n', stderr_fallback=False):
    """Check standalone delivery while preserving an imported caller's print behavior."""
    if __name__ != '__main__':
        print(text, end=end)
        return True

    output, process_stream = sys.stdout, sys.__stdout__
    if output is None and stderr_fallback:
        output, process_stream = sys.stderr, sys.__stderr__
    message = text + end
    try:
        if output is None or output.write(message) != len(message):
            raise OSError('incomplete output write')
        output.flush()
    except (OSError, ValueError):
        if output is not None and output is process_stream:
            # Prevent another failing flush at interpreter shutdown.
            try:
                output.close()
            except (OSError, ValueError):
                pass
        diagnostic = sys.stderr
        if diagnostic is not None and diagnostic is not output:
            try:
                diagnostic.write(json.dumps({'status': 'ERROR', 'error': 'output_unavailable'}) + '\n')
            except OSError:
                pass
            except ValueError:
                if not getattr(diagnostic, 'closed', False):
                    raise
        return False
    return True


class _FreshnessArgumentParser(argparse.ArgumentParser):
    """Keep caller-provided argument values out of CLI errors."""

    def print_help(self, file=None):
        """Check delivery of ordinary standalone help to its default stream."""
        if __name__ != '__main__' or file is not None:
            return super().print_help(file)
        if not _write_stdout(self.format_help(), end='', stderr_fallback=True):
            self.exit(1)

    def error(self, _message):
        if __name__ == '__main__' and getattr(sys.stderr, 'closed', False):
            self.exit(2)
        super().error('invalid arguments. Use --help for usage.')


def main(argv=None):
    """Report the comparison with an optional exit gate for stale entries."""
    parser = _FreshnessArgumentParser(
        description=__doc__, allow_abbrev=False,
        epilog='Exit code 130 for an interrupted comparison.',
    )
    parser.add_argument('--root', action='append', required=True, help='authorized project root')
    parser.add_argument('--path', action='append', required=True,
                        help='exact indexed path authorized for reading (repeat to compare several)')
    parser.add_argument('--require-current', action='store_true',
                        help='exit 3 if any selected indexed file is stale')
    args = parser.parse_args(argv)
    if len(args.root) != 1 or not args.root[0].strip():
        parser.error('exactly one nonempty project root is required')
    try:
        result = check_freshness(args.root[0], *args.path)
    except KeyboardInterrupt:
        diagnostic = sys.stderr
        if diagnostic is not None and diagnostic is not sys.stdout and not getattr(diagnostic, 'closed', False):
            try:
                diagnostic.write(json.dumps({'status': 'ERROR', 'error': 'comparison_interrupted'}) + '\n')
            except (OSError, ValueError):
                pass
        return 130
    except FreshnessError as error:
        result = {'status': 'ERROR', 'error': str(error)}
    except PermissionError:
        result = {'status': 'ERROR', 'error': 'access_denied'}
    except (OSError, ValueError, RecursionError):
        result = {'status': 'ERROR', 'error': 'index_or_source_unavailable'}
    if not _write_stdout(json.dumps(result)):
        return 1
    if args.require_current and result['status'] == 'STALE':
        return 3
    return int(result['status'] == 'ERROR')


if __name__ == '__main__':
    sys.exit(main())
