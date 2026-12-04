"""Check the sanitized archive summary's UTF-8 digest contract."""

import hashlib
import importlib.util
from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    'archive_summary_encoding_target', ROOT / 'scripts' / 'archive_profile.py',
)
archive_profile = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(archive_profile)


class ArchiveSummaryEncodingTests(unittest.TestCase):
    # Supply an ordinary in-memory profile and record. The archive catalog and
    # the example named by the record are outside the unit test.
    schema = {
        '$defs': {'entry': {'type': 'object', 'properties': {
            'evidence_basis': {'type': 'string'},
            'test_summary': {'type': 'string'},
            'evidence_sha256': {'type': 'string'},
        }}},
    }
    entry = {
        'name': 'fixture-summary',
        'categories': ['testing'],
        'categoryAliases': [],
        'tags': ['unit-test'],
        'keywords': ['unit-test'],
        'code_sha256': 'a' * 64,
        'evidence_sha256': 'b' * 64,
        'evidence_basis': 'sanitized-summary-sha256',
        'programmingLanguage': 'Python',
        'revision': 1,
        'code': 'solutions/testing/fixture-summary/revisions/0001/fixture-summary-3a48e492.py',
    }

    def test_unpaired_surrogates_have_one_fixed_value_error(self):
        for surrogate in ('\ud800', '\udfff'):
            entry = dict(self.entry, test_summary='Proof ' + surrogate)
            with self.subTest(surrogate=ord(surrogate)):
                with self.assertRaises(ValueError) as failure:
                    archive_profile.validate_entry(entry, self.schema)
                self.assertIs(type(failure.exception), ValueError)
                self.assertEqual(str(failure.exception), 'invalid archive evidence summary UTF-8')

    def test_supplementary_unicode_uses_the_exact_utf8_digest(self):
        summary = 'Archive proof \U0001f642'
        entry = dict(self.entry, test_summary=summary,
                     evidence_sha256=hashlib.sha256(summary.encode('utf-8')).hexdigest())
        self.assertTrue(archive_profile.validate_entry(entry, self.schema))
        entry['evidence_sha256'] = '0' * 64
        with self.assertRaisesRegex(ValueError, '^sanitized evidence summary hash mismatch$'):
            archive_profile.validate_entry(entry, self.schema)


if __name__ == '__main__':
    unittest.main()
