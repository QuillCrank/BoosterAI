from pathlib import Path
import re
import unittest

ROOT = Path(__file__).resolve().parents[1]
SKILL = ROOT / 'SKILL.md'
ALGORITHM = ROOT / 'references/operating-algorithm.md'
CONTINUITY = ROOT / 'references/records-and-continuity.md'

def sections(path):
    text = path.read_text(encoding='utf-8')
    headings = list(re.finditer(r'^(#{2,6}) (.+)$', text, re.M))
    result = {}
    for i, heading in enumerate(headings):
        end = next(
            (later.start() for later in headings[i + 1:] if len(later[1]) <= len(heading[1])),
            len(text),
        )
        name = heading[2]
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

    def test_interrupted_handoff_loads_only_named_reconciliation_sections(self):
        routing = SKILL.read_text(encoding='utf-8').split(
            '### Load only the applicable material\n', 1,
        )[1].split('\n## ', 1)[0]
        row, = re.findall(
            r'^\| Transfer work, reconcile interruption or verify delivery \| ([^|]+) \|$',
            routing, re.M,
        )
        self.assertIn('when attribution depends on the host', row)
        self.assertIn('load the union of their required sections once', routing)
        requested = re.findall(r'\*\*([^*]+)\*\*', row)
        self.assertEqual(requested, [
            'Handoff and reconciliation', 'Observe the selected interface', 'Reconcile the outgoing scope',
        ])

        handoff, observe, reconcile = requested
        continuity = sections(CONTINUITY)[handoff]
        host = sections(ROOT / 'references/host-adapter.md')
        host_context = host[observe] + host[reconcile]
        self.assertIn('Use supported host readback', continuity)
        self.assertIn('### Reconcile the outgoing scope\n', host_context)
        self.assertNotIn('## Keep execution with its owner\n', host_context)
        self.assertNotIn('## Codex quota checkpoint\n', host_context)
        self.assertNotIn('## Future scheduled requests and script operations\n', host_context)
        self.assertIn(
            'Keep dependent writes pending while necessary effects or ownership remain uncertain. '
            'Preserve STOP, refusals and unresolved records.',
            ' '.join(host[reconcile].split()),
        )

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
        self.assertIn('Before acting, load the union of their required sections once in dependency order', text)
        self.assertIn('Missing requirements stay mandatory', text)
        self.assertIn('](references/records-and-continuity.md) are conditional.', text)
        self.assertIn('Preserve STOP, denials, access boundaries and action-time approvals', text)
        self.assertIn('hold only the dependent action', text)
        self.assertIn('latest checkpoint', text)
        self.assertIn('write zero status records', text)
        self.assertNotIn('below 2,000', text)
        self.assertNotIn('account/rateLimits/read', text)
        self.assertIn('single current work list', records_text := CONTINUITY.read_text(encoding='utf-8'))
        self.assertIn('160 Unicode characters', records_text)

    def test_quota_is_loaded_for_applicable_codex_actions_not_todo_preview(self):
        text = SKILL.read_text(encoding='utf-8')
        rows = dict(re.findall(r'^\| ([^|]+) \| ([^|]+) \|$', text, re.M))
        preview = rows['Preview possible TODO repetition without writing']
        quota = rows['Codex work start, dispatch or safe step boundary']
        self.assertEqual(preview, '**Read-only TODO preview**.')
        self.assertEqual(quota, '**Codex quota checkpoint** in host integration.')
        self.assertNotIn('quota', sections(CONTINUITY)['Read-only TODO preview'].lower())
        host = sections(ROOT / 'references/host-adapter.md')
        checkpoint = host['Codex quota checkpoint']
        self.assertIn('Before beginning new work', checkpoint)
        self.assertIn('Repeat the check at a safe', checkpoint)
        self.assertIn('below 2,000', checkpoint)
        self.assertIn('Only the verified account-wide executor redeems resets', text)

    def test_specialist_sections_remain_distinct_and_keep_evidence_constraints(self):
        algorithm = sections(ALGORITHM)
        records = sections(CONTINUITY)
        self.assertIn('supported product entry point', algorithm['Real-test contract'])
        self.assertIn('real-target acceptance', algorithm['Execute and close a slice'])
        self.assertIn('Preserve STOP and denied/ambiguous effects', algorithm['Execute and close a slice'])
        skill = SKILL.read_text(encoding='utf-8')
        self.assertIn('**Choose an authorized host** before host selection', skill)
        self.assertIn('Choose an authorized host', sections(ROOT / 'references/host-adapter.md'))
        self.assertIn('for examples, first verified success or revisiting results', skill)
        self.assertIn('live ownership via supported readback', skill)
        self.assertIn('generalized approval wording or eligible local evaluation PRs', skill)
        for name in ('Observe the selected interface', 'Keep execution with its owner',
                     'Accept a native adapter only on observed effects'):
            self.assertIn('**' + name + '**', skill)
            self.assertIn(name, sections(ROOT / 'references/host-adapter.md'))
        self.assertIn('reconcile', algorithm['Algorithm format'].lower())
        quota = sections(ROOT / 'references/host-adapter.md')['Codex quota checkpoint']
        for required in ('account/rateLimits/read', '60 seconds', 'CHECKPOINT_REQUIRED',
                         'RESET_RECEIPT_UNVERIFIED', 'RESUME_ELIGIBLE', 'idempotencyKey'):
            self.assertIn(required, quota)
        self.assertIn('original SHA-256 digest', records['Authorization scope'])
        self.assertIn('active run/message IDs', records['Handoff and reconciliation'])
        self.assertIn('Message accepted, received, run started', records['Handoff and reconciliation'])

    def test_host_and_image_guidance_reaches_the_named_material(self):
        skill = SKILL.read_text(encoding='utf-8')
        host = sections(ROOT / 'references/host-adapter.md')
        self.assertIn('In host integration, read **Assess administrator privileges**', skill)
        self.assertIn('explicitly authorized elevation workflow', host['Assess administrator privileges'])
        self.assertIn('Scheduling: **Future scheduled requests and script operations**', skill)
        self.assertIn('applicable Dispatcher section', skill)
        self.assertIn('A future scheduler', host['Future scheduled requests and script operations'])
        self.assertIn('Manually schedule one Dispatcher card', host)
        self.assertIn('If an image is unreadable or its text is unclear, use [image reading]', skill)
        self.assertTrue((ROOT / 'references/image-reading-procedure.md').is_file())

    def test_moved_guidance_links_resolve_from_the_owning_reference(self):
        for parent, heading, sibling in (
            (ALGORITHM, 'Execute and close a slice', 'optional-harness.md'),
            (ROOT / 'references/independent-acceptance.md', 'Closeout and owned cleanup',
             'owned-cleanup.md'),
        ):
            with self.subTest(file=parent.name):
                body = sections(parent)[heading]
                self.assertIn(f']({sibling})', body)
                self.assertTrue((parent.parent / sibling).is_file())


if __name__ == '__main__':
    unittest.main()
