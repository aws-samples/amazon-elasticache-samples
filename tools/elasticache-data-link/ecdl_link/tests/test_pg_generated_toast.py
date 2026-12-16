"""PostgreSQL generated columns (review PG-1) and large values in filtered tables (PG-2)."""
import os
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, 'data-plane', 'bulk-loader'))

import cdc_values  # noqa: E402
from ecdl_link.preflight import (  # noqa: E402
    BLOCK, WARN, generated_column_findings, replica_identity_findings)


def catalogue(columns, ident='d', toastable=(), pk=('id',)):
    return {'engine': 'postgresql', 'listed': True, 'namespace': 'public', 'tables': [
        {'table': 'orders', 'primary_key': list(pk), 'replica_identity': ident,
         'toastable_columns': list(toastable), 'columns': columns}]}


def doc(spec=None, mode='initial_load_and_cdc', table='orders'):
    d = {'name': 'pg1', 'mode': mode, 'tables': [table]}
    if spec is not None:
        d['transforms'] = {'tables': {'orders': spec}}
    return d


COLS = [{'name': 'id', 'type': 'bigint'}, {'name': 'price', 'type': 'numeric'},
        {'name': 'qty', 'type': 'integer'},
        {'name': 'total', 'type': 'numeric', 'generated': True}]


class GeneratedColumnTest(unittest.TestCase):
    def test_the_loader_leaves_a_generated_column_out(self):
        enc = cdc_values.row_encoder('postgresql', [
            {'name': 'id', 'type': 'bigint'},
            {'name': 'total', 'type': 'numeric', 'scale': 2, 'generated': True}])
        self.assertEqual(enc({'id': 1, 'total': 12}), {'id': '1'})
        self.assertEqual(enc({'id': 2, 'total': None}), {'id': '2'})

    def test_a_generated_column_is_named_in_a_warning(self):
        out = generated_column_findings(doc(), catalogue(COLS))
        self.assertEqual([f.level for f in out], [WARN])
        self.assertIn('total', out[0].message)

    def test_a_transform_reading_it_is_blocked(self):
        for spec, reader in (({'filter': {'field': 'total', 'op': '>', 'value': '1'}}, 'the filter'),
                             ({'columns': ['id', 'total']}, 'columns'),
                             ({'rename': {'total': 't'}}, 'rename'),
                             ({'computed': [{'name': 'x', 'expr': 'total * 2'}]}, "computed field 'x'")):
            out = generated_column_findings(doc(spec), catalogue(COLS))
            self.assertEqual([f.level for f in out], [BLOCK], spec)
            self.assertIn(reader, out[0].message)

    def test_schema_qualified_table_and_one_time_load(self):
        out = generated_column_findings(doc(table='public.orders'), catalogue(COLS))
        self.assertEqual(len(out), 1)
        self.assertEqual(generated_column_findings(doc(mode='initial_load'), catalogue(COLS)), [])
        plain = [c for c in COLS if not c.get('generated')]
        self.assertEqual(generated_column_findings(doc(), catalogue(plain)), [])


class ToastFilterTest(unittest.TestCase):
    def test_a_filtered_table_with_large_values_needs_full(self):
        spec = {'filter': {'field': 'qty', 'op': '>', 'value': '0'}}
        out = replica_identity_findings(doc(spec, table='public.orders'),
                                        catalogue(COLS, toastable=['body']))
        self.assertEqual([f.level for f in out], [BLOCK])
        self.assertIn('REPLICA IDENTITY FULL', out[0].message)
        self.assertIn('moves a row into the filter', out[0].message)

    def test_without_a_filter_it_is_a_warning_naming_the_key_change(self):
        out = replica_identity_findings(doc(), catalogue(COLS, toastable=['body']))
        self.assertEqual([f.level for f in out], [WARN])
        self.assertIn('changes the primary key', out[0].message)

    def test_full_identity_is_fine(self):
        spec = {'filter': {'field': 'qty', 'op': '>', 'value': '0'}}
        self.assertEqual(replica_identity_findings(doc(spec), catalogue(COLS, ident='f',
                                                                         toastable=['body'])), [])


if __name__ == '__main__':
    unittest.main()


class PgArraysAndSpecialsTest(unittest.TestCase):
    """Review PG-3, PG-4, PG-5 (loader text = CDC text) and PG-6 (no primary key)."""
    def test_arrays_and_special_numerics(self):
        import decimal
        import uuid
        enc = cdc_values.row_encoder('postgresql', [
            {'name': 'f8a', 'type': 'ARRAY', 'udt': '_float8'},
            {'name': 'f4a', 'type': 'ARRAY', 'udt': '_float4'},
            {'name': 'na', 'type': 'ARRAY', 'udt': '_numeric'},
            {'name': 'ua', 'type': 'ARRAY', 'udt': '_uuid'},
            {'name': 'ba', 'type': 'ARRAY', 'udt': '_bytea'},
            {'name': 'ea', 'type': 'ARRAY', 'udt': '_mood', 'enum_array': True},
            {'name': 'n', 'type': 'numeric'}])
        out = enc({'f8a': [1e20, 0.0001, 10000000.0], 'f4a': [10000000.0, 1.5e-05, 2.0],
                   'na': [decimal.Decimal('1E-7'), decimal.Decimal('1.50')],
                   'ua': [uuid.UUID('a0eebc99-9c0b-4ef8-bb6d-6bb9bd380a11')],
                   'ba': [memoryview(b'\x01\x02')], 'ea': '{happy,"very sad",NULL}',
                   'n': decimal.Decimal('NaN')})
        self.assertEqual(out, {'f8a': '[1.0E20,1.0E-4,1.0E7]', 'f4a': '[1.0E7,1.5E-5,2.0]',
                               'na': '["0.0000001","1.50"]',
                               'ua': '["a0eebc99-9c0b-4ef8-bb6d-6bb9bd380a11"]', 'ba': '["AQI="]',
                               'ea': '["happy","very sad",null]', 'n': 'NAN'})
        self.assertEqual(enc({'n': decimal.Decimal('Infinity')})['n'], 'POSITIVE_INFINITY')
        self.assertEqual(enc({'n': decimal.Decimal('-Infinity')})['n'], 'NEGATIVE_INFINITY')

    def test_a_table_without_a_primary_key_is_blocked_even_when_full(self):
        from ecdl_link.preflight import keyless_findings
        cat = catalogue([{'name': 'id', 'type': 'bigint'}, {'name': 'code', 'type': 'text'}],
                        ident='f', pk=())
        out = keyless_findings({'mode': 'cdc', 'tables': ['orders']}, cat)
        self.assertEqual([f.level for f in out], [BLOCK])
        self.assertIn('first unique index', out[0].message)
