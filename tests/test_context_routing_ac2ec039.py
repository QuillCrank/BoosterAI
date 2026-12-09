from pathlib import Path
import re
import unittest

ROOT = Path(__file__).resolve().parents[1]
SKILL = ROOT / 'SKILL.md'
ALGORITHM = ROOT / 'references/operating-algorithm.md'
CONTINUITY = ROOT / 'references/records-and-continuity.md'

def sections(path):
    text = path.read_text(encoding='utf-8')
    headings = list(re.finditer(r'^## (.+)$', text, re.M))
    result = {}
    for i, heading in enumerate(headings):
        end = headings[i + 1].start() if i + 1 < len(headings) else len(text)
        name = heading[1]
        if name in result:
            raise ValueError(f'Duplicate heading: {name}')
        result[name] = text[heading.start():end]
    return result

class ContextRoutingTests(unittest.TestCase):
    def test_each_named_section_resolves_to_one_canonical_source(self):
        text = SKILL.read_text(encoding='utf-8')
        start = text.split('### Load only the applicable material\n', 1)[1]
        table = [line for line in start.splitlines() if line.startswith('| ')][2:]
        expected = (
            (ALGORITHM, ('Algorithm format', 'Dynamic revisions', 'Real-test contract')),
            (ALGORITHM, ('Source-derived control-flow drafts', 'Source-complete task cards')),
            (ALGORITHM, ('Optional machine-readable plan', 'Optional cooperative continuity helpers')),
            (CONTINUITY, ('Handoff and reconciliation',)),
            (CONTINUITY, ('Read-only TODO preview',)),
            (CONTINUITY, ('Current work and closure',)),
            (CONTINUITY, ('Current work and closure',)),
            (ROOT / 'references/host-adapter.md', ('Codex quota checkpoint',)),
            (CONTINUITY, ('Authorization scope',)),
            (CONTINUITY, ('Deferral and context recovery',)),
        )
        self.assertEqual(len(table), len(expected))
        for row, (path, names) in zip(table, expected, strict=True):
            self.assertEqual(tuple(re.findall(r'\*\*([^*]+)\*\*', row.partition(' and the host integration')[0])), names)
            for name in names:
                self.assertTrue(sections(path)[name].startswith(f'## {name}\n'))

    def test_matching_todo_actions_keep_preview_separate_and_combine_sections(self):
        text = SKILL.read_text(encoding='utf-8')
        routing = text.split('### Load only the applicable material\n', 1)[1]
        self.assertIn('load the union of their required sections once', routing)
        rows = dict(
            re.findall(r'^\| ([^|]+) \| \*\*([^*]+)\*\*\. \|$', routing, re.M)
        )
        actions = (
            'Preview possible TODO repetition without writing',
            'Update an existing TODO entry',
            'Close a TODO after real acceptance',
        )
        selected = [rows[action] for action in actions]
        self.assertEqual(selected, [
            'Read-only TODO preview', 'Current work and closure', 'Current work and closure',
        ])
        self.assertEqual(list(dict.fromkeys(selected)), [
            'Read-only TODO preview', 'Current work and closure',
        ])

        records = sections(CONTINUITY)
        preview = records[selected[0]]
        changes = records[selected[1]]
        self.assertIn('without writing a report or changing any record', preview)
        self.assertIn('Preserve decisions and acceptance evidence', preview)
        self.assertNotIn('records_preview_86e2b407.py', changes)
        self.assertIn('[Read-only TODO preview](#read-only-todo-preview)', changes)
        self.assertIn('160 Unicode characters', changes)
        self.assertIn('200 Unicode characters', changes)
        self.assertIn('exactly one primary Markdown link', changes)
        self.assertIn('zero record writes', changes)

    def test_status_does_not_load_whole_startup_references(self):
        text = SKILL.read_text(encoding='utf-8')
        self.assertIn('status-only turn with no selected or changed slice', text)
        self.assertIn('All other applicable rules and conditional references below still apply', text)
        self.assertIn('Preserve STOP, denials, access boundaries and action-time approvals', text)
        self.assertIn('hold only the dependent action', text)
        self.assertIn('latest checkpoint', text)
        self.assertIn('write zero status records', text)
        self.assertIn('below 2,000', text)
        self.assertIn('single current work list', records_text := CONTINUITY.read_text(encoding='utf-8'))
        self.assertIn('160 Unicode characters', records_text)
        self.assertIn('a missing requirement cannot be treated as optional', text)

    def test_specialist_sections_remain_distinct_and_keep_evidence_constraints(self):
        algorithm = sections(ALGORITHM)
        records = sections(CONTINUITY)
        self.assertIn('supported product entry point', algorithm['Real-test contract'])
        self.assertIn('reconcile', algorithm['Algorithm format'].lower())
        quota = sections(ROOT / 'references/host-adapter.md')['Codex quota checkpoint']
        for required in ('account/rateLimits/read', '60 seconds', 'CHECKPOINT_REQUIRED',
                         'RESET_RECEIPT_UNVERIFIED', 'RESUME_ELIGIBLE', 'idempotencyKey'):
            self.assertIn(required, quota)
        self.assertIn('original SHA-256 digest', records['Authorization scope'])
        self.assertIn('active run/message IDs', records['Handoff and reconciliation'])
        self.assertIn('Message accepted, received, run started', records['Handoff and reconciliation'])

if __name__ == '__main__':
    unittest.main()
