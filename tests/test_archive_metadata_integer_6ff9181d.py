"""Check fixed diagnostics for archive metadata integer decoding."""

from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import archive_sync


class ArchiveMetadataIntegerTests(unittest.TestCase):
    def test_digit_limit_is_fixed_and_sign_is_not_a_digit(self):
        limit = getattr(sys, 'get_int_max_str_digits', lambda: 0)()
        if not limit:
            self.skipTest('interpreter integer digit limit is disabled or unavailable')
        digits = b'1' * limit
        for sign in (b'', b'-'):
            with self.subTest(sign=sign):
                self.assertEqual(archive_sync._decode_metadata_json(sign + digits), int(sign + digits))
                with self.assertRaisesRegex(
                    ValueError, '^archive metadata JSON integer exceeds the supported digit limit$',
                ):
                    archive_sync._decode_metadata_json(sign + digits + b'1')

    def test_ascii_decimal_and_quoted_integer_remain_distinct(self):
        self.assertEqual(
            archive_sync._decode_metadata_json(b'{"integer":-17,"decimal":2.5,"quoted":"34"}'),
            {'integer': -17, 'decimal': 2.5, 'quoted': '34'},
        )


if __name__ == '__main__':
    unittest.main()
