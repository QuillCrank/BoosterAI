"""Preview narrow duplicate TODO candidates; never change project records."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
from project_tools import safe


LIMIT = 8 * 1024 * 1024
HEADING = re.compile(r"^ {0,3}(#{1,6})(?:[ \t]+(.*))?$")
SETEXT = re.compile(r"^ {0,3}(=+|-+)[ \t]*$")
LIST_ITEM = re.compile(r"^ {0,3}(?:[-+*]|([0-9]{1,9})[.)])[ \t]{1,4}(?=[^ \t])")
PARAGRAPH_TEXT = re.compile(r"^ {0,3}\S")
EMPTY_LIST_ITEM = re.compile(r"^ {0,3}([-+*]|[0-9]{1,9}[.)])[ \t]*$")
REFERENCE_DEFINITION = re.compile(r"^ {0,3}\[[^]\n]+\]:")
QUOTE = re.compile(r"^ {0,3}>")
THEMATIC_BREAK = re.compile(r"^ {0,3}([*_-])(?:[ \t]*\1){2,}[ \t]*$")
FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
ROW = re.compile(r"^- \[ \] [A-Za-z0-9][A-Za-z0-9 .,;:!?'/+()_-]{0,159}$")
PROTECTED = re.compile(
    r"\b(?:(?a:[a-z]{1,2}[0-9]{2})|STOP|approval|authori[sz]\w*|acceptance|audit|blocked|"
    r"blocker|checkpoint|decision|deni\w*|evidence|histor\w*|hold|owner\w*|"
    r"permission|proof|receipt|reconcil\w*|record\w*|refusal|security|validat\w*|verif\w*)\b",
    re.IGNORECASE,
)


def may_continue_container(line, list_indent):
    """Recognize paragraph text that can continue without a container marker."""
    quote = QUOTE.match(line)
    if quote:
        text = line[quote.end():].removeprefix(" ")
    elif list_indent:
        item = LIST_ITEM.match(line)
        if item:
            text = line[item.end():]
        elif line.startswith(" " * list_indent):
            text = line[list_indent:]
        else:
            return False
    else:
        return False
    return bool(PARAGRAPH_TEXT.match(text) and not (
        HEADING.fullmatch(text) or FENCE.fullmatch(text) or THEMATIC_BREAK.fullmatch(text)
        or EMPTY_LIST_ITEM.fullmatch(text) or REFERENCE_DEFINITION.match(text)
    ))


def candidate_lines(lines):
    """Return exact standalone repeats, or None for unsupported markup."""
    sections, groups, fence = [], {}, None
    list_indent = 0
    empty_item_blanks = None
    paragraph_start = None
    container_paragraph = False
    setext_end = -2
    for index, line in enumerate(lines):
        before = lines[index - 1] if index else ""
        marker = FENCE.fullmatch(line)
        if fence:
            if marker and marker[1][0] == fence[0] and len(marker[1]) >= len(fence) and not marker[2].strip():
                fence = None
            continue
        if empty_item_blanks is not None:
            if line.strip(" \t"):
                empty_item_blanks = None
            else:
                empty_item_blanks += 1
                if empty_item_blanks == 2:
                    # Two blank lines end an item that has not started its content.
                    list_indent = 0
                    empty_item_blanks = None
        dedented_list = 0
        if list_indent and line.strip() and not line.startswith(" " * list_indent):
            dedented_list, list_indent = list_indent, 0
        if marker:
            fence = marker[1]
            paragraph_start = None
            continue
        # Do not assume Markdown context inside raw HTML or multiline comments.
        if "<!--" in line or re.match(r"^ {0,3}<(?:/?[A-Za-z]|[!?])", line):
            return None
        heading = HEADING.fullmatch(line)
        underline = None
        if paragraph_start is not None and not container_paragraph and not list_indent:
            # An underline closes a paragraph before dashes can start a thematic break.
            underline = SETEXT.fullmatch(line)
        if heading or underline:
            # A heading inside a list item does not change the enclosing section.
            if list_indent:
                continue
            if heading:
                level = len(heading[1])
                protected = bool(PROTECTED.search(heading[2] or ""))
            else:
                level = 1 if underline[1][0] == "=" else 2
                protected = any(PROTECTED.search(lines[number])
                                for number in range(paragraph_start, index))
                setext_end = index
            sections = [section for section in sections if section[0] < level]
            sections.append((level, index, protected))
            paragraph_start = None
            continue
        if not list_indent:
            item = LIST_ITEM.match(line)
            # An ordered list can interrupt a paragraph only when it starts at 1.
            if QUOTE.match(line) or THEMATIC_BREAK.fullmatch(line):
                paragraph_start = None
            elif item and (paragraph_start is None or item[1] is None or int(item[1]) == 1):
                list_indent = len(line[:item.end()].expandtabs(4))
                paragraph_start = None
            elif paragraph_start is None and (empty_item := EMPTY_LIST_ITEM.fullmatch(line)):
                # An empty item cannot interrupt a paragraph.
                list_indent = empty_item.end(1) + 1
                empty_item_blanks = 0
            elif not line.strip(" \t"):
                paragraph_start = None
            elif paragraph_start is None and PARAGRAPH_TEXT.match(line) and not REFERENCE_DEFINITION.match(line):
                paragraph_start = index
                # Unmarked continuation of a quote or list cannot supply a top-level heading.
                container_paragraph = may_continue_container(before, dedented_list)
        if not sections or any(section[2] for section in sections):
            continue
        after = lines[index + 1] if index + 1 < len(lines) else ""
        if before.strip() and index - 1 != setext_end and not (ROW.fullmatch(before) or HEADING.fullmatch(before)):
            continue
        if after.strip() and not (ROW.fullmatch(after) or HEADING.fullmatch(after)):
            continue
        # A blank line before an indented note can still extend the list item.
        following = index + 1
        while following < len(lines) and not lines[following].strip():
            following += 1
        if following < len(lines) and lines[following].startswith((" ", "\t")):
            continue
        if ROW.fullmatch(line) and not PROTECTED.search(line) and "://" not in line:
            groups.setdefault((sections[-1][1], line), []).append(index + 1)
    return sorted(
        ({"reference_line": numbers[0], "repeated_lines": numbers[1:]}
         for numbers in groups.values() if len(numbers) > 1),
        key=lambda group: group["reference_line"],
    )


def preview(project):
    """Read a bounded regular root TODO and identify candidates by line, not text."""
    root = Path(project).absolute()
    for directory in (root, *root.parents):
        info = directory.lstat()
        if not stat.S_ISDIR(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
            raise ValueError("invalid project directory")
    path = safe(root.resolve(), "TODO.md")
    baseline = path.lstat()
    if (not stat.S_ISREG(baseline.st_mode) or baseline.st_nlink != 1
            or getattr(baseline, "st_file_attributes", 0) & 0x400 or baseline.st_size > LIMIT):
        raise ValueError("invalid TODO file")

    def signature(info):
        # Windows fstat and lstat can expose different meanings for st_ctime.
        return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns

    with path.open("rb") as source:
        if signature(os.fstat(source.fileno())) != signature(baseline):
            raise ValueError("TODO changed before preview")
        data = source.read(LIMIT + 1)
        if signature(os.fstat(source.fileno())) != signature(baseline):
            raise ValueError("TODO changed during preview")
    if len(data) != baseline.st_size or signature(path.lstat()) != signature(baseline):
        raise ValueError("TODO changed during preview")
    lines = data.decode("utf-8-sig").replace("\r\n", "\n").split("\n")
    candidates = candidate_lines(lines)
    return {"file": "TODO.md", "sha256": hashlib.sha256(data).hexdigest(),
            "writes": 0, "eligible_for_automatic_removal": False,
            "status": "UNSUPPORTED_MARKUP" if candidates is None else "REVIEW_ONLY",
            "candidates": candidates or []}


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--root", required=True, action="append")
    args = parser.parse_args()
    if len(args.root) != 1 or not args.root[0].strip():
        parser.error("supply one nonblank project root")
    try:
        result = preview(args.root[0])
    except (OSError, ValueError):
        parser.exit(2, "Unable to read a stable, supported UTF-8 TODO.md. No records changed.\n")
    print(json.dumps(result, sort_keys=True))


if __name__ == "__main__":
    main()
