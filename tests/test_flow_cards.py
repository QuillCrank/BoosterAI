"""Synthetic graph fixtures for source-derived flow cards and route previews.

These tests do not claim that a task or branch was executed in its real target.
The actual repository algorithm is verified separately by the task owner.
"""

import copy
import hashlib
import io
import importlib.util
import json
import os
import runpy
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch

import repo_temp


ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "booster_flow_cards", ROOT / "scripts" / "flow_cards_f930b1a6.py"
)
flow = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(flow)


SYNTHETIC_DOCUMENT = """# Synthetic graph fixture

## Algorithm format

```mermaid
flowchart TD
  A[Inspect] --> B{Choose?}
  B -->|yes| C[Prepare]
  B -->|no| D[Skip preparation]
  C --> E{Retry?}
  D --> E
  E -->|again| C
  E -->|done| F[Finish]
```

This prose is part of the selected document, but is not a graph node.
"""


def edge(source, target, label=None):
    """Return an independent edge object for a synthetic graph transition."""
    return {"from": source, "to": target, "label": label}


def edge_keys(edges):
    """Return comparable transition tuples while checking no edge was duplicated."""
    values = [(item["from"], item["to"], item["label"]) for item in edges]
    if len(values) != len(set(values)):
        raise AssertionError("edge collection contains a duplicate transition")
    return set(values)


def task_slice(identifier, *, depends_on=(), output_path=None):
    """Build explicit slice metadata without claiming real task execution.

    The returned dict satisfies the existing task-card schema, including a
    declared owner, intended files, acceptance text and real-target test plan.
    Distinct output paths avoid accidental write conflicts in the test fixture.
    """
    output_path = output_path or "work/" + identifier + ".py"
    return {
        "id": identifier,
        "owner": "worker",
        "contract": "Perform the specified synthetic piece for " + identifier,
        "inputs": ["Declared input for " + identifier],
        "outputs": ["Declared result for " + identifier],
        "read_files": [],
        "file_owners": {output_path: "worker"},
        "depends_on": list(depends_on),
        "acceptance": "The declared result is observed",
        "real_test": {
            "target": "Synthetic permitted runtime",
            "action": "Invoke the declared action",
            "expected": "Observe its declared result",
        },
    }


ALL_EDGES = [
    edge("A", "B"), edge("B", "C", "yes"), edge("B", "D", "no"),
    edge("C", "E"), edge("D", "E"), edge("E", "C", "again"),
    edge("E", "F", "done"),
]
GENERAL_UNRESOLVED = {
    "atomicity", "inputs", "outputs", "read_files", "file_owners", "owner",
    "acceptance", "real_target_test"
}


class FlowCardTests(unittest.TestCase):
    """Exercise synthetic coverage and route integrity without executing work."""

    def setUp(self):
        """Register cleanup for this test's isolated, repository-owned scratch."""
        self.workspace = repo_temp.workspace(self)

    def test_parse_graph_preserves_nodes_decisions_edges_and_cycle(self):
        """Parse all six fixture nodes, seven edges and the C/E cycle exactly."""
        graph = flow.parse_mermaid(SYNTHETIC_DOCUMENT)
        nodes = {node["id"]: node for node in graph["nodes"]}
        self.assertEqual(set(nodes), set("ABCDEF"))
        self.assertEqual(nodes["A"]["label"], "Inspect")
        self.assertEqual(nodes["B"]["label"], "Choose?")
        self.assertEqual(nodes["E"]["label"], "Retry?")
        self.assertEqual(nodes["B"]["kind"], "decision")
        self.assertEqual(nodes["E"]["kind"], "decision")
        for identifier in ("A", "C", "D", "F"):
            self.assertEqual(nodes[identifier]["kind"], "action")
        self.assertEqual(edge_keys(graph["edges"]), edge_keys(ALL_EDGES))
        self.assertEqual(graph["entry_nodes"], ["A"])
        self.assertEqual(graph["terminal_nodes"], ["F"])
        self.assertEqual({frozenset(group) for group in graph["cyclic_components"]},
                         {frozenset({"C", "E"})})

    def test_one_unresolved_draft_per_source_node_with_exact_edges(self):
        """Every node has a draft carrying its exact incoming and outgoing edges."""
        original = SYNTHETIC_DOCUMENT
        bundle = flow.generate_drafts(original)
        self.assertEqual(bundle["format"], "boosterai-flow-drafts-v1")
        self.assertRegex(bundle["source_sha256"], r"^[0-9a-f]{64}$")
        self.assertRegex(bundle["diagram_sha256"], r"^[0-9a-f]{64}$")
        self.assertEqual(bundle, flow.generate_drafts(original))
        drafts = {card["id"]: card for card in bundle["cards"]}
        self.assertEqual(set(drafts), set("ABCDEF"))
        for identifier, card in drafts.items():
            self.assertEqual(card["status"], "UNRESOLVED")
            self.assertFalse(card["execution_allowed"])
            self.assertEqual(card["unresolved"], sorted(set(card["unresolved"])))
            self.assertTrue(GENERAL_UNRESOLVED.issubset(card["unresolved"]))
            self.assertEqual(edge_keys(card["incoming"]), edge_keys(
                [item for item in ALL_EDGES if item["to"] == identifier]))
            self.assertEqual(edge_keys(card["outgoing"]), edge_keys(
                [item for item in ALL_EDGES if item["from"] == identifier]))
        for identifier in ("B", "E"):
            self.assertIn("decision_domain", drafts[identifier]["unresolved"])
        for identifier in ("C", "E"):
            self.assertIn("loop_budget", drafts[identifier]["unresolved"])
            self.assertIn("changed_hypothesis", drafts[identifier]["unresolved"])
        self.assertEqual(SYNTHETIC_DOCUMENT, original)

    def test_full_coverage_never_claims_execution_or_branch_verification(self):
        """A complete draft collection proves structural coverage only."""
        bundle = flow.generate_drafts(SYNTHETIC_DOCUMENT)
        snapshot = copy.deepcopy(bundle)
        report = flow.audit_drafts(SYNTHETIC_DOCUMENT, bundle)
        self.assertTrue(report["valid"])
        self.assertEqual(report["source_node_count"], 6)
        self.assertEqual(report["card_count"], 6)
        self.assertEqual(report["source_edge_count"], 7)
        self.assertEqual(report["covered_edge_count"], 7)
        self.assertEqual(report["branch_edge_count"], 4)
        self.assertFalse(report["execution_allowed"])
        self.assertFalse(report["branch_execution_verified"])
        self.assertEqual(bundle, snapshot)

    def test_missing_extra_duplicate_or_altered_cards_fail_closed(self):
        """A source node cannot disappear or be replaced by an invented card."""
        bundle = flow.generate_drafts(SYNTHETIC_DOCUMENT)
        missing = copy.deepcopy(bundle)
        missing["cards"].pop()
        duplicate = copy.deepcopy(bundle)
        duplicate["cards"].append(copy.deepcopy(duplicate["cards"][0]))
        extra = copy.deepcopy(bundle)
        new_card = copy.deepcopy(extra["cards"][0])
        new_card["id"] = "unknown"
        extra["cards"].append(new_card)
        changed_label = copy.deepcopy(bundle)
        changed_label["cards"][0]["label"] = "Invented action"
        changed_kind = copy.deepcopy(bundle)
        changed_kind["cards"][0]["kind"] = "invented"
        changed_status = copy.deepcopy(bundle)
        changed_status["cards"][0]["status"] = "COMPLETE"
        changed_execution = copy.deepcopy(bundle)
        changed_execution["cards"][0]["execution_allowed"] = True
        removed_owner = copy.deepcopy(bundle)
        removed_owner["cards"][0]["unresolved"].remove("owner")
        for invalid in (missing, duplicate, extra, changed_label, changed_kind,
                        changed_status, changed_execution, removed_owner):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                flow.audit_drafts(SYNTHETIC_DOCUMENT, invalid)

    def test_removed_duplicate_or_changed_transitions_fail_coverage(self):
        """Removing, repeating or relabeling an edge cannot pass an audit."""
        bundle = flow.generate_drafts(SYNTHETIC_DOCUMENT)
        missing = copy.deepcopy(bundle)
        next(card for card in missing["cards"] if card["id"] == "B")["outgoing"].pop()
        duplicated = copy.deepcopy(bundle)
        edges = next(card for card in duplicated["cards"] if card["id"] == "B")["outgoing"]
        edges.append(copy.deepcopy(edges[0]))
        relabeled = copy.deepcopy(bundle)
        edges = next(card for card in relabeled["cards"] if card["id"] == "B")["outgoing"]
        edges[0]["label"] = "invented"
        missing_incoming = copy.deepcopy(bundle)
        next(card for card in missing_incoming["cards"] if card["id"] == "E")["incoming"].pop()
        for invalid in (missing, duplicated, relabeled, missing_incoming):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                flow.audit_drafts(SYNTHETIC_DOCUMENT, invalid)

    def test_numeric_execution_flags_are_not_boolean_source_claims(self):
        """Neither 0 nor 1 can replace the explicit JSON false authorization flag."""
        bundle = flow.generate_drafts(SYNTHETIC_DOCUMENT)
        for number in (0, 1):
            invalid = copy.deepcopy(bundle)
            invalid["cards"][0]["execution_allowed"] = number
            with self.subTest(value=number), self.assertRaises(ValueError):
                flow.audit_drafts(SYNTHETIC_DOCUMENT, invalid)

    def test_cli_drafts_reject_when_full_audit_request_would_exceed_limit(self):
        """Draft output must fit with its source in the bounded audit envelope.

        Patch the byte limit to a small number instead of allocating a large
        document or creating files. A source below the limit whose compact
        source-and-bundle audit request exceeds it must fail closed.
        """
        document = SYNTHETIC_DOCUMENT
        bundle = flow.generate_drafts(document)
        raw_document = document.encode("utf-8")
        audit_request = json.dumps({"document": document, "bundle": bundle},
                                   ensure_ascii=True, separators=(",", ":")).encode("utf-8")
        limit = (len(raw_document) + len(audit_request)) // 2
        self.assertLess(len(raw_document), limit)
        self.assertGreater(len(audit_request), limit)

        class FakeInput:
            """Expose one bounded synthetic stdin buffer without touching disk."""

            def __init__(self, value):
                self.buffer = io.BytesIO(value)

        output = io.StringIO()
        with patch.object(flow, "_MAX_STDIN", limit), patch.object(sys, "stdin", FakeInput(raw_document)), \
                patch.object(sys, "stdout", output):
            result = flow.main(["drafts"])
        self.assertEqual(result, 2)
        self.assertFalse(json.loads(output.getvalue())["valid"])

    def test_changed_graph_or_document_cannot_reuse_prior_drafts(self):
        """The audit binds cards to current source content and diagram content."""
        bundle = flow.generate_drafts(SYNTHETIC_DOCUMENT)
        for changed in (
            SYNTHETIC_DOCUMENT.replace("C[Prepare]", "C[Prepare differently]"),
            SYNTHETIC_DOCUMENT.replace("# Synthetic graph fixture", "# Changed source context"),
            SYNTHETIC_DOCUMENT.replace("E -->|done| F[Finish]", "E -->|later| F[Finish]"),
        ):
            with self.subTest(source=changed), self.assertRaises(ValueError):
                flow.audit_drafts(changed, bundle)

    def test_preview_alternative_branch_does_not_require_untaken_predecessor(self):
        """B=no reaches E through D without requiring the untaken C branch."""
        path = [edge("A", "B"), edge("B", "D", "no"), edge("D", "E"),
                edge("E", "F", "done")]
        original = copy.deepcopy(path)
        report = flow.preview_route(SYNTHETIC_DOCUMENT, path)
        self.assertEqual(report["visited_nodes"], ["A", "B", "D", "E", "F"])
        self.assertEqual(set(report["unvisited_nodes"]), {"C"})
        self.assertEqual(edge_keys(report["unvisited_edges"]), edge_keys(
            [edge("B", "C", "yes"), edge("C", "E"), edge("E", "C", "again")]))
        self.assertTrue(report["terminal_reached"])
        self.assertFalse(report["repeated_nodes"])
        self.assertFalse(report["execution_allowed"])
        self.assertFalse(report["branch_execution_verified"])
        self.assertEqual(path, original)

    def test_preview_loop_retains_repeated_nodes_and_does_not_execute(self):
        """A retry path is represented faithfully without inventing a loop budget."""
        path = [edge("A", "B"), edge("B", "C", "yes"), edge("C", "E"),
                edge("E", "C", "again"), edge("C", "E"), edge("E", "F", "done")]
        report = flow.preview_route(SYNTHETIC_DOCUMENT, path)
        self.assertEqual(report["visited_nodes"], ["A", "B", "C", "E", "C", "E", "F"])
        self.assertEqual(set(report["repeated_nodes"]), {"C", "E"})
        self.assertEqual(set(report["unvisited_nodes"]), {"D"})
        self.assertEqual(edge_keys(report["unvisited_edges"]),
                         edge_keys([edge("B", "D", "no"), edge("D", "E")]))
        self.assertTrue(report["terminal_reached"])
        self.assertFalse(report["execution_allowed"])
        self.assertFalse(report["branch_execution_verified"])

    def test_unknown_wrong_or_disconnected_transitions_fail_closed(self):
        """Only a continuous, source-declared path beginning at entry is valid."""
        bad_paths = (
            [edge("B", "C", "yes")],
            [edge("A", "B"), edge("B", "D", "yes")],
            [edge("A", "B"), edge("C", "E")],
            [edge("A", "B"), edge("B", "unknown", "no")],
            [edge("A", "B"), {"from": "B", "to": "D"}],
        )
        for path in bad_paths:
            with self.subTest(path=path), self.assertRaises(ValueError):
                flow.preview_route(SYNTHETIC_DOCUMENT, path)

    def test_bind_action_node_reuses_slice_cards_without_claiming_completion(self):
        """Binding one action retains every other source node as unbound."""
        bundle = flow.generate_drafts(SYNTHETIC_DOCUMENT)
        slices = [task_slice("prepare-first"),
                  task_slice("prepare-second", depends_on=("prepare-first",))]
        original_bundle = copy.deepcopy(bundle)
        original_slices = copy.deepcopy(slices)
        result = flow.bind_node(SYNTHETIC_DOCUMENT, bundle, "C", slices)
        self.assertEqual(result["node_id"], "C")
        self.assertEqual(set(result["other_source_nodes_unbound"]), set("ABDEF"))
        self.assertFalse(result["execution_allowed"])
        self.assertFalse(result["semantic_coverage_verified"])
        self.assertFalse(result["branch_execution_verified"])
        self.assertFalse(result["acceptance_test_executed"])
        bound = result["card_bundle"]
        self.assertRegex(bound["source_sha256"], r"^[0-9a-f]{64}$")
        self.assertEqual({item["id"] for item in bound["cards"]},
                         {"prepare-first", "prepare-second"})
        later = next(item for item in bound["cards"] if item["id"] == "prepare-second")
        self.assertIn("prepare-first", later["depends_on"])
        self.assertEqual(bundle, original_bundle)
        self.assertEqual(slices, original_slices)

    def test_bind_rejects_incomplete_source_unknown_or_decision_node(self):
        """One slice binding cannot conceal a missing draft or select a decision."""
        bundle = flow.generate_drafts(SYNTHETIC_DOCUMENT)
        incomplete = copy.deepcopy(bundle)
        incomplete["cards"].pop()
        tampered = copy.deepcopy(bundle)
        tampered["cards"][0]["status"] = "COMPLETE"
        for source, drafts, node_id in (
            (SYNTHETIC_DOCUMENT, incomplete, "C"),
            (SYNTHETIC_DOCUMENT, tampered, "C"),
            (SYNTHETIC_DOCUMENT, bundle, "unknown"),
            (SYNTHETIC_DOCUMENT, bundle, "B"),
            (SYNTHETIC_DOCUMENT.replace("C[Prepare]", "C[Changed]"), bundle, "C"),
        ):
            with self.subTest(node=node_id), self.assertRaises(ValueError):
                flow.bind_node(source, drafts, node_id, [task_slice("piece")])

    def test_bind_rejects_missing_or_conflicting_slice_metadata(self):
        """Slice binding must honor all existing task-card validation rules."""
        bundle = flow.generate_drafts(SYNTHETIC_DOCUMENT)
        for field in ("owner", "inputs", "outputs", "acceptance", "real_test"):
            invalid = task_slice("piece")
            del invalid[field]
            with self.subTest(missing=field), self.assertRaises(ValueError):
                flow.bind_node(SYNTHETIC_DOCUMENT, bundle, "C", [invalid])
        for invalid in ([], [task_slice("same"), task_slice("same")],
                        [task_slice("one", output_path="work/shared.py"),
                         task_slice("two", output_path="work/SHARED.py")],
                        [task_slice("one", depends_on=("unknown",))]):
            with self.subTest(slices=invalid), self.assertRaises(ValueError):
                flow.bind_node(SYNTHETIC_DOCUMENT, bundle, "C", invalid)

    def test_unsupported_or_incomplete_diagram_syntax_is_not_silently_ignored(self):
        """Unmodeled Mermaid lines and undefined node labels invalidate the source."""
        bad_documents = (
            SYNTHETIC_DOCUMENT.replace("flowchart TD", "flowchart LR"),
            SYNTHETIC_DOCUMENT.replace("  C --> E", "  C -.-> E"),
            SYNTHETIC_DOCUMENT.replace("  C --> E", "  subgraph unexplained\n  C --> E"),
            SYNTHETIC_DOCUMENT.replace("A[Inspect]", "A"),
            SYNTHETIC_DOCUMENT.replace("B -->|no| D[Skip preparation]",
                                       "B --> D[Skip preparation]"),
            SYNTHETIC_DOCUMENT.replace("C --> E", "C --> E --> F"),
        )
        for document in bad_documents:
            with self.subTest(document=document), self.assertRaises(ValueError):
                flow.generate_drafts(document)

    def test_cli_reports_stdin_read_failure_as_json(self):
        """An inherited write-only descriptor fails through the normal CLI."""
        script = ROOT / "scripts" / "flow_cards_f930b1a6.py"
        with (self.workspace / "write-only-input").open("xb") as source:
            for mode in ("drafts", "audit", "preview", "bind"):
                with self.subTest(mode=mode):
                    result = subprocess.run(
                        [sys.executable, "-I", "-S", "-B", str(script), mode],
                        cwd=ROOT, stdin=source, capture_output=True, timeout=15,
                    )
                    self.assertEqual(result.returncode, 2, result.stderr.decode("utf-8", "replace"))
                    self.assertEqual(result.stderr, b"")
                    self.assertEqual(result.stdout.splitlines(), [
                        b'{"valid": false, "error": "unable to read stdin"}',
                    ])


    def test_cli_reordering_independent_components_keeps_cards_as_drafts(self):
        """Source order changes provenance without changing unresolved draft cards."""
        statements = (b"  Z[Review notes] --> Y[Keep notes]\n",
                      b"  B[Inspect inputs] --> A[Prepare draft]\n")
        command = [sys.executable, "-I", "-S", "-B",
                   str(ROOT / "scripts" / "flow_cards_f930b1a6.py"), "drafts"]
        bundles = []
        for order in (statements, statements[::-1]):
            diagram = b"flowchart TD\n" + b"".join(order)
            document = b"```mermaid\n" + diagram + b"```\n"
            result = subprocess.run(command, cwd=ROOT, input=document,
                                    capture_output=True, timeout=15)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stderr, b"")
            bundle = json.loads(result.stdout)
            self.assertEqual(bundle["source_sha256"], hashlib.sha256(document).hexdigest())
            self.assertEqual(bundle["diagram_sha256"], hashlib.sha256(diagram).hexdigest())
            bundles.append(bundle)

        first, reordered = bundles
        self.assertNotEqual(first["source_sha256"], reordered["source_sha256"])
        self.assertNotEqual(first["diagram_sha256"], reordered["diagram_sha256"])
        self.assertEqual(first["cards"], reordered["cards"])
        cards = first["cards"]
        self.assertEqual([card["id"] for card in cards], ["A", "B", "Y", "Z"])
        self.assertEqual([card["incoming"] for card in cards],
                         [[edge("B", "A")], [], [edge("Z", "Y")], []])
        self.assertEqual([card["outgoing"] for card in cards],
                         [[], [edge("B", "A")], [], [edge("Z", "Y")]])
        for card in cards:
            self.assertEqual(card["status"], "UNRESOLVED")
            self.assertIs(card["execution_allowed"], False)
            self.assertTrue(GENERAL_UNRESOLVED.issubset(card["unresolved"]))

    def test_cli_decodes_utf8_bytes_without_console_codepage_conversion(self):
        """A real CLI process preserves the supplied UTF-8 source and rejects invalid bytes."""
        document = SYNTHETIC_DOCUMENT.replace("A[Inspect]", "A[Inspect café — state]")
        raw = document.encode("utf-8")
        command = [sys.executable, "-I", "-S", "-B", str(ROOT / "scripts/flow_cards_f930b1a6.py"), "drafts"]
        actual = subprocess.run(command, cwd=ROOT, input=raw, capture_output=True, timeout=15)
        self.assertEqual(actual.returncode, 0, actual.stderr.decode("utf-8", "replace"))
        self.assertEqual(json.loads(actual.stdout)["source_sha256"], hashlib.sha256(raw).hexdigest())
        invalid = subprocess.run(command, cwd=ROOT, input=b"\xff", capture_output=True, timeout=15)
        self.assertEqual(invalid.returncode, 2)
        self.assertFalse(json.loads(invalid.stdout)["valid"])

    def test_cli_audit_rejects_duplicate_json_keys(self):
        """The existing strict JSON parser applies to real CLI audit requests."""
        bundle = flow.generate_drafts(SYNTHETIC_DOCUMENT)
        request = '{"document":' + json.dumps(SYNTHETIC_DOCUMENT) + ',"bundle":{},"bundle":' + json.dumps(bundle) + '}'
        command = [sys.executable, "-I", "-S", "-B", str(ROOT / "scripts/flow_cards_f930b1a6.py"), "audit"]
        actual = subprocess.run(command, cwd=ROOT, input=request.encode("utf-8"), capture_output=True, timeout=15)
        self.assertEqual(actual.returncode, 2)
        self.assertFalse(json.loads(actual.stdout)["valid"])

    def test_package_self_check_requires_flow_modules(self):
        """A missing bundled parser or card helper invalidates the package."""
        spec = importlib.util.spec_from_file_location("booster_package", ROOT / "scripts/booster.py")
        package = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(package)
        original = package.checked
        for missing in ("scripts/flow_schema_42d8e671.py", "scripts/flow_cards_f930b1a6.py"):
            def select(root, relative):
                """Simulate one missing path without modifying the actual package."""
                return self.workspace / "absent" if relative == missing else original(root, relative)
            with self.subTest(missing=missing), patch.object(package, "checked", side_effect=select):
                with self.assertRaisesRegex(ValueError, "missing package file"):
                    package.self_check(ROOT)


class FlowAuditBudgetTests(unittest.TestCase):
    @staticmethod
    def call(mode, data, limit):
        output = io.StringIO()
        with io.TextIOWrapper(io.BytesIO(data), encoding="utf-8") as source:
            with (patch.object(sys, "stdin", source), patch.object(sys, "stdout", output),
                  patch.object(flow, "_MAX_STDIN", limit)):
                code = flow.main([mode])
        return code, json.loads(output.getvalue())

    def test_audit_rejects_first_excess_before_inspecting_draft_cards(self):
        """Excess cardinality takes precedence over malformed card contents."""
        bundle = flow.generate_drafts(SYNTHETIC_DOCUMENT)
        bundle["cards"] = [None] * (flow._SCHEMA._MAX_NODES + 1)
        request = {"document": SYNTHETIC_DOCUMENT, "bundle": bundle}
        payload = json.dumps(request).encode("utf-8")

        self.assertEqual(self.call("audit", payload, len(payload)),
                         (2, {"valid": False, "error": "draft card limit exceeded"}))

    def test_cli_rejects_bare_nonfinite_json_before_dispatch(self):
        """Use the same strict number decoding in each JSON input mode."""
        inputs = (
            ("audit", b'{"document":"","bundle":NaN}'),
            ("preview", b'{"document":"","transitions":Infinity}'),
            ("bind", b'{"document":"","bundle":-Infinity,"node_id":"A","slices":[]}'),
        )
        for mode, data in inputs:
            with self.subTest(mode=mode):
                self.assertEqual(self.call(mode, data, len(data)),
                                 (2, {"valid": False, "error": "non-finite JSON number"}))

    def test_cli_rejects_json_float_overflow_before_dispatch(self):
        """Reject overflow during decoding while retaining finite number handling."""
        for mode in ("audit", "preview", "bind"):
            for literal, error in (
                (b"1e400", "non-finite JSON number"),
                (b"-1e400", "non-finite JSON number"),
                (b"1e-400", "invalid request fields"),
            ):
                data = b'{"value":' + literal + b"}"
                with self.subTest(mode=mode, literal=literal):
                    self.assertEqual(self.call(mode, data, len(data)), (2, {"valid": False, "error": error}))

    def test_drafts_and_audit_use_the_compact_utf8_budget(self):
        """Accept a fitting UTF-8 envelope even if an escaped version is larger."""
        document = SYNTHETIC_DOCUMENT + "\n" + "\u011f\U0001f642" * 40 + "\n"
        raw = document.encode("utf-8")
        bundle = flow.generate_drafts(document)
        request = {"document": document, "bundle": bundle}
        compact = json.dumps(request, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        escaped = json.dumps(request, ensure_ascii=True, separators=(",", ":")).encode("utf-8")
        limit = len(compact)
        self.assertLess(len(raw), limit - 1)
        self.assertLess(limit, len(escaped))

        self.assertEqual(self.call("drafts", raw, limit), (0, bundle))
        code, report = self.call("audit", compact, limit)
        self.assertEqual(code, 0)
        self.assertTrue(report["valid"])
        self.assertFalse(report["execution_allowed"])
        self.assertEqual(self.call("drafts", raw, limit - 1),
                         (2, {"valid": False, "error": "source and draft exceed compact audit request limit"}))
        self.assertEqual(self.call("audit", escaped, limit),
                         (2, {"valid": False, "error": "input too large"}))


class FlowBindBudgetTests(unittest.TestCase):
    def test_cli_bind_uses_compact_task_card_validation_character_budget(self):
        """Accept the exact compact character limit and reject its first excess."""
        piece = task_slice("prepare")
        piece["contract"] = "Prepare \u011f\U0001f642"
        drafts = flow.generate_drafts(SYNTHETIC_DOCUMENT)
        slices = [piece]
        bound = flow.bind_node(SYNTHETIC_DOCUMENT, drafts, "C", slices)
        payload = json.dumps(
            {"document": SYNTHETIC_DOCUMENT, "bundle": drafts, "node_id": "C", "slices": slices},
            ensure_ascii=False, separators=(",", ":"),
        ).encode("utf-8")
        compact = json.dumps(
            {"source": bound["card_source"], "bundle": bound["card_bundle"]},
            ensure_ascii=False, separators=(",", ":"),
        )
        limit = len(compact)
        self.assertLess(limit, len(compact.encode("utf-8")))

        with patch.object(flow._TASKS, "_MAX_STDIN", limit):
            self.assertEqual(FlowAuditBudgetTests.call("bind", payload, len(payload)), (0, bound))
        with patch.object(flow._TASKS, "_MAX_STDIN", limit - 1):
            self.assertEqual(
                FlowAuditBudgetTests.call("bind", payload, len(payload)),
                (2, {"valid": False,
                     "error": "bound source and cards exceed compact validation request limit"}),
            )
            self.assertEqual(flow.bind_node(SYNTHETIC_DOCUMENT, drafts, "C", slices), bound)


class FlowBindSnapshotTests(unittest.TestCase):
    def test_bound_card_source_is_independent_of_caller_slices(self):
        """Keep nested input, returned source and validated bundle independent."""
        document = '\x60\x60\x60mermaid\nflowchart TD\nA[Read sample] --> B[Compare sample]\n\x60\x60\x60\n'
        drafts = flow.generate_drafts(document)
        slices = [task_slice("piece")]
        result = flow.bind_node(document, drafts, "A", slices)
        source = result["card_source"]
        cards = result["card_bundle"]
        original_source = copy.deepcopy(source)
        original_cards = copy.deepcopy(cards)

        slices[0]["inputs"].append("Later caller input")
        slices[0]["real_test"]["expected"] = "Later caller expectation"
        self.assertEqual(source, original_source)
        self.assertEqual(cards, original_cards)
        self.assertTrue(flow._TASKS.validate_cards(source, cards)["valid"])

        updated_caller = copy.deepcopy(slices)
        bound_slice = source["nodes"][0]["slices"][0]
        bound_slice["file_owners"]["work/piece.py"] = "Another owner"
        bound_slice["real_test"]["expected"] = "Later returned expectation"
        self.assertEqual(slices, updated_caller)
        self.assertEqual(cards, original_cards)
        self.assertTrue(flow._TASKS.validate_cards(original_source, cards)["valid"])


class FlowCardsOutputTests(unittest.TestCase):
    def test_standalone_closed_reader_reports_once(self):
        command = [sys.executable, "-I", "-S", "-B",
                   str(ROOT / "scripts/flow_cards_f930b1a6.py")]
        for mode, raw in (("drafts", SYNTHETIC_DOCUMENT.encode("utf-8")),
                          ("audit", b"{}"), ("--help", b"")):
            with self.subTest(mode=mode):
                read_fd, write_fd = os.pipe()
                os.close(read_fd)
                with (os.fdopen(write_fd, "wb", buffering=0) as pipe,
                      subprocess.Popen([*command, mode], cwd=ROOT, stdin=subprocess.PIPE,
                                       stdout=pipe, stderr=subprocess.PIPE) as process):
                    try:
                        _, errors = process.communicate(raw, timeout=15)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.communicate()
                        raise
                self.assertEqual(process.returncode, 1)
                self.assertEqual(errors.splitlines(), [b"flow card output unavailable"])

    def test_cli_reports_closed_binary_stdin_without_decoding(self):
        from types import SimpleNamespace

        for mode in ("drafts", "audit", "preview", "bind"):
            with self.subTest(mode=mode):
                buffer = io.BytesIO()
                buffer.close()
                with (
                    patch.object(sys, "stdin", SimpleNamespace(buffer=buffer)),
                    patch.object(sys, "stdout", io.StringIO()) as output,
                    patch.object(sys, "stderr", io.StringIO()) as errors,
                    patch.object(json, "loads", side_effect=AssertionError) as decode,
                    patch.object(flow, "parse_mermaid", side_effect=AssertionError) as parse,
                ):
                    self.assertEqual(flow.main([mode]), 2)
                self.assertEqual(output.getvalue(), '{"valid": false, "error": "unable to read stdin"}\n')
                self.assertEqual(errors.getvalue(), "")
                self.assertFalse(output.closed or errors.closed)
                decode.assert_not_called()
                parse.assert_not_called()

    def test_direct_script_reports_absent_stdin_without_decoding(self):
        script = str(ROOT / "scripts/flow_cards_f930b1a6.py")
        for mode in ("drafts", "audit", "preview", "bind"):
            with self.subTest(mode=mode):
                spec = importlib.util.spec_from_file_location("__main__", script)
                module = importlib.util.module_from_spec(spec)
                module.__spec__ = None  # Match a direct file launch.
                with (
                    patch.object(sys, "argv", [script, mode]),
                    patch.object(sys, "stdin", None),
                    patch.object(sys, "stdout", io.StringIO()) as output,
                    patch.object(sys, "stderr", io.StringIO()) as errors,
                    patch.object(json, "loads", side_effect=AssertionError) as decode,
                    self.assertRaises(SystemExit) as stopped,
                ):
                    spec.loader.exec_module(module)
                self.assertEqual(stopped.exception.code, 2)
                self.assertEqual(output.getvalue(), '{"valid": false, "error": "unable to read stdin"}\n')
                self.assertEqual(errors.getvalue(), "")
                self.assertFalse(output.closed)
                decode.assert_not_called()


    def test_absent_result_stdout_only_fails_for_direct_script(self):
        script = str(ROOT / "scripts/flow_cards_f930b1a6.py")
        cases = (("drafts", SYNTHETIC_DOCUMENT.encode("utf-8"), 0), ("audit", b"{}", 2))
        for mode, payload, borrowed_status in cases:
            for entry in ("direct", "imported", "runpy"):
                with self.subTest(mode=mode, entry=entry):
                    errors = io.StringIO()
                    with (io.TextIOWrapper(io.BytesIO(payload), encoding="utf-8") as source,
                          patch.object(sys, "argv", [script, mode]),
                          patch.object(sys, "stdin", source),
                          patch.object(sys, "stdout", None),
                          patch.object(sys, "stderr", errors)):
                        if entry == "imported":
                            status = flow.main([mode])
                        else:
                            with self.assertRaises(SystemExit) as caught:
                                if entry == "direct":
                                    spec = importlib.util.spec_from_file_location("__main__", script)
                                    module = importlib.util.module_from_spec(spec)
                                    module.__spec__ = None  # Match a direct file launch.
                                    spec.loader.exec_module(module)
                                else:
                                    runpy.run_path(script, run_name="__main__")
                            status = caught.exception.code
                    if entry == "direct":
                        self.assertEqual(status, 1)
                        self.assertEqual(errors.getvalue(), "flow card output unavailable\n")
                    else:
                        self.assertEqual(status, borrowed_status)
                        self.assertEqual(errors.getvalue(), "")
                    self.assertFalse(errors.closed)


    def test_caller_loader_without_module_spec_retains_standalone_input(self):
        import builtins

        script = ROOT / "scripts/flow_cards_f930b1a6.py"
        for builtin_metadata in (False, True):
            with self.subTest(builtin_metadata=builtin_metadata):
                caller_builtins = vars(builtins).copy()
                if not builtin_metadata:
                    caller_builtins.pop("__spec__", None)
                namespace = {
                    "__name__": "__main__", "__file__": str(script),
                    "__loader__": object(), "__builtins__": caller_builtins,
                }
                output, errors = io.StringIO(), io.StringIO()
                with (
                    patch.object(sys, "argv", [str(script), "preview"]),
                    patch.object(sys, "stdin", None),
                    patch.object(sys, "stdout", output),
                    patch.object(sys, "__stdout__", output),
                    patch.object(sys, "stderr", errors),
                    patch.object(output, "flush") as flushed,
                    patch.object(json, "loads", side_effect=AssertionError) as decode,
                    self.assertRaises(SystemExit) as stopped,
                ):
                    exec(compile(script.read_bytes(), str(script), "exec"), namespace)
                self.assertEqual(stopped.exception.code, 2)
                self.assertEqual(output.getvalue(), '{"valid": false, "error": "unable to read stdin"}\n')
                self.assertEqual(errors.getvalue(), "")
                self.assertNotIn("__spec__", namespace)
                self.assertFalse(output.closed or errors.closed)
                flushed.assert_called_once()
                decode.assert_not_called()

    def _stage_runpy_directory(self):
        directory = repo_temp.workspace(self)
        scripts = ROOT / "scripts"
        entry = scripts / "flow_cards_f930b1a6.py"
        (directory / "__main__.py").write_bytes(entry.read_bytes())
        for name in ("flow_schema_42d8e671.py", "task_cards_a61e2c97.py", "continuity_plan_64e9b1c2.py"):
            (directory / name).write_bytes((scripts / name).read_bytes())
        return directory

    def test_runpy_directory_keeps_caller_stream_custody(self):
        directory = self._stage_runpy_directory()
        output, errors = io.StringIO(), io.StringIO()
        with (
            patch.object(sys, "argv", [str(directory), "--help"]),
            patch.object(sys, "stdin", None),
            patch.object(sys, "stdout", output),
            patch.object(sys, "__stdout__", output),
            patch.object(sys, "stderr", errors),
            patch.object(output, "write", return_value=0) as written,
            patch.object(output, "close") as closed,
            patch.object(output, "flush") as flushed,
            self.assertRaises(SystemExit) as stopped,
        ):
            runpy.run_path(str(directory), run_name="__main__")
        self.assertEqual(stopped.exception.code, 1)
        self.assertEqual(errors.getvalue(), "flow card output unavailable\n")
        written.assert_called_once()
        closed.assert_not_called()
        flushed.assert_not_called()
        self.assertFalse(output.closed or errors.closed)

        with (
            patch.object(sys, "argv", [str(directory), "preview"]),
            patch.object(sys, "stdin", None),
            patch.object(sys, "stdout", output),
            patch.object(sys, "__stdout__", output),
            patch.object(json, "loads", side_effect=AssertionError) as decode,
            self.assertRaises(AttributeError),
        ):
            runpy.run_path(str(directory), run_name="__main__")
        decode.assert_not_called()
        self.assertEqual(output.getvalue(), "")

    def test_cpython_launcher_preserves_directory_and_module_stream_custody(self):
        from types import ModuleType

        directory = self._stage_runpy_directory()
        launches = ((directory, "__main__", False),
                    (ROOT / "scripts", "flow_cards_f930b1a6", True))
        for root, module, alter_argv in launches:
            for mode, short in (("--help", False), ("--help", True), ("preview", False)):
                with self.subTest(module=module, mode=mode, short=short):
                    output, errors = io.StringIO(), io.StringIO()
                    original_write = output.write
                    with (
                        patch.dict(sys.modules, {"__main__": ModuleType("__main__")}),
                        patch.object(sys, "path", [str(root), *sys.path]),
                        patch.object(sys, "argv", [str(root), mode]),
                        patch.object(sys, "stdin", None),
                        patch.object(sys, "stdout", output),
                        patch.object(sys, "__stdout__", output),
                        patch.object(sys, "stderr", errors),
                        patch.object(output, "write", return_value=0) if short else
                        patch.object(output, "write", wraps=original_write),
                        patch.object(output, "flush") as flushed,
                        patch.object(output, "close") as closed,
                        self.assertRaises(SystemExit) as stopped,
                    ):
                        runpy._run_module_as_main(module, alter_argv=alter_argv)
                    if short:
                        self.assertEqual(stopped.exception.code, 1)
                        self.assertEqual(errors.getvalue(), "flow card output unavailable\n")
                        closed.assert_called_once()
                        flushed.assert_not_called()
                    else:
                        expected = 2 if mode == "preview" else 0
                        self.assertEqual(stopped.exception.code, expected)
                        self.assertEqual(errors.getvalue(), "")
                        self.assertTrue(output.getvalue().startswith(
                            '{"valid": false, "error": "unable to read stdin"}' if expected else "usage:"))
                        closed.assert_not_called()
                        flushed.assert_called_once()

    def test_embedded_and_runpy_preserve_borrowed_streams(self):
        raw = SYNTHETIC_DOCUMENT.encode("utf-8")
        script = str(ROOT / "scripts/flow_cards_f930b1a6.py")
        for entry in ("imported", "runpy", "runpy_original_stdout"):
            for outcome in ("complete", "short", "zero", "exception"):
                with self.subTest(entry=entry, outcome=outcome):
                    source = io.TextIOWrapper(io.BytesIO(raw), encoding="utf-8")
                    output, errors = io.StringIO(), io.StringIO()
                    write = output.write

                    def deliver(text):
                        if outcome == "exception":
                            raise OSError("borrowed writer failed")
                        return write(text if outcome == "complete"
                                     else text[:3] if outcome == "short" else "")

                    with (patch.object(sys, "stdin", source),
                          patch.object(sys, "stdout", output),
                          patch.object(sys, "__stdout__",
                                       output if entry == "runpy_original_stdout" else sys.__stdout__),
                          patch.object(sys, "stderr", errors),
                          patch.object(sys, "argv", [script, "drafts"]),
                          patch.object(output, "write", side_effect=deliver) as written,
                          patch.object(output, "flush") as flushed,
                          patch.object(output, "close") as closed):
                        def call():
                            if entry == "imported":
                                return flow.main(["drafts"])
                            with self.assertRaises(SystemExit) as stop:
                                runpy.run_path(script, run_name="__main__")
                            return stop.exception.code

                        if outcome == "exception":
                            with self.assertRaisesRegex(OSError, "^borrowed writer failed$"):
                                call()
                        else:
                            self.assertEqual(call(), 0 if outcome == "complete" else 1)
                        written.assert_called_once()
                        flushed.assert_not_called()
                        closed.assert_not_called()
                    self.assertFalse(source.closed or output.closed or errors.closed)
                    if outcome == "complete":
                        self.assertIn("cards", json.loads(output.getvalue()))
                    expected_error = ("flow card output unavailable\n"
                                      if outcome in ("short", "zero") else "")
                    self.assertEqual(errors.getvalue(), expected_error)


    def test_embedded_uses_canonical_program_name_with_aliased_argv(self):
        program = "flow_cards_f930b1a6.py"
        for argv, expected in ((["--help"], 0), (["invalid-mode"], 2), ([], 2)):
            with self.subTest(argv=argv):
                with (
                    patch.object(sys, "argv", ["caller-flow-alias.py", *argv]),
                    patch.object(sys, "stdin", None),
                    patch.object(sys, "stdout", io.StringIO()) as output,
                    patch.object(sys, "stderr", io.StringIO()) as errors,
                    patch.object(json, "loads", side_effect=AssertionError) as decode,
                    self.assertRaises(SystemExit) as stop,
                ):
                    flow.main()
                self.assertEqual(stop.exception.code, expected)
                usage = output.getvalue() if expected == 0 else errors.getvalue()
                self.assertTrue(usage.startswith(f"usage: {program} "))
                self.assertNotIn("caller-flow-alias.py", usage)
                self.assertFalse(output.closed or errors.closed)
                if expected == 0:
                    self.assertEqual(errors.getvalue(), "")
                else:
                    self.assertEqual(output.getvalue(), "")
                    self.assertIn(f"{program}: error:", usage)
                decode.assert_not_called()

    def test_help_uses_stderr_when_stdout_is_none(self):
        script = str(ROOT / "scripts/flow_cards_f930b1a6.py")
        for entry in ("imported", "runpy"):
            with self.subTest(entry=entry):
                output, errors = io.StringIO(), io.StringIO()

                def invoke():
                    with self.assertRaises(SystemExit) as stop:
                        if entry == "imported":
                            flow.main(["--help"])
                        else:
                            runpy.run_path(script, run_name="__main__")
                    self.assertEqual(stop.exception.code, 0)

                with (patch.object(sys, "argv", [script, "--help"]),
                      patch.object(sys, "stderr", errors)):
                    with patch.object(sys, "stdout", output):
                        invoke()
                    self.assertEqual(errors.getvalue(), "")
                    with patch.object(sys, "stdout", None):
                        invoke()
                self.assertTrue(output.getvalue().startswith("usage:"))
                self.assertEqual(errors.getvalue(), output.getvalue())
                self.assertFalse(output.closed or errors.closed)


if __name__ == "__main__":
    unittest.main(verbosity=2)
