"""Exercise the R05 preview via its ordinary project command."""

import hashlib
import json
from pathlib import Path
import subprocess
import sys
import unittest

from repo_temp import workspace


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "records_preview_86e2b407.py"


class RecordsPreviewTests(unittest.TestCase):
    def test_empty_option_name_redacts_its_attached_value(self):
        parent = workspace(self)
        command = [sys.executable, "-I", "-S", "-B", str(SCRIPT)]
        marker = "--=inert-preview-option"
        safe_error = b"error: unrecognized arguments: --="
        for position in (["--root", str(parent), marker],
                         [marker, "--root", str(parent)]):
            with self.subTest(position=position.index(marker)):
                result = subprocess.run(command + position, cwd=parent, capture_output=True)
                self.assertEqual(result.returncode, 2)
                self.assertEqual(result.stdout, b"")
                self.assertIn(safe_error, result.stderr)
                self.assertNotIn(marker.encode(), result.stderr)

        help_result = subprocess.run(command + [marker, "--help"], cwd=parent, capture_output=True)
        self.assertEqual(help_result.returncode, 0)
        self.assertIn(b"usage:", help_result.stdout)
        self.assertEqual(help_result.stderr, b"")

        literal = subprocess.run(command + ["--root", str(parent), "--", marker],
                                 cwd=parent, capture_output=True)
        self.assertEqual(literal.returncode, 2)
        self.assertIn(marker.encode(), literal.stderr)
        self.assertEqual(list(parent.iterdir()), [])

    def test_equals_bound_double_dash_names_the_literal_root(self):
        parent = workspace(self)
        root = parent / "--"
        root.mkdir()
        todo = root / "TODO.md"
        raw = b"## Build\n- [ ] Improve menu\n- [ ] Improve menu\n"
        todo.write_bytes(raw)
        opening = todo.stat()
        command = [sys.executable, "-I", "-S", "-B", str(SCRIPT)]
        absolute = subprocess.run(command + ["--root", str(root)], cwd=parent,
                                  check=True, capture_output=True)
        attached = subprocess.run(command + ["--root=--"], cwd=parent,
                                  check=True, capture_output=True)

        self.assertEqual(attached.stderr, b"")
        self.assertEqual(attached.stdout, absolute.stdout)
        self.assertEqual(json.loads(attached.stdout), {
            "candidates": [{"reference_line": 2, "repeated_lines": [3]}],
            "eligible_for_automatic_removal": False,
            "file": "TODO.md",
            "sha256": hashlib.sha256(raw).hexdigest(),
            "status": "REVIEW_ONLY",
            "writes": 0,
        })
        self.assertEqual(todo.read_bytes(), raw)
        current = todo.stat()
        self.assertEqual((current.st_dev, current.st_ino, current.st_mtime_ns),
                         (opening.st_dev, opening.st_ino, opening.st_mtime_ns))
        self.assertEqual(list(root.iterdir()), [todo])
        self.assertEqual(list(parent.iterdir()), [root])

    def run_preview(self, text):
        root = workspace(self)
        todo = root / "TODO.md"
        evidence = root / "VALIDATION.md"
        raw = text.encode("utf-8-sig")
        todo.write_bytes(raw)
        evidence.write_bytes(b"Original evidence")
        opening = {path: (path.stat().st_ino, path.stat().st_mtime_ns) for path in (todo, evidence)}
        result = subprocess.run(
            [sys.executable, "-I", "-S", "-B", str(SCRIPT), "--root", str(root)],
            check=True, capture_output=True, text=True,
        )
        self.assertEqual(result.stderr, "")
        report = json.loads(result.stdout)
        self.assertEqual(report["sha256"], hashlib.sha256(raw).hexdigest())
        self.assertEqual(report["writes"], 0)
        self.assertFalse(report["eligible_for_automatic_removal"])
        self.assertEqual(todo.read_bytes(), raw)
        self.assertEqual(evidence.read_bytes(), b"Original evidence")
        for path, identity in opening.items():
            self.assertEqual((path.stat().st_ino, path.stat().st_mtime_ns), identity)
        self.assertEqual(sorted(p.name for p in root.iterdir()), ["TODO.md", "VALIDATION.md"])
        return report

    def test_reports_exact_repetition_only_in_same_heading_occurrence(self):
        report = self.run_preview(
            "# Todo\r\n## Build\r\n- [ ] Improve menu\r\n- [ ] Improve menu\r\n"
            "- [ ] Improve menus\r\n## Build\r\n- [ ] Improve menu\r\n"
        )
        self.assertEqual(report["status"], "REVIEW_ONLY")
        self.assertEqual(report["candidates"], [{"reference_line": 3, "repeated_lines": [4]}])

    def test_unindented_thematic_breaks_bound_standalone_tasks(self):
        for rule in ("---", "***", "_ _ _"):
            with self.subTest(rule=rule):
                report = self.run_preview(
                    f"# Todo\n## Build\n{rule}\n"
                    f"- [ ] Improve menu\n- [ ] Improve menu\n{rule}\n"
                    f"\n## Evidence\n{rule}\n"
                    f"- [ ] Improve menu\n- [ ] Improve menu\n{rule}\n"
                )
                self.assertEqual(report["status"], "REVIEW_ONLY")
                self.assertEqual(report["candidates"], [{"reference_line": 4, "repeated_lines": [5]}])

        report = self.run_preview(
            "## Build\n- [ ] Improve menu\n- [ ] Improve menu\n  ***\n"
        )
        self.assertEqual(report["candidates"], [])

    def test_separates_indented_heading_occurrences(self):
        for indent in (1, 2, 3):
            with self.subTest(indent=indent):
                heading = " " * indent + "## Build"
                report = self.run_preview(
                    "# Todo\n## Build\n\n- [ ] Improve menu\n- [ ] Tune layout\n\nBuild notes.\n\n"
                    f"{heading}\n- [ ] Improve menu\n- [ ] Improve menu\n"
                )
                self.assertEqual(report["status"], "REVIEW_ONLY")
                self.assertEqual(report["candidates"], [{"reference_line": 10, "repeated_lines": [11]}])

    def test_protects_indented_sections_and_keeps_four_space_code(self):
        report = self.run_preview(
            "# Todo\n## Build\n\n  ## Evidence\n   ### Details\n\n"
            "- [ ] Improve menu\n- [ ] Improve menu\n\n"
            "## Build\n\n    ## Evidence\n\n- [ ] Improve menu\n- [ ] Improve menu\n"
        )
        self.assertEqual(report["status"], "REVIEW_ONLY")
        self.assertEqual(report["candidates"], [{"reference_line": 14, "repeated_lines": [15]}])

    def test_nested_heading_does_not_end_protected_section(self):
        report = self.run_preview(
            "# Todo\n## Evidence\n\n- [ ] Update shell\n\n  ## Build\n\n"
            "- [ ] Improve menu\n- [ ] Improve menu\n"
        )
        self.assertEqual(report["status"], "REVIEW_ONLY")
        self.assertEqual(report["candidates"], [])

    def test_protects_proof_completed_work_and_examples(self):
        report = self.run_preview(
            "# Todo\n## Work\n\n- [ ] Use Q42\n- [ ] Use Q42\n- [ ] Use mN83\n- [ ] Use mN83\n\n"
            "- [x] Update shell\n- [x] Update shell\n\n"
            "- [ ] Update menus\n\n  Evidence belongs to this item.\n\n- [ ] Update menus\n\n"
            "```md\n- [ ] Update shell\n- [ ] Update shell\n```\n\n"
            "## Historic decisions\n\n- [ ] Update flags\n- [ ] Update flags\n"
        )
        self.assertEqual(report["candidates"], [])

    def test_protects_tab_separated_heading(self):
        report = self.run_preview(
            "# Todo\n## Build\n\n##\tEvidence\n\n- [ ] Improve menu\n- [ ] Improve menu\n"
        )
        self.assertEqual(report["status"], "REVIEW_ONLY")
        self.assertEqual(report["candidates"], [])

    def test_empty_heading_separates_occurrences(self):
        for heading in ("##", "## \t", "## ###"):
            with self.subTest(heading=heading):
                report = self.run_preview(
                    "# Todo\n## Build\n\n- [ ] Improve menu\n- [ ] Tune layout\n\n"
                    f"{heading}\n\n- [ ] Improve menu\n"
                )
                self.assertEqual(report["status"], "REVIEW_ONLY")
                self.assertEqual(report["candidates"], [])

    def test_ordered_marker_has_to_start_at_one_to_interrupt_paragraph(self):
        report = self.run_preview(
            "# Todo\n## Build\n\nLead-in paragraph.\n2. Literal paragraph continuation.\n"
            "   ## Evidence\n\n- [ ] Improve menu\n- [ ] Improve menu\n"
        )
        self.assertEqual(report["status"], "REVIEW_ONLY")
        self.assertEqual(report["candidates"], [])

        for item in ("1. Ordered item.", "\n2. Ordered item."):
            with self.subTest(item=item):
                report = self.run_preview(
                    f"# Todo\n## Evidence\n\nLead-in paragraph.\n{item}\n"
                    "   ## Build\n\n- [ ] Improve menu\n- [ ] Improve menu\n"
                )
                self.assertEqual(report["status"], "REVIEW_ONLY")
                self.assertEqual(report["candidates"], [])

    def test_inline_paragraph_prefixes_preserve_heading_boundaries(self):
        for lead in ("*Lead-in paragraph.*", "[Lead-in](https://example.org) paragraph.",
                     "(Lead-in paragraph.)", "Lead-in paragraph."):
            with self.subTest(lead=lead):
                report = self.run_preview(
                    f"# Todo\n## Build\n\n{lead}\n2. Literal paragraph continuation.\n"
                    "   ## Evidence\n\n- [ ] Improve menu\n- [ ] Improve menu\n"
                )
                self.assertEqual(report["status"], "REVIEW_ONLY")
                self.assertEqual(report["candidates"], [])

                report = self.run_preview(
                    "# Todo\n## Build\n\n- [ ] Improve menu\n- [ ] Tune layout\n\n"
                    f"{lead}\n2. Literal paragraph continuation.\n   ## Another\n\n"
                    "- [ ] Improve menu\n- [ ] Improve menu\n"
                )
                self.assertEqual(report["status"], "REVIEW_ONLY")
                self.assertEqual(report["candidates"], [{"reference_line": 11, "repeated_lines": [12]}])

    def test_block_boundaries_allow_ordered_list_after_punctuation(self):
        for block in ("***", "> ## Quoted heading", "    Literal code.", "[ref]: /target"):
            with self.subTest(block=block):
                report = self.run_preview(
                    f"# Todo\n## Evidence\n\n{block}\n2. Ordered item.\n"
                    "   ## Build\n\n- [ ] Improve menu\n- [ ] Improve menu\n"
                )
                self.assertEqual(report["status"], "REVIEW_ONLY")
                self.assertEqual(report["candidates"], [])

    def test_empty_markers_only_start_a_list_at_a_block_boundary(self):
        for marker in ("+", "*", "2."):
            with self.subTest(marker=marker):
                report = self.run_preview(
                    f"# Todo\n## Evidence\n\n{marker}\n2. Ordered item.\n"
                    "   ## Build\n\n- [ ] Improve menu\n- [ ] Improve menu\n"
                )
                self.assertEqual(report["status"], "REVIEW_ONLY")
                self.assertEqual(report["candidates"], [])

                report = self.run_preview(
                    f"# Todo\n## Build\n\nLead.\n{marker}\n2. Literal.\n"
                    "   ## Evidence\n\n- [ ] Improve menu\n- [ ] Improve menu\n"
                )
                self.assertEqual(report["status"], "REVIEW_ONLY")
                self.assertEqual(report["candidates"], [])

    def test_reference_definition_does_not_interrupt_a_paragraph(self):
        report = self.run_preview(
            "# Todo\n## Build\n\nLead.\n[ref]: /target\n2. Literal.\n"
            "   ## Evidence\n\n- [ ] Improve menu\n- [ ] Improve menu\n"
        )
        self.assertEqual(report["status"], "REVIEW_ONLY")
        self.assertEqual(report["candidates"], [])

    def test_empty_item_ends_after_two_initial_blank_lines(self):
        for marker, indent in (("+", "  "), ("*", "  "), ("2.", "   ")):
            for gap in ("", "\n"):
                with self.subTest(marker=marker, gap=gap):
                    report = self.run_preview(
                        f"# Todo\n## Evidence\n\n{marker}\n{gap}{indent}## Build\n\n"
                        "- [ ] Improve menu\n- [ ] Improve menu\n"
                    )
                    self.assertEqual(report["status"], "REVIEW_ONLY")
                    self.assertEqual(report["candidates"], [])

            for gap in ("\n\n", " \n\t\n"):
                with self.subTest(marker=marker, gap=gap):
                    report = self.run_preview(
                        f"# Todo\n## Build\n\n{marker}\n{gap}{indent}## Evidence\n\n"
                        "- [ ] Improve menu\n- [ ] Improve menu\n"
                    )
                    self.assertEqual(report["status"], "REVIEW_ONLY")
                    self.assertEqual(report["candidates"], [])

    def test_later_blank_lines_keep_existing_list_content_nested(self):
        for item in ("+\n\n  Item body.", "- [ ] Update shell"):
            with self.subTest(item=item):
                report = self.run_preview(
                    f"# Todo\n## Evidence\n\n{item}\n\n\n  ## Build\n\n"
                    "- [ ] Improve menu\n- [ ] Improve menu\n"
                )
                self.assertEqual(report["status"], "REVIEW_ONLY")
                self.assertEqual(report["candidates"], [])

    def test_protects_setext_headings_at_both_levels(self):
        for title in ("Evidence\n--------", "Build\nEvidence\n===", "  Evidence\nNotes\n   -\t",
                      "Notes\n    Evidence\n---"):
            with self.subTest(title=title):
                report = self.run_preview(
                    f"# Todo\n## Build\n\n{title}\n\n- [ ] Improve menu\n- [ ] Improve menu\n"
                )
                self.assertEqual(report["status"], "REVIEW_ONLY")
                self.assertEqual(report["candidates"], [])

    def test_setext_headings_separate_repeats_and_respect_heading_levels(self):
        report = self.run_preview(
            "# Todo\n## Build\n\n- [ ] Improve menu\n\nOther work\n----------\n\n"
            "- [ ] Improve menu\n- [ ] Improve menu\n"
        )
        self.assertEqual(report["candidates"], [{"reference_line": 9, "repeated_lines": [10]}])

        report = self.run_preview(
            "# Todo\n## Evidence\n\nBuild\n====\n- [ ] Improve menu\n- [ ] Improve menu\n"
        )
        self.assertEqual(report["candidates"], [{"reference_line": 6, "repeated_lines": [7]}])

        report = self.run_preview("# Evidence\n\nBuild\n-----\n\n- [ ] Improve menu\n- [ ] Improve menu\n")
        self.assertEqual(report["candidates"], [])

    def test_setext_requires_paragraph_instead_of_thematic_break_or_block(self):
        for block in ("Evidence\n\n--------", "Evidence\n- - -", "    Evidence\n--------",
                      "> Evidence\n--------", "- Evidence\n--------", "-\tEvidence\n--------",
                      "~~~md\nEvidence\n----\n~~~"):
            with self.subTest(block=block):
                report = self.run_preview(
                    f"# Todo\n## Build\n\n{block}\n\n- [ ] Improve menu\n- [ ] Improve menu\n"
                )
                first_row = 6 + block.count("\n")
                self.assertEqual(report["candidates"],
                                 [{"reference_line": first_row, "repeated_lines": [first_row + 1]}])

    def test_container_text_cannot_open_an_unprotected_top_level_setext_heading(self):
        for block in ("- Update shell\n  Build\n  =====", "> Quoted note.\nBuild\n====",
                      "- List note.\nBuild\n====", "-\tList note.\nBuild\n===="):
            with self.subTest(block=block):
                report = self.run_preview(
                    f"# Todo\n## Evidence\n\n{block}\n\n- [ ] Improve menu\n- [ ] Improve menu\n"
                )
                self.assertEqual(report["status"], "REVIEW_ONLY")
                self.assertEqual(report["candidates"], [])

    def test_setext_can_follow_non_paragraph_container_blocks(self):
        for block in ("> ## Quoted heading", "- ## List heading", "> ---", "> ~~~\n> Code.\n> ~~~"):
            with self.subTest(block=block):
                report = self.run_preview(
                    f"# Todo\n## Build\n\n{block}\nEvidence\n-----\n\n"
                    "- [ ] Improve menu\n- [ ] Improve menu\n"
                )
                self.assertEqual(report["status"], "REVIEW_ONLY")
                self.assertEqual(report["candidates"], [])

    def test_cr_and_mixed_line_endings_preserve_candidate_line_numbers(self):
        lf = (
            "# Todo\n## Build\n- [ ] Improve menu\n- [ ] Improve menu\n\n"
            "## Evidence\n- [ ] Improve menu\n- [ ] Improve menu\n"
        )
        mixed = (
            "# Todo\r\n## Build\r- [ ] Improve menu\n- [ ] Improve menu\r\r\n"
            "## Evidence\n- [ ] Improve menu\r- [ ] Improve menu\r\n"
        )
        for text in (lf.replace("\n", "\r"), mixed):
            with self.subTest(text=text):
                report = self.run_preview(text)
                self.assertEqual(report["status"], "REVIEW_ONLY")
                self.assertEqual(report["candidates"], [{"reference_line": 3, "repeated_lines": [4]}])

    def test_crlf_nested_quoted_headings_keep_real_sections(self):
        report = self.run_preview(
            "# Todo\r\n## Build\r\n> > ## Evidence\r\n"
            "> > - [ ] Improve menu\r\n> > - [ ] Improve menu\r\n"
            "> Quoted note.\r\n\r\n"
            "- [ ] Improve menu\r\n- [ ] Improve menu\r\n\r\n"
            "## Evidence\r\n> > ## Build\r\n"
            "> > - [ ] Improve menu\r\n> > - [ ] Improve menu\r\n\r\n"
            "- [ ] Improve menu\r\n- [ ] Improve menu\r\n"
        )
        self.assertEqual(report["status"], "REVIEW_ONLY")
        self.assertEqual(report["candidates"], [{"reference_line": 8, "repeated_lines": [9]}])

    def test_quoted_paragraphs_keep_protection_across_unmarked_continuation(self):
        for quote in (">\tQuoted prose.", "> > Quoted prose.", "> > Quoted prose.\n> ====",
                      "> Quoted prose.\n> [ref]: /target",
                      "> Quoted prose.\nMarkerless continuation.\n> [ref]: /target"):
            with self.subTest(quote=quote):
                report = self.run_preview(
                    f"# Todo\n## Evidence\n\n{quote}\nBuild\n====\n\n"
                    "- [ ] Improve menu\n- [ ] Improve menu\n"
                )
                self.assertEqual(report["status"], "REVIEW_ONLY")
                self.assertEqual(report["candidates"], [])

        report = self.run_preview(
            "# Todo\n## Evidence\n\n>> Quoted prose.\n\nBuild\n====\n\n"
            "- [ ] Improve menu\n- [ ] Improve menu\n"
        )
        self.assertEqual(report["candidates"], [{"reference_line": 9, "repeated_lines": [10]}])

    def test_quoted_nonparagraph_blocks_allow_top_level_setext(self):
        for quote in ("> > ## Quoted heading", "> > ---", ">\t>\t## Quoted heading",
                      "> Heading\n> ====", "> Heading\n> ----",
                      ">\t\tQuoted code.", "> > ~~~\n> > Code.\n> > ~~~",
                      "> ~~~\n> > Literal.\n> ~~~", "> ~~~\n> Unclosed code."):
            with self.subTest(quote=quote):
                report = self.run_preview(
                    f"# Todo\n## Build\n\n{quote}\nEvidence\n--------\n\n"
                    "- [ ] Improve menu\n- [ ] Improve menu\n"
                )
                self.assertEqual(report["status"], "REVIEW_ONLY")
                self.assertEqual(report["candidates"], [])

    def test_quoted_reference_opening_allows_lazy_text(self):
        for quote in ("> [ref]: /target", "> > [ref]: /target", "> >\n> > [ref]: /target",
                      "> [ref]: /target\n> ====="):
            with self.subTest(quote=quote):
                report = self.run_preview(
                    f"# Todo\n## Evidence\n\n{quote}\nBuild\n=====\n\n"
                    "- [ ] Improve menu\n- [ ] Improve menu\n"
                )
                self.assertEqual(report["status"], "REVIEW_ONLY")
                self.assertEqual(report["candidates"], [])

        for quote in ("> [ref]: /target", "> > [ref]: /target"):
            with self.subTest(quote=quote):
                report = self.run_preview(
                    f"# Todo\n## Build\n\n{quote}\nEvidence\n------\n\n"
                    "- [ ] Improve menu\n- [ ] Improve menu\n"
                )
                self.assertEqual(report["status"], "REVIEW_ONLY")
                self.assertEqual(report["candidates"], [{"reference_line": 8, "repeated_lines": [9]}])

    def test_quoted_reference_context_resets_at_blank_or_completed_heading(self):
        for quote, first_row in (("> > [ref]: /target\n>", 9), ("> [ref]: /target\n", 9),
                                 ("> [ref]: /target\n> Quote heading\n> =====", 10)):
            with self.subTest(quote=quote):
                report = self.run_preview(
                    f"# Todo\n## Evidence\n\n{quote}\nBuild\n=====\n\n"
                    "- [ ] Improve menu\n- [ ] Improve menu\n"
                )
                self.assertEqual(report["status"], "REVIEW_ONLY")
                self.assertEqual(report["candidates"],
                                 [{"reference_line": first_row, "repeated_lines": [first_row + 1]}])

    def test_quoted_reference_grammar_keeps_valid_definitions_out_of_setext_text(self):
        definitions = (
            ("[ref]: /target", "---"),
            ("[ref]: /target", '"Title"', "====="),
            ("[ref]:", "/target", "====="),
            ("[A ref]:", "<my url>", "'Title'", "====="),
            ("[ref]: my_(url) 'Title'", "-----"),
            ("[ref]: /target 'a long", "title'", "====="),
        )
        for depth in (1, 2, 3):
            for lines in definitions:
                with self.subTest(depth=depth, lines=lines):
                    quote = "\n".join("> " * depth + line for line in lines)
                    report = self.run_preview(
                        f"# Todo\n## Evidence\n\n{quote}\nBuild\n=====\n\n"
                        "- [ ] Improve menu\n- [ ] Improve menu\n"
                    )
                    self.assertEqual(report["status"], "REVIEW_ONLY")
                    self.assertEqual(report["candidates"], [])

    def test_malformed_quoted_references_supply_visible_setext_text(self):
        definitions = (
            ("[ref]: /a b", "====="),
            ("[ref]: /target 'Title' extra", "====="),
            ("[ref]: /target", '"Title" extra', "====="),
            ("[ref]: <my <url>>", "====="),
        )
        for depth in (1, 2, 3):
            for lines in definitions:
                with self.subTest(depth=depth, lines=lines):
                    quote = "\n".join("> " * depth + line for line in lines)
                    report = self.run_preview(
                        f"# Todo\n## Evidence\n\n{quote}\nBuild\n=====\n\n"
                        "- [ ] Improve menu\n- [ ] Improve menu\n"
                    )
                    first_row = len(lines) + 7
                    self.assertEqual(report["status"], "REVIEW_ONLY")
                    self.assertEqual(report["candidates"],
                                     [{"reference_line": first_row, "repeated_lines": [first_row + 1]}])

    def test_ambiguous_quoted_list_declines_deciding_a_setext_boundary(self):
        report = self.run_preview(
            "# Todo\n## Evidence\n\n> - Quoted list item.\nBuild\n====\n\n"
            "- [ ] Improve menu\n- [ ] Improve menu\n"
        )
        self.assertEqual(report["status"], "UNSUPPORTED_MARKUP")
        self.assertEqual(report["candidates"], [])

    def test_declines_markup_without_claiming_it_was_reviewed(self):
        report = self.run_preview("# Todo\n<!--\n- [ ] Add menu\n- [ ] Add menu\n-->\n")
        self.assertEqual(report["status"], "UNSUPPORTED_MARKUP")
        self.assertEqual(report["candidates"], [])
