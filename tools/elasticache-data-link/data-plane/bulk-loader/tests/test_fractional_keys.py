"""A non-integer key column is read at real keys, never by integer ranges (review OR-6)."""
import decimal
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import bulk_loader as bl  # noqa: E402

D = decimal.Decimal
KEYS = [D(1), D('1.5'), D(2), D('2.5'), D(3), D(4)]


class Fake(bl.SourceAdapter):
    def page(self, table, pk, lo, hi, n):
        if isinstance(lo, bl.After):
            keys = [k for k in KEYS if k > lo.value and k <= hi]
        else:
            keys = [k for k in KEYS if lo <= k <= hi]
        return [{'id': k} for k in keys[:n]]


class FractionalKeyTest(unittest.TestCase):
    def test_types(self):
        self.assertFalse(bl.key_is_integer([{'name': 'ID', 'type': 'NUMBER', 'scale': None}], 'ID'))
        self.assertTrue(bl.key_is_integer([{'name': 'ID', 'type': 'NUMBER', 'scale': 0}], 'ID'))
        self.assertFalse(bl.key_is_integer([{'name': 'id', 'type': 'decimal', 'scale': 2}], 'id'))
        self.assertTrue(bl.key_is_integer([{'name': 'id', 'type': 'bigint'}], 'id'))
        self.assertTrue(bl.key_is_integer([{'name': 'id', 'type': 'uniqueidentifier'}], 'id'))
        self.assertTrue(bl.key_is_integer([], 'id'))

    def test_pages_continue_after_the_last_key(self):
        for batch in (1, 2, 3):
            rows = list(Fake().paged_rows('t', 'id', D(1), D(4), batch, True, integer=False))
            self.assertEqual([r['id'] for r in rows], KEYS, batch)
        # Integer mode continues at last + 1, so a page ending at 1 skips 1.5.
        rows = list(Fake().paged_rows('t', 'id', D(1), D(4), 1, True, integer=True))
        self.assertNotIn(D('1.5'), [r['id'] for r in rows])

    def test_restart_after_a_confirmed_key(self):
        self.assertEqual(bl._after(D(2), D(1), True, integer=False), bl.After(D(2)))
        self.assertEqual(bl._after(2, 1, True, integer=True), 3)


if __name__ == '__main__':
    unittest.main()
