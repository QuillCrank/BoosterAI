"""Read one narrow Mermaid control-flow schema without running its actions.

The supported source is one triple-backtick ``mermaid`` block in Markdown,
containing ``flowchart TD`` and one plain directed edge per nonblank line.
Rectangles define actions, braces define decisions, and only decision edges
may have ``|label|`` branches. Unsupported syntax is rejected rather than
silently ignored. Returned nodes and edges are a control-flow inventory, not an
executable dependency DAG or proof that any action or acceptance test ran.
"""

import hashlib
from html.entities import html5
from io import StringIO
import re
import unicodedata


_MAX_DOCUMENT_CHARS = 4 * 1024 * 1024
_MAX_NODES = 256
_MAX_EDGES = 1024
_MAX_LABEL_CHARS = 512
_MAX_LINE_CHARS = 2048
_IDENTIFIER = r"[A-Za-z][A-Za-z0-9_]{0,63}"
_TEXT = r'[^"\\\[\]{}|<>\r\n]+'
_ENDPOINT = rf"{_IDENTIFIER}(?:\[{_TEXT}\]|\{{{_TEXT}\}})?"
_EDGE = re.compile(rf"^\s*(?P<left>{_ENDPOINT})\s*-->(?:\|(?P<branch>{_TEXT})\|)?\s*(?P<right>{_ENDPOINT})\s*$")
_NODE = re.compile(rf"^(?P<id>{_IDENTIFIER})(?:\[(?P<action>{_TEXT})\]|\{{(?P<decision>{_TEXT})\}})?$")
_FENCE = re.compile(r"^(?P<indent>[ \t]*)(?P<marker>`{3,}|~{3,})(?P<rest>[^\r\n]*)$")
_LIST_MARKER = re.compile(r"^ {0,3}(?P<marker>[-+*]|[0-9]{1,9}[.)])(?=[ \t]|$)")
_QUOTE_PREFIX = re.compile(r"^ {0,3}> ?")
_THEMATIC_BREAK = re.compile(r"^ {0,3}(?:(?:-[ \t]*){3,}|(?:\*[ \t]*){3,}|(?:_[ \t]*){3,})$")
_BLOCK_START = re.compile(r"^ {0,3}(?:>|#{1,6}(?=[ \t]|$))")
_SETEXT_UNDERLINE = re.compile(r"(?:=+|-+)[ \t]*$")
_DECODED_MERMAID_INFO = re.compile(r"^mermaid(?:[ \t]|\Z)", re.IGNORECASE | re.ASCII)
_INFO_REFERENCE = re.compile(
    r"\\[\\&]|&(?:#[0-9]{1,7}|#[xX][0-9A-Fa-f]{1,6}|[A-Za-z][A-Za-z0-9]*);"
)
_MERMAID_INFO = re.compile(r"^mermaid(?:[ \t]|$)", re.IGNORECASE)
_CONTAINER_PREFIX = r"[ \t]*(?:(?:>[ \t]*)|(?:(?:[-+*]|[0-9]+[.)])[ \t]+))*"
_CONTAINER_MERMAID = re.compile(
    rf"^{_CONTAINER_PREFIX}(?:`{{3,}}|~{{3,}})[ \t]*mermaid(?:[ \t]|$)",
    re.IGNORECASE,
)
_CONTAINER_FENCE = re.compile(
    rf"^{_CONTAINER_PREFIX}(?:`{{3,}}|~{{3,}})(?P<rest>[^\r\n]*)$"
)
_RAW_HTML = re.compile(
    rf"^{_CONTAINER_PREFIX}<(?:[A-Za-z][A-Za-z0-9-]*(?:[ \t/>]|$)|[!?/])",
    re.IGNORECASE,
)
_ENTITY_ESCAPE = re.compile(r"#(?:[0-9]+|[A-Za-z][A-Za-z0-9]*);")


def _require(condition, message):
    """Raise ValueError for an unsupported or incomplete source condition.

    ``condition`` is truth-tested and ``message`` identifies the failure.
    Return None if valid; do not read or modify external state.
    """
    if not condition:
        raise ValueError(message)


def _label(value, name):
    """Validate and normalize one explicit node or decision-branch label.

    ``value`` must contain nonempty plain text at most 512 characters long;
    ``name`` labels errors. Leading/trailing whitespace, Unicode category Cc
    control characters and Mermaid entity escapes such as ``#35;`` or
    ``#quot;`` are rejected instead of silently changing the source. Return the
    text as supplied, without reading files or interpreting it as executable.
    """
    _require(isinstance(value, str) and bool(value) and value == value.strip()
             and len(value) <= _MAX_LABEL_CHARS
             and not any(unicodedata.category(character) == "Cc" for character in value)
             and not _ENTITY_ESCAPE.search(value),
             "invalid " + name)
    return value


def _list_item(text, paragraph, previous_kind):
    """Recognize an outer item's content column, kind and first content.

    Empty items and new ordered lists starting at a number other than one
    cannot interrupt a paragraph. A thematic break takes precedence.
    """
    match = _LIST_MARKER.match(text)
    if match is None or _THEMATIC_BREAK.fullmatch(text):
        return None
    marker = match.group("marker")
    ordered = marker[0].isdigit()
    kind = marker[-1]
    tail = text[match.end():]
    body = tail.lstrip(" \t")
    cannot_interrupt = kind != previous_kind and (not body or ordered and int(marker[:-1]) != 1)
    if paragraph and cannot_interrupt:
        return None
    uncertain = paragraph is None and cannot_interrupt
    end = len(text) - len(body)
    column = len(text[:end].expandtabs(4))
    if not body:
        return match.end() + 1, kind, None, uncertain
    if column - match.end() > 4:
        return match.end() + 1, kind, "", uncertain
    return column, kind, body, uncertain


def _decode_info_reference(match):
    """Decode one strict reference, preserving escapes and unknown names."""
    reference = match.group()
    if not reference.startswith("&#"):
        return html5.get(reference[1:], reference)
    digits = reference[2:-1]
    codepoint = int(digits[1:], 16) if digits[0] in "xX" else int(digits)
    if not 0 < codepoint <= 0x10FFFF or 0xD800 <= codepoint <= 0xDFFF:
        return "\uFFFD"
    return chr(codepoint)


def _is_mermaid_info(info):
    """Recognize Mermaid's language token after one pass over fence info."""
    decoded = _INFO_REFERENCE.sub(_decode_info_reference, info)
    return bool(_DECODED_MERMAID_INFO.match(decoded.strip(" \t")))


def _is_fence_closer(match, opening, *, ascii_tail):
    """Match a fence marker with the quote or ordinary-block blank tail."""
    if match is None:
        return False
    marker = match["marker"]
    tail = match["rest"]
    blank = not (tail.strip(" \t") if ascii_tail else tail.strip())
    return (marker[0] == opening[0] and len(marker) >= len(opening)
            and blank)


def _diagram(document):
    """Extract the one exactly spelled Mermaid fenced block from Markdown text.

    ``document`` must be a string no longer than the fixed input bound. Return
    the exact inner block text, preserving original line endings for hashing.
    Recognize enclosing ordinary code fences before considering Mermaid fences,
    so example text inside another fenced block is never treated as a graph.
    A nonblank dedent ends an ordinary fence owned by a list item.
    After optional blank quote lines, a flush ordinary fence at a known
    top-level quote boundary keeps marked lines literal until closure or
    the end of the quote. A verified closer permits another such fence.
    A blank quote line can also end a recognized plain quoted paragraph.
    A missing, repeated, unsupported, ambiguous or unterminated fence raises
    ValueError. HTML blocks and Mermaid fences inside list or quote containers
    are rejected rather than interpreted. This is a narrow Markdown profile, not
    a complete CommonMark implementation; it performs no filesystem access or
    modification.
    """
    _require(isinstance(document, str) and len(document) <= _MAX_DOCUMENT_CHARS,
             "invalid or oversized Markdown document")
    state = None
    quote_fence = None
    top_level_quote = False
    quoted_paragraph = False
    list_indent = 0
    list_kind = None
    nested_list_content = False
    empty_item = False
    uncertain_list = False
    paragraph = False
    captured = []
    content = []
    # Preserve line endings and skip only the document's initial encoding marker.
    # The full original document still contributes to the source digest.
    for line in StringIO(document.removeprefix("\ufeff"), newline=""):
        text = line.rstrip("\r\n")
        quote = _QUOTE_PREFIX.match(text)
        if quote_fence is not None:
            if quote is not None:
                closing = _FENCE.fullmatch(text[quote.end():])
                if _is_fence_closer(closing, quote_fence, ascii_tail=True):
                    indent = closing["indent"]
                    _require("\t" not in indent, "ambiguous Markdown fence")
                    if len(indent) <= 3:
                        quote_fence = None
                        top_level_quote = False
                continue
            # A fenced code block has no lazy continuation outside the quote.
            quote_fence = None
        previous_top_level_quote = top_level_quote
        top_level_quote = False
        match = _FENCE.fullmatch(text)
        body = text.lstrip(" \t")
        indent_width = len(text[:len(text) - len(body)].expandtabs(4))
        if state is not None and body and indent_width < state["list_indent"]:
            # Reprocess this line outside the finished list fence, even if it
            # could have closed the fence at its original indentation.
            state = None
        if state is None:
            _require("<!--" not in text, "unsupported Markdown HTML comment context")
            _require(not _RAW_HTML.match(text), "unsupported Markdown HTML block")
            if not match:
                _require(not _CONTAINER_MERMAID.match(text), "unsupported Mermaid container")
                container = _CONTAINER_FENCE.match(text)
                _require(container is None or not _is_mermaid_info(container["rest"]),
                         "unsupported Mermaid container")
            if not body:
                if empty_item:
                    # A marker-only item can have content on the next line,
                    # but a second blank line leaves the item empty.
                    list_indent = 0
                    list_kind = None
                    empty_item = False
                    uncertain_list = False
                paragraph = False
                continue
            empty_item = False
            if not list_indent or indent_width < list_indent:
                item = _list_item(text, paragraph, list_kind)
                if item is not None:
                    list_indent, list_kind, body, uncertain_list = item
                    nested_list_content = False
                    indent_width = list_indent
                    empty_item = body is None
                    body = body or ""
                    paragraph = False
                    match = _FENCE.fullmatch(body)
                elif match or paragraph is False or _BLOCK_START.match(text) or _THEMATIC_BREAK.fullmatch(text):
                    list_indent = 0
                    list_kind = None
                    uncertain_list = False
                elif paragraph is None and list_indent:
                    uncertain_list = True
            if not match:
                top_level_quote = quote is not None and not list_indent
                if top_level_quote and (not previous_top_level_quote or quoted_paragraph):
                    quoted_body = text[quote.end():]
                    if not quoted_body.strip(" \t"):
                        # A blank can mark a new leaf only in a known quote context.
                        top_level_quote = False
                        quoted_paragraph = False
                        paragraph = False
                        continue
                    quoted = _FENCE.fullmatch(quoted_body)
                    # Only a flush leaf at a known boundary is outside a
                    # nested list or untracked fence in the quote.
                    if not previous_top_level_quote and quoted is not None and not quoted["indent"]:
                        marker, rest = quoted["marker"], quoted["rest"]
                        if marker[0] != "`" or "`" not in rest:
                            quote_fence = marker
                            quoted_paragraph = False
                            paragraph = False
                            continue
                    # Only plain, unindented text can continue the tracked paragraph.
                    quoted_paragraph = (quoted is None and not quoted_body.startswith((" ", "\t"))
                                        and not (_BLOCK_START.match(quoted_body) or _LIST_MARKER.match(quoted_body)
                                                 or _THEMATIC_BREAK.fullmatch(quoted_body)
                                                 or _SETEXT_UNDERLINE.fullmatch(quoted_body)))
                relative_indent = max(0, indent_width - list_indent)
                thematic = _THEMATIC_BREAK.fullmatch(body)
                if body.startswith(">") or list_indent and not thematic and _LIST_MARKER.match(body):
                    if list_indent:
                        nested_list_content = True
                    # A nested container can continue lazily only if its leaf
                    # is a paragraph, which this profile does not inspect.
                    paragraph = None
                else:
                    setext = (paragraph and list_indent <= indent_width <= list_indent + 3
                              and _SETEXT_UNDERLINE.fullmatch(body))
                    paragraph = (bool(body) and (paragraph is not False or relative_indent <= 3)
                                 and not setext and not thematic and not _BLOCK_START.match(body))
                continue
            _require(not uncertain_list, "ambiguous Markdown list fence")
            marker, rest = match["marker"], match["rest"]
            # Inline list fences match the extracted body, so inspect the raw prefix for tabs.
            prefix = text[:-(len(marker) + len(rest))]
            # The outer column is insufficient once an untracked nested container appears.
            indent_base = 0 if nested_list_content else list_indent
            _require("\t" not in prefix and indent_width - indent_base <= 3,
                     "ambiguous Markdown fence")
            _require(marker[0] != "`" or "`" not in rest, "ambiguous Markdown fence")
            mermaid = bool(_MERMAID_INFO.match(rest.strip()))
            if mermaid:
                _require(text == "```mermaid", "unsupported Mermaid fence")
                content = []
            state = {"marker": marker, "mermaid": mermaid, "list_indent": list_indent,
                     "indent_base": indent_base}
            paragraph = False
            continue
        if _is_fence_closer(match, state["marker"],
                            ascii_tail=state["list_indent"] > 0):
            indent = match["indent"]
            _require("\t" not in indent and len(indent) - state["indent_base"] <= 3,
                     "ambiguous Markdown fence")
            if state["mermaid"]:
                _require(text == "```", "unsupported Mermaid closing fence")
                captured.append("".join(content))
            state = None
            continue
        if state["mermaid"]:
            content.append(line)
    _require(state is None, "unterminated Markdown fence")
    _require(len(captured) == 1, "exactly one Mermaid block is required")
    return captured[0]


def _endpoint(value, definitions, mentioned):
    """Collect an edge endpoint and its optional explicit node definition.

    ``value`` is a lexical endpoint, ``definitions`` stores defined nodes, and
    ``mentioned`` records IDs referenced by edges. Return the identifier and
    update only those caller-owned in-memory collections. Unsupported endpoints,
    invalid labels or a repeated explicit definition raise ValueError; a bare
    reference is checked against all definitions once the diagram is parsed.
    """
    match = _NODE.fullmatch(value)
    _require(match is not None, "unsupported node syntax")
    identifier = match.group("id")
    mentioned.add(identifier)
    action, decision = match.group("action"), match.group("decision")
    if action is not None or decision is not None:
        _require(identifier not in definitions, "duplicate node definition: " + identifier)
        text = action if action is not None else decision
        definitions[identifier] = {"id": identifier, "label": _label(text, "node label"),
                                   "kind": "action" if action is not None else "decision"}
    return identifier


def _cyclic_components(node_ids, edges):
    """Find strongly connected components that actually contain a cycle.

    ``node_ids`` is the complete ID set and ``edges`` is the validated edge
    list. Return sorted components, each containing sorted node IDs. A singleton
    is cyclic only when it has an explicit self-edge. This uses only in-memory
    source data; it does not unroll loops or establish their safety or budgets.
    """
    adjacent = {node: set() for node in node_ids}
    for edge in edges:
        adjacent[edge["from"]].add(edge["to"])
    index = 0
    indices = {}
    low = {}
    stack = []
    on_stack = set()
    components = []

    def visit(node):
        """Update Tarjan traversal state for one bounded control-flow node."""
        nonlocal index
        indices[node] = low[node] = index
        index += 1
        stack.append(node)
        on_stack.add(node)
        for successor in sorted(adjacent[node]):
            if successor not in indices:
                visit(successor)
                low[node] = min(low[node], low[successor])
            elif successor in on_stack:
                low[node] = min(low[node], indices[successor])
        if low[node] == indices[node]:
            component = []
            while True:
                member = stack.pop()
                on_stack.remove(member)
                component.append(member)
                if member == node:
                    break
            component.sort()
            if len(component) > 1 or node in adjacent[node]:
                components.append(component)

    for node in sorted(node_ids):
        if node not in indices:
            visit(node)
    return sorted(components)


def parse_mermaid(document):
    """Parse a narrowly supported real Mermaid graph into a complete inventory.

    ``document`` is the exact Markdown text from one explicitly chosen source.
    Return its UTF-8 SHA-256, the exact fenced diagram's UTF-8 SHA-256, sorted
    node/edge inventories, entry/terminal IDs and cyclic strongly connected
    components. Node IDs must be explicitly defined once; decisions require at
    least two branch labels distinct under canonical, case-insensitive comparison,
    while actions have at most one unlabeled outgoing edge. Undefined nodes,
    duplicate definitions, edges or branch labels, and unsupported syntax or
    bounds raise ValueError. This function reads no files, executes nothing
    and does not infer branch exhaustiveness, loop budgets, semantic atomicity,
    authorization, or successful test evidence.
    """
    diagram = _diagram(document)
    try:
        source_sha256 = hashlib.sha256(document.encode("utf-8")).hexdigest()
    except UnicodeEncodeError:
        raise ValueError("invalid Unicode in Markdown document") from None
    # Keep statement boundaries limited to physical CR/LF line endings.
    _require(re.search(r"[\v\f\x1c-\x1e\x85\u2028\u2029]", diagram) is None,
             "unsupported Mermaid line separator")
    lines = iter(diagram.splitlines())
    header = next(lines, "")
    _require(len(header) <= _MAX_LINE_CHARS, "diagram line length limit exceeded")
    _require(header.strip() == "flowchart TD", "expected flowchart TD")
    definitions = {}
    mentioned = set()
    edges = []
    edge_keys = set()
    for line in lines:
        _require(len(line) <= _MAX_LINE_CHARS, "diagram line length limit exceeded")
        if not line.strip():
            continue
        match = _EDGE.fullmatch(line)
        _require(match is not None, "unsupported Mermaid edge syntax")
        source = _endpoint(match.group("left"), definitions, mentioned)
        target = _endpoint(match.group("right"), definitions, mentioned)
        branch = match.group("branch")
        if branch is not None:
            branch = _label(branch, "branch label")
        key = (source, target, branch)
        _require(key not in edge_keys, "duplicate edge")
        edge_keys.add(key)
        edges.append({"from": source, "to": target, "label": branch})
        _require(len(edges) <= _MAX_EDGES and len(mentioned) <= _MAX_NODES,
                 "diagram size limit exceeded")
    _require(edges and mentioned == set(definitions), "missing edge or undefined node")
    outgoing = {identifier: [] for identifier in mentioned}
    incoming = {identifier: [] for identifier in mentioned}
    for edge in edges:
        outgoing[edge["from"]].append(edge)
        incoming[edge["to"]].append(edge)
    for identifier in sorted(mentioned):
        claims = outgoing[identifier]
        if definitions[identifier]["kind"] == "action":
            _require(len(claims) <= 1 and all(edge["label"] is None for edge in claims),
                     "action must have at most one unlabeled outgoing edge")
        else:
            _require(len(claims) >= 2 and all(edge["label"] is not None for edge in claims),
                     "decision requires at least two labeled branches")
            # Case folding can change the normalization form. Compare normalized
            # keys while retaining the original labels in the graph.
            keys = [
                unicodedata.normalize("NFC", unicodedata.normalize("NFD", edge["label"]).casefold())
                for edge in claims
            ]
            _require(len(keys) == len(set(keys)), "duplicate decision branch")
    nodes = [definitions[identifier] for identifier in sorted(definitions)]
    ordered_edges = sorted(edges, key=lambda edge: (edge["from"], edge["to"], edge["label"] or ""))
    return {
        "format": "boosterai-mermaid-td-v1",
        "source_sha256": source_sha256,
        "diagram_sha256": hashlib.sha256(diagram.encode("utf-8")).hexdigest(),
        "nodes": nodes,
        "edges": ordered_edges,
        "entry_nodes": sorted(identifier for identifier in mentioned if not incoming[identifier]),
        "terminal_nodes": sorted(identifier for identifier in mentioned if not outgoing[identifier]),
        "cyclic_components": _cyclic_components(mentioned, edges),
    }
