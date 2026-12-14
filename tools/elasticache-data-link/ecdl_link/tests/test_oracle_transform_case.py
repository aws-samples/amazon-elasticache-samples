"""Oracle transform names are folded to upper case (review OR-2)."""
import json
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from ecdl_link.provision import _transforms_json  # noqa: E402

SPEC = {'orders': {'filter': {'field': 'status', 'op': '=', 'value': 'open'},
                   'computed': [{'name': 'total_x', 'expr': 'price * qty + 1e3 - .5E2'}],
                   'columns': ['id', 'status', 'total_x'], 'rename': {'status': 'state'}},
        'lines': {'denormalize': [{'parent_table': 'orders', 'join_field': 'order_id',
                                   'fields': ['customer', 'state'], 'prefix': 'ord_'}]}}


def spec(engine):
    res = {'source': {'engine': engine}, 'link': {'transforms': {'tables': SPEC}},
           'tables': [{'table': 'ORDERS'}, {'table': 'LINES'}]}
    return json.loads(_transforms_json(res))['tables']


class OracleTransformCaseTest(unittest.TestCase):
    def test_source_names_are_upper_case_and_link_names_kept(self):
        t = spec('oracle')
        self.assertEqual(sorted(t), ['LINES', 'ORDERS'])
        o = t['ORDERS']
        self.assertEqual(o['filter']['field'], 'STATUS')
        self.assertEqual(o['computed'], [{'name': 'total_x', 'expr': 'PRICE * QTY + 1e3 - .5E2'}])
        self.assertEqual(o['columns'], ['ID', 'STATUS', 'total_x'])
        self.assertEqual(o['rename'], {'STATUS': 'state'})
        d = t['LINES']['denormalize'][0]
        self.assertEqual((d['parent_table'], d['join_field'], d['fields'], d['parent_key_prefix']),
                         ('ORDERS', 'ORDER_ID', ['CUSTOMER', 'state'], 'ORDERS:'))

    def test_other_engines_are_unchanged(self):
        t = spec('postgresql')
        self.assertEqual(t['orders']['filter']['field'], 'status')
        self.assertEqual(t['orders']['computed'][0]['expr'], 'price * qty + 1e3 - .5E2')


if __name__ == '__main__':
    unittest.main()
