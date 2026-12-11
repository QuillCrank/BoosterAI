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
QUOTE_REFERENCE_LABEL = re.compile(r"^ {0,3}\[((?:\\.|[^\[\]\\]){1,999})\]:")
REFERENCE_ANGLE_DESTINATION = re.compile(r"<(?:\\.|[^<>\\])*>")
REFERENCE_BARE_DESTINATION = re.compile(r"[^\x00-\x20\x7f]+")
REFERENCE_PAREN_TOKEN = re.compile(r"\\.|[()]")
REFERENCE_TITLE_TOKEN = re.compile(r"""\\.|["'()]""")
REFERENCE_TITLE_CLOSER = {'"': '"', "'": "'", "(": ")"}
QUOTE = re.compile(r" {0,3}> ?")
THEMATIC_BREAK = re.compile(r"^ {0,3}([*_-])(?:[ \t]*\1){2,}[ \t]*$")
FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
ROW = re.compile(r"^- \[ \] [A-Za-z0-9][A-Za-z0-9 .,;:!?'/+()_-]{0,159}$")
PROTECTED = re.compile(
    r"\b(?:(?a:[a-z]{1,2}[0-9]{2})|STOP|approval|authori[sz]\w*|acceptance|audit|blocked|"
    r"blocker|checkpoint|decision|deni\w*|evidence|histor\w*|hold|owner\w*|"
    r"permission|proof|receipt|reconcil\w*|record\w*|refusal|security|validat\w*|verif\w*)\b",
    re.IGNORECASE,
)


def may_continue_list(line, list_indent):
    """Recognize list paragraph text that can continue without indentation."""
    if not list_indent:
        return False
    item = LIST_ITEM.match(line)
    if item:
        text = line[item.end():]
    elif line.startswith(" " * list_indent):
        text = line[list_indent:]
    else:
        return False
    return bool(PARAGRAPH_TEXT.match(text) and not (
        HEADING.fullmatch(text) or FENCE.fullmatch(text) or THEMATIC_BREAK.fullmatch(text)
        or EMPTY_LIST_ITEM.fullmatch(text) or REFERENCE_DEFINITION.match(text)
    ))


def quote_reference_title(text, closer):
    """Consume one title line, keeping the delimiter while it remains open."""
    for match in REFERENCE_TITLE_TOKEN.finditer(text):
        token = match[0]
        if token == closer:
            return "complete" if not text[match.end():].strip(" ") else None
        if closer == ")" and token == "(":
            return None
    return closer


def quote_reference_destination(text):
    """Read a destination and its optional title on the same physical line."""
    text = text.lstrip(" ")
    if not text:
        return "destination"
    if text.startswith("<"):
        destination = REFERENCE_ANGLE_DESTINATION.match(text)
    else:
        destination = REFERENCE_BARE_DESTINATION.match(text)
        depth = 0
        if destination:
            for match in REFERENCE_PAREN_TOKEN.finditer(destination[0]):
                token = match[0]
                if token == "(":
                    depth += 1
                elif token == ")":
                    depth -= 1
                    if depth < 0:
                        return None
            if depth:
                return None
    if destination is None:
        return None
    rest = text[destination.end():]
    if not rest.strip(" "):
        return "title"
    if not rest.startswith(" "):
        return None
    title = rest.lstrip(" ")
    closer = REFERENCE_TITLE_CLOSER.get(title[0])
    return quote_reference_title(title[1:], closer) if closer else None


def advance_quote_reference(text, phase):
    """Track only initial definitions before the quote has visible prose."""
    if phase == "destination":
        return quote_reference_destination(text)
    if phase in REFERENCE_TITLE_CLOSER.values():
        return quote_reference_title(text, phase)
    if phase == "title":
        title = text.lstrip(" ")
        closer = REFERENCE_TITLE_CLOSER.get(title[:1])
        if closer:
            return quote_reference_title(title[1:], closer)
    label = QUOTE_REFERENCE_LABEL.match(text)
    if label and label[1].strip(" "):
        return quote_reference_destination(text[label.end():])
    return None


def quoted_context(line, paragraph, fence):
    """Track whether a marked quote line leaves an open paragraph or code fence."""
    paragraph_depth, reference_phase = paragraph
    line = line.expandtabs(4)
    depth = offset = 0
    # Inside a quoted fence, extra markers at the same depth belong to code.
    while fence is None or depth < fence[0]:
        marker = QUOTE.match(line, offset)
        if marker is None:
            break
        depth += 1
        offset = marker.end()
    text = line[offset:]
    marker = FENCE.fullmatch(text)
    if fence is not None and depth == fence[0]:
        token = fence[1]
        if marker and marker[1][0] == token[0] and len(marker[1]) >= len(token) and not marker[2].strip():
            return (0, None), None
        return (0, None), fence
    if marker and (marker[1][0] == "~" or marker[1][0] not in marker[2]):
        return (0, None), (depth, marker[1])
    # An underline gets Setext precedence at the paragraph's own depth.
    # When all preceding text is a definition, the underline becomes prose.
    if depth == paragraph_depth and SETEXT.fullmatch(text):
        if reference_phase in ("title", "complete"):
            return (depth, None), None
        return (0, None), None
    if not text.strip(" ") or HEADING.fullmatch(text) or THEMATIC_BREAK.fullmatch(text):
        return (0, None), None
    if paragraph_depth is None:
        return (None, None), None
    continues = 0 < depth <= paragraph_depth
    phase = reference_phase if continues else "complete"
    reference = advance_quote_reference(text, phase) if phase else None
    if reference:
        return (paragraph_depth if continues else depth, reference), None
    item = LIST_ITEM.match(text)
    if ((item and (not continues or item[1] is None or int(item[1]) == 1))
            or (not continues and EMPTY_LIST_ITEM.fullmatch(text))
            or re.match(r"^ {0,3}<(?:/?[A-Za-z]|[!?])", text)):
        # Mixed list or HTML context needs more block state than this preview tracks.
        return (None, None), None
    if continues:
        return (paragraph_depth, None), None
    if PARAGRAPH_TEXT.match(text):
        return (depth, None), None
    return (0, None), None


def is_row_boundary(line):
    """Recognize the permitted neighboring lines of an unchecked row."""
    return (not line.strip() or ROW.fullmatch(line) is not None
            or HEADING.fullmatch(line) is not None
            or (line[0] in "*_-" and THEMATIC_BREAK.fullmatch(line) is not None))


def candidate_lines(lines):
    """Return exact standalone repeats, or None for unsupported markup."""
    sections, groups, fence = [], {}, None
    list_indent = 0
    empty_item_blanks = None
    paragraph_start = None
    container_paragraph = False
    setext_end = -2
    quote_paragraph = (0, None)
    quote_fence = None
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
            quote_paragraph, quote_fence = (0, None), None
            continue
        # Do not assume Markdown context inside raw HTML or multiline comments.
        if "<!--" in line or re.match(r"^ {0,3}<(?:/?[A-Za-z]|[!?])", line):
            return None
        if not list_indent and QUOTE.match(line):
            quote_paragraph, quote_fence = quoted_context(line, quote_paragraph, quote_fence)
            paragraph_start = None
            continue
        preceding_quote, reference_phase = quote_paragraph
        quote_paragraph, quote_fence = (0, None), None
        heading = HEADING.fullmatch(line)
        underline = None
        if paragraph_start is not None and not list_indent:
            # An underline closes a paragraph before dashes can start a thematic break.
            underline = SETEXT.fullmatch(line)
            if underline and container_paragraph is None:
                return None
            if container_paragraph:
                underline = None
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
            paragraph_open = paragraph_start is not None or preceding_quote != 0
            # An ordered list can interrupt a paragraph only when it starts at 1.
            if THEMATIC_BREAK.fullmatch(line):
                paragraph_start = None
            elif item and (not paragraph_open or item[1] is None or int(item[1]) == 1):
                list_indent = len(line[:item.end()].expandtabs(4))
                paragraph_start = None
            elif not paragraph_open and (empty_item := EMPTY_LIST_ITEM.fullmatch(line)):
                # An empty item cannot interrupt a paragraph.
                list_indent = empty_item.end(1) + 1
                empty_item_blanks = 0
            elif not line.strip(" \t"):
                paragraph_start = None
            elif paragraph_open or (PARAGRAPH_TEXT.match(line) and not REFERENCE_DEFINITION.match(line)):
                if paragraph_start is None:
                    paragraph_start = index
                    # An unmarked container continuation cannot open a top-level heading.
                    container_paragraph = (None if preceding_quote is None else
                                           bool(preceding_quote or may_continue_list(before, dedented_list)))
                if preceding_quote and reference_phase:
                    reference_phase = advance_quote_reference(line.expandtabs(4), reference_phase)
                quote_paragraph = preceding_quote, reference_phase
        if not sections or any(section[2] for section in sections):
            continue
        after = lines[index + 1] if index + 1 < len(lines) else ""
        if index - 1 != setext_end and not is_row_boundary(before):
            continue
        if not is_row_boundary(after):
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
    text = data.decode("utf-8-sig")
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    candidates = candidate_lines(lines)
    return {"file": "TODO.md", "sha256": hashlib.sha256(data).hexdigest(),
            "writes": 0, "eligible_for_automatic_removal": False,
            "status": "UNSUPPORTED_MARKUP" if candidates is None else "REVIEW_ONLY",
            "candidates": candidates or []}


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--root", required=True, action="append")
    arguments = sys.argv[1:]
    for index, argument in enumerate(arguments):
        if argument == "--":
            break
        if argument.startswith("--="):
            # Keep the value of an invalid empty option out of diagnostics.
            arguments[index] = "--="
    roots = parser.parse_args(arguments).root
    if roots == [[]]:
        # Older argparse treats the attached literal "--" as a terminator.
        roots = ["--"]
    if len(roots) != 1 or not roots[0].strip():
        parser.error("supply one nonblank project root")
    try:
        result = preview(roots[0])
    except (OSError, ValueError):
        parser.exit(2, "Unable to read a stable, supported UTF-8 TODO.md. No records changed.\n")
    print(json.dumps(result, sort_keys=True))


if __name__ == "__main__":
    main()
