"""Find a literal directory name below caller-selected roots without following links."""

import argparse
import json
import os
from pathlib import Path
import stat
import sys


def _require_literal_name(name):
    """Reject invalid literal directory names before inspecting search scope."""
    if not isinstance(name, str) or not name or name in ('.', '..') or any(c in name for c in ('/', '\\', '\0')):
        raise ValueError('name must be a single nonempty directory name')


def find_named_directories(roots, name):
    """Find an exact folder name below the selected roots without modifying files.

    Comparison is case-insensitive. Return matching paths, up to 50 error details,
    the total error count and skipped-link count. Inaccessible entries or links
    make the result incomplete; symbolic links and junctions are not traversed.
    """
    _require_literal_name(name)
    roots = [] if roots is None else [root for root in roots]
    if not roots:
        raise ValueError('at least one search root is required')

    matches = {}
    errors = []
    error_count = 0
    skipped_links = 0

    def report(path, error):
        """Count an access error and retain a bounded diagnostic for the caller."""
        nonlocal error_count
        error_count += 1
        if len(errors) < 50:
            errors.append({'path': str(path), 'error': str(error)})

    for requested in roots:
        root = Path(os.path.abspath(os.fspath(requested)))
        try:
            # Reject links in the whole path, not just the final root component.
            for component in reversed((root, *root.parents)):
                info = component.lstat()
                if stat.S_ISLNK(info.st_mode) or getattr(info, 'st_file_attributes', 0) & 0x400:
                    raise ValueError('search root or an ancestor is a link or reparse point')
            if not stat.S_ISDIR(info.st_mode):
                raise NotADirectoryError(str(root))
        except (OSError, ValueError) as error:
            report(root, error)
            continue

        if root.name.casefold() == name.casefold():
            matches[os.path.normcase(str(root))] = str(root)
        pending = [str(root)]
        while pending:
            current = pending.pop()
            try:
                with os.scandir(current) as entries:
                    for entry in entries:
                        try:
                            info = entry.stat(follow_symlinks=False)
                            if stat.S_ISLNK(info.st_mode) or getattr(info, 'st_file_attributes', 0) & 0x400:
                                skipped_links += 1
                                continue
                            if not stat.S_ISDIR(info.st_mode):
                                continue
                            if entry.name.casefold() == name.casefold():
                                matches[os.path.normcase(entry.path)] = entry.path
                            pending.append(entry.path)
                        except OSError as error:
                            report(entry.path, error)
            except OSError as error:
                report(current, error)

    return {
        'matches': sorted(matches.values(), key=str.casefold),
        'errors': errors,
        'error_count': error_count,
        'skipped_links': skipped_links,
        'complete': error_count == 0 and skipped_links == 0,
    }


def windows_local_drives():
    """Return lettered local Windows drives without enumerating their contents.

    Removable, fixed, optical and RAM drives are eligible. Network drives and
    unrecognized types are excluded. Raise an error if Windows reports no drives.
    """
    if os.name != 'nt':
        raise ValueError('--all-local-drives requires Windows')
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel.GetLogicalDrives.argtypes = []
    kernel.GetLogicalDrives.restype = wintypes.DWORD
    kernel.GetDriveTypeW.argtypes = [wintypes.LPCWSTR]
    kernel.GetDriveTypeW.restype = wintypes.UINT
    mask = kernel.GetLogicalDrives()
    if not mask:
        raise ctypes.WinError(ctypes.get_last_error())
    drives = []
    for offset in range(26):
        if mask & (1 << offset):
            drive = f'{chr(ord("A") + offset)}:\\'
            if kernel.GetDriveTypeW(drive) in (2, 3, 5, 6):
                drives.append(drive)
    if not drives:
        raise ValueError('no mounted local drives were found')
    return drives


def _write_stdout(text):
    """Deliver one complete standalone response and flush it once."""
    stdout = sys.stdout
    if stdout is None or stdout.write(text) != len(text):
        raise OSError('incomplete stdout write')
    stdout.flush()


def _report_stdout_failure(message):
    """Report one fixed diagnostic and close only the program's original stream."""
    stdout = sys.stdout
    if stdout is not None and stdout is sys.__stdout__:
        try:
            stdout.close()
        except OSError:
            pass
    print(json.dumps({'error': message}), file=sys.stderr)


class _FinderArgumentParser(argparse.ArgumentParser):
    """Check stdout delivery for the standalone command's default help."""

    def print_help(self, file=None):
        """Preserve regular argparse help for callers and supplied files."""
        if __name__ != '__main__' or file is not None or sys.stdout is None:
            return super().print_help(file)
        try:
            _write_stdout(self.format_help())
        except OSError:
            _report_stdout_failure('unable to write search help')
            self.exit(2)


def _report_interruption():
    """Report that argument selection or search was interrupted."""
    print(json.dumps({'error': 'search interrupted; results are incomplete'}), file=sys.stderr)
    return 130


def main(argv=None):
    """Parse the requested scope, execute a read-only search and emit JSON results.

    Exit 0 for a complete match, 1 for a complete search without a match, 2 for
    invalid, incomplete or unwritable results, and 130 when interrupted.
    Roots must be explicit. Imported callers control stdout buffering.
    """
    try:
        parser = _FinderArgumentParser(
            description='Find a folder by its exact name without following links.',
            allow_abbrev=False,
            exit_on_error=False,
        )
        parser.add_argument('--name', required=True, help='exact folder name')
        scope = parser.add_mutually_exclusive_group(required=True)
        scope.add_argument('--root', action='append', metavar='PATH', help='authorized root; repeat for multiple roots')
        scope.add_argument('--all-local-drives', action='store_true', help='scan mounted local Windows drives')
        arguments = list(sys.argv[1:] if argv is None else argv)
        unexpected_message = 'unrecognized arguments. Use --help for usage.'
        # Redact an empty long option name before argparse can treat it as ambiguous.
        for index, argument in enumerate(arguments):
            if argument == '--':
                break
            if argument.startswith('--='):
                parser.error(unexpected_message)
            # Keep the published help aliases while requiring exact scope options.
            option, separator, _ = argument.partition('=')
            if option in ('--h', '--he', '--hel'):
                arguments[index] = '--help' + separator
            # Leave help precedence and option errors to argparse.
            if argument.startswith('-h') and argument[2:].strip('h'):
                arguments[index] = '--help='
        try:
            args, unexpected = parser.parse_known_args(arguments)
        except argparse.ArgumentError as error:
            message = ('invalid help option. Use -h or --help.'
                       if error.argument_name == '-h/--help' else str(error))
            parser.error(message)
        if unexpected:
            parser.error(unexpected_message)
    except KeyboardInterrupt:
        return _report_interruption()

    try:
        _require_literal_name(args.name)
        roots = windows_local_drives() if args.all_local_drives else args.root
        result = find_named_directories(roots, args.name)
        result = {'name': args.name, 'roots': roots, **result}
        output = json.dumps(result, indent=2, ensure_ascii=True)
        if __name__ == '__main__':
            try:
                _write_stdout(output + '\n')
            except OSError:
                _report_stdout_failure('unable to write search results')
                return 2
        else:
            print(output)
        if not result['complete']:
            return 2
        return 0 if result['matches'] else 1
    except (OSError, ValueError) as error:
        print(json.dumps({'error': str(error)}, ensure_ascii=True), file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return _report_interruption()


if __name__ == '__main__':
    sys.exit(main())
